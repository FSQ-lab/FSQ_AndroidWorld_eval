"""Bound one complete native FSQ worker with a default-denied filesystem."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Any


def private_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def artifact_reference(path: Path, relative_to: Path) -> dict[str, Any]:
    payload = path.read_bytes()
    return {"path": str(path.relative_to(relative_to)),
            "sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload)}


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _overlap(first: Path, second: Path) -> bool:
    return _inside(first, second) or _inside(second, first)


def sandbox_policy(
    oracle_roots: list[Path], *, worker_root: Path,
    read_roots: list[Path] | None = None, write_roots: list[Path] | None = None,
    native_user_config_root: Path | None = None,
    write_mode_roots: list[Path] | None = None,
    directory_read_paths: list[Path] | None = None,
    directory_create_paths: list[Path] | None = None,
    directory_write_paths: list[Path] | None = None,
) -> str:
    """Allow only explicit runtime reads and owned writes, after canonicalization.

    Callers supply frozen native package, venv prefix, base Python prefix, and
    required ADB executable/library roots, never HOME or an enclosing project.
    Worker modules are a separate read root. Native user config/auth remains at
    its original root, with exact lock/config/auth/atomic-temp grants only.
    Every actual evaluator/source-copy/result root is an explicit denial too.
    Complement denials preserve runtime grants without SBPL deny/allow ambiguity.
    """
    # Keep metadata for intermediate aliases (uv's version selector, for example)
    # even though data grants below use only their canonical targets.
    pending = [Path(os.path.abspath(root.expanduser())) for root in (
        worker_root, *(read_roots or []), *(write_roots or []), *(write_mode_roots or []),
        *(directory_read_paths or []), *(directory_create_paths or []),
        *(directory_write_paths or []),
        Path("/var"), Path("/System/Cryptexes/OS"),
        *(Path("/System/Volumes") / name for name in (
            "VM", "Update", "xarts", "iSCPreboot", "Hardware", "Data", "Data/home",
        )),
    )]
    lexical_metadata: set[Path] = set()
    seen: set[Path] = set()
    while pending:
        candidate = pending.pop()
        if candidate in seen:
            continue
        seen.add(candidate)
        for component in (candidate, *candidate.parents):
            lexical_metadata.add(component)
            if component.is_symlink():
                target = Path(os.readlink(component))
                if not target.is_absolute():
                    target = component.parent / target
                pending.append(Path(os.path.abspath(target)))
    worker_root = worker_root.expanduser().resolve()
    denied = {root.expanduser().resolve() for root in oracle_roots}
    denied.update((Path.home() / name).resolve() for name in (".omp", ".copilot"))
    writable = {worker_root, *(root.expanduser().resolve() for root in (write_roots or []))}
    readable = {root.expanduser().resolve() for root in (read_roots or [])} | writable
    # dyld can inspect a load-name alias before resolving its pinned target.
    # Retain exact file aliases, never recursive grants for their directories.
    file_aliases = {Path(os.path.abspath(root.expanduser())) for root in (read_roots or []) if root.is_file()}
    mode_writable = {root.expanduser().resolve() for root in (write_mode_roots or [])}
    create_writable = {root.expanduser().resolve() for root in (directory_create_paths or [])}
    directory_writable = {root.expanduser().resolve() for root in (directory_write_paths or [])}
    directory_reads = {root.expanduser().resolve() for root in (directory_read_paths or [])}
    # dyld/FileFinder may open the directory containing an exact frozen file
    # before opening that file. Keep both alias and canonical parents literal;
    # neither parent grants the contents of any sibling executable/library.
    directory_reads.update(Path(os.path.abspath(root.expanduser())).parent for root in (read_roots or []))
    directory_reads.update(root.expanduser().resolve().parent for root in (read_roots or []))
    # CPython enumerates descriptors before exec. Do not resolve this dynamic
    # descriptor-directory alias to the preparing parent's /proc PID on Linux.
    directory_reads.add(Path("/dev/fd"))
    # dyld opens the Cryptex mount root itself, not arbitrary OS descendants.
    directory_reads.add(Path("/System/Volumes/Preboot/Cryptexes/OS"))
    for root in writable | mode_writable | create_writable | directory_writable:
        if any(_overlap(root, oracle) for oracle in denied):
            raise ValueError("worker writable roots must be outside and not contain every oracle tree")
    home = Path.home().resolve()
    broad = {Path("/"), home, *home.parents, Path("/private"), Path("/private/var"),
             Path("/private/tmp"), Path("/tmp").resolve(), Path("/var").resolve()}
    if any(root in broad for root in readable | mode_writable | create_writable | directory_writable):
        raise ValueError("runtime roots must be explicit, not broad HOME/system/temp roots")
    native_root = native_user_config_root.expanduser().resolve() if native_user_config_root is not None else None
    auth_paths: set[Path] = set()
    auth_directories: set[Path] = set()
    if native_root is not None:
        if native_root in broad or any(_overlap(native_root, root) for root in denied | writable | mode_writable | create_writable | directory_writable):
            raise ValueError("native config/auth root must be separate from oracle and worker roots")
        # Native config/_user_provider.py: activation snapshots/removes these exact
        # native-provider files; rollback may restore each via _stage_write.
        auth_directories = {native_root, native_root / "auth"}
        auth_paths = {native_root / "config.yaml", native_root / ".config.lock"}
        auth_paths.update(native_root / "auth" / name for name in (
            "github-copilot-token.json", "github-copilot-provider-token.json",
            "azure-openai.json", "openai.json", "deepseek.json", "google-gemini.json", "kimi.json",
        ))
        for path in auth_directories | auth_paths:
            if path.resolve() != path:
                raise ValueError("native config/auth entries must not redirect outside their canonical root")
        if any(_overlap(root, native_root) for root in readable):
            raise ValueError("runtime read roots must not broaden native config/auth permissions")
    # These are OS runtime resources, not /usr, /Library, /private or HOME grants.
    readable.update(Path(path).resolve() for path in (
        "/System/Library", "/usr/lib", "/usr/share/zoneinfo", "/private/var/db/timezone",
        "/System/Volumes/Preboot/Cryptexes/OS/System/Library",
        "/System/Volumes/Preboot/Cryptexes/OS/usr/lib",
        "/private/etc/ssl", "/private/etc/hosts", "/private/etc/resolv.conf",
        "/private/etc/localtime", "/dev/null", "/dev/random", "/dev/urandom",
    ))

    def alternatives(paths: set[Path], *, metadata: bool = False) -> str:
        filters = [f'({"literal" if metadata or path.is_file() else "subpath"} {json.dumps(str(path))})'
                   for path in sorted(paths)]
        return "(require-any " + " ".join(filters) + ")"

    # SBPL denials override grants. Deny only the complement of each allowed
    # path set; a blanket file-read/file-write denial would also deny Python.
    ancestors = {parent for root in readable | auth_paths | mode_writable | create_writable | directory_writable | directory_reads
                 for parent in root.parents} | lexical_metadata
    # dyld opens the root directory itself; never grant a root subpath.
    common_reads = [alternatives(readable), '(literal "/")', '(literal "/dev/dtracehelper")']
    if file_aliases:
        common_reads.append(alternatives(file_aliases, metadata=True))
    if directory_reads:
        common_reads.append("(require-all (vnode-type DIRECTORY) "
                            + alternatives(directory_reads, metadata=True) + ")")
    common_writes = [alternatives(writable), '(literal "/dev/null")']
    if native_root is not None:
        common_reads.append(alternatives(auth_paths, metadata=True))
        common_writes.extend((alternatives(auth_paths, metadata=True),
                              alternatives(auth_directories, metadata=True)))
        for path in sorted(auth_paths - {native_root / ".config.lock"}):
            # Native tempfile.mkstemp atomic replacement names, not an auth dir grant.
            pattern = "^" + re.escape(str(path.parent / ("." + path.name + "."))) + "[a-z0-9_]+\\.tmp$"
            # SBPL #"..." retains regex escapes, unlike an ordinary JSON string.
            quoted_pattern = json.dumps(pattern, ensure_ascii=False).replace("\\\\", "\\")
            predicate = f"(regex #{quoted_pattern})"
            common_reads.append(predicate)
            common_writes.append(predicate)
    data_reads = "(require-any " + " ".join(common_reads) + ")"
    # lsof stats mounted disk devices; this predicate permits no device bytes.
    metadata_reads = ("(require-any " + data_reads + " "
                      + alternatives(ancestors | auth_directories, metadata=True)
                      + ' (regex #"^/dev/disk[0-9]+(s[0-9]+)*$"))')
    writes = "(require-any " + " ".join(common_writes) + ")"
    rules = ["(version 1)", "(allow default)",
             f"(deny file-read-data file-read-xattr (require-not {data_reads}))",
             f"(deny file-read-metadata (require-not {metadata_reads}))"]
    if mode_writable or create_writable or directory_writable:
        # Exact directory access(W_OK) must not permit child creation, unlink,
        # mode changes, or writes to immutable driver/package files.
        other_writes = ("file-write-acl file-write-flags file-write-owner "
                        "file-write-setugid file-write-unlink file-write-xattr")
        create = ("(require-all (vnode-type DIRECTORY) "
                  + alternatives(create_writable, metadata=True) + ")") if create_writable else writes
        mode = alternatives(mode_writable, metadata=True) if mode_writable else writes
        directory_data = ("(require-all (vnode-type DIRECTORY) "
                          + alternatives(directory_writable, metadata=True) + ")") if directory_writable else writes
        data_writes = "(require-any " + writes + " " + directory_data + ")"
        rules.extend((f"(deny {other_writes} (require-not {writes}))",
                      f"(deny file-write-data (require-not {data_writes}))",
                      f"(deny file-write-create (require-not (require-any {writes} {create})))",
                      f"(deny file-write-mode (require-not (require-any {writes} {mode})))"))
    else:
        rules.append(f"(deny file-write* (require-not {writes}))")
    rules.append(f"(deny file-read* file-write* {alternatives(denied)})")
    return "\n".join(rules) + "\n"


def _group_snapshot(pgid: int, uid: int) -> dict[str, Any]:
    """Observe the exact owned group, without process-name or shared-service kills."""
    try:
        result = subprocess.run(
            ["/bin/ps", "-axo", "pid=,ppid=,pgid=,uid=,stat=,lstart="],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if result.returncode != 0:
            raise OSError("process table unavailable")
        members = []
        for line in result.stdout.splitlines():
            fields = line.split(None, 5)
            if len(fields) != 6:
                raise ValueError("incomplete process table row")
            pid, ppid, group, owner = map(int, fields[:4])
            if group == pgid:
                members.append({"pid": pid, "ppid": ppid, "pgid": group, "uid": owner,
                                "state": fields[4], "started": fields[5]})
        return {"observed": True, "sameOwner": all(member["uid"] == uid for member in members),
                "members": members,
                "runningPids": [member["pid"] for member in members if not member["state"].startswith("Z")]}
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return {"observed": False, "sameOwner": None, "members": None,
                "runningPids": None, "error": type(error).__name__}


def _process_table() -> dict[str, Any]:
    """Use an untruncated global table, including services outside our session."""
    try:
        result = subprocess.run(
            ["/bin/ps", "-ww", "-axo", "pid=,ppid=,pgid=,uid=,stat=,lstart=,command="],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if result.returncode:
            raise OSError("process table unavailable")
        members = []
        for line in result.stdout.splitlines():
            fields = line.split(None, 10)
            if len(fields) != 11:
                raise ValueError("incomplete process table row")
            pid, ppid, pgid, uid = map(int, fields[:4])
            members.append({"pid": pid, "ppid": ppid, "pgid": pgid, "uid": uid,
                            "state": fields[4], "command": fields[10]})
        return {"observed": True, "members": members}
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return {"observed": False, "members": None, "error": type(error).__name__}


class _BSDProcessInfo(ctypes.Structure):
    # Darwin proc_bsdinfo (PROC_PIDTBSDINFO). Unlike ps lstart, this birth token
    # includes microseconds, so same-second PID reuse is not an owned identity.
    _fields_ = [(name, ctypes.c_uint32) for name in (
        "flags", "status", "xstatus", "pid", "ppid", "uid", "gid", "ruid", "rgid",
        "svuid", "svgid", "reserved",
    )] + [("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32)] + [
        (name, ctypes.c_uint32) for name in ("nfiles", "pgid", "jobc", "tdev", "tpgid")
    ] + [("nice", ctypes.c_int32), ("start_seconds", ctypes.c_uint64),
         ("start_microseconds", ctypes.c_uint64)]


def _darwin_birth(pid: int) -> dict[str, Any] | None:
    if type(pid) is not int or not 0 < pid <= 2147483647:
        raise ValueError("invalid process pid")
    library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    info = _BSDProcessInfo()
    size = library.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))
    if size != ctypes.sizeof(info):
        error_number = ctypes.get_errno()
        if error_number == 3:  # ESRCH: genuinely absent, not permission failure.
            return None
        if error_number == 22:
            # An exiting task may lose its native info between table and libproc.
            # EINVAL alone is not absence: require a fresh ESRCH or zombie sample.
            info = _BSDProcessInfo()
            size = library.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))
            if size != ctypes.sizeof(info):
                if ctypes.get_errno() == 3:
                    return None
            elif info.status == 5:
                pass  # Validate the complete zombie birth anchor below.
            else:
                raise OSError(error_number, "process birth unavailable")
            if size != ctypes.sizeof(info):
                raise OSError(error_number, "process birth unavailable")
        else:
            raise OSError(error_number, "process birth unavailable")
    if info.pid != pid or info.start_seconds == 0 or info.pgid == 0:
        raise ValueError("incomplete process birth identity")
    return {"pid": pid, "ppid": info.ppid, "pgid": info.pgid, "uid": info.uid,
            "birth": f"{info.start_seconds}.{info.start_microseconds:06d}",
            "state": "Z" if info.status == 5 else "R"}


def _darwin_process(pid: int) -> dict[str, Any] | None:
    result = _darwin_birth(pid)
    if result is None:
        return None
    if result["state"] == "Z":  # No usable argv; still a positive birth anchor.
        return {**result, "argv": []}
    try:
        arguments = _darwin_argv(pid)
    except OSError as error:
        if error.errno != 22:
            raise
        # A live birth sample can race exit before KERN_PROCARGS2 reads vmspace.
        # Never turn an alive, reused, inaccessible, or unobserved PID into absent.
        current = _darwin_birth(pid)
        if current is None:
            return None
        if (current["state"] == "Z" and current["birth"] == result["birth"]
                and current["uid"] == result["uid"]):
            return {**current, "argv": []}
        raise
    if arguments is None:
        return None
    return {**result, "argv": arguments}


def _darwin_argv(pid: int) -> list[str] | None:
    if type(pid) is not int or not 0 < pid <= 2147483647:
        raise ValueError("invalid process pid")
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2, pid
    length = ctypes.c_size_t()
    if libc.sysctl(mib, 3, None, ctypes.byref(length), None, 0) != 0:
        error_number = ctypes.get_errno()
        if error_number == 3:
            return None
        raise OSError(error_number, "process argv unavailable")
    buffer = ctypes.create_string_buffer(length.value)
    if libc.sysctl(mib, 3, buffer, ctypes.byref(length), None, 0) != 0:
        error_number = ctypes.get_errno()
        if error_number == 3:
            return None
        raise OSError(error_number, "process argv unavailable")
    raw = buffer.raw[:length.value]
    argc = int.from_bytes(raw[:ctypes.sizeof(ctypes.c_int)], sys.byteorder, signed=True)
    if argc <= 0 or argc > 65536:
        raise ValueError("invalid process argv")
    offset = raw.index(b"\0", ctypes.sizeof(ctypes.c_int)) + 1
    while offset < len(raw) and raw[offset] == 0:
        offset += 1
    arguments = raw[offset:].split(b"\0")
    if len(arguments) <= argc:
        raise ValueError("incomplete process argv")
    return [os.fsdecode(value) for value in arguments[:argc]]


def _linux_birth(pid: int) -> dict[str, Any] | None:
    directory = Path("/proc") / str(pid)
    try:
        fields = (directory / "stat").read_text().rsplit(")", 1)[1].split()
        return {"pid": pid, "ppid": int(fields[1]), "pgid": int(fields[2]),
                "uid": directory.stat().st_uid,
                "birth": "linux-ticks:" + fields[19], "state": fields[0]}
    except (FileNotFoundError, ProcessLookupError):
        return None


def _linux_process(pid: int) -> dict[str, Any] | None:
    result = _linux_birth(pid)
    if result is None:
        return None
    try:
        raw = (Path("/proc") / str(pid) / "cmdline").read_bytes()
        return {**result, "argv": [os.fsdecode(value) for value in raw.split(b"\0")[:-1]] if raw else []}
    except (FileNotFoundError, ProcessLookupError):
        return None


def _identity_scalars(identity: dict[str, Any] | None) -> dict[str, Any] | None:
    """Project bounded native/table identity metadata, never argv or command."""
    if not isinstance(identity, dict):
        return None
    result = {key: identity[key] for key in ("pid", "ppid", "pgid", "uid")
              if type(identity.get(key)) is int}
    result.update({key: identity[key][:64] for key in ("birth", "state")
                   if type(identity.get(key)) is str})
    return result


def _validate_identity(identity: dict[str, Any], pid: int, *, argv: bool) -> None:
    if (not isinstance(identity, dict)
            or any(type(identity.get(key)) is not int for key in ("pid", "ppid", "pgid", "uid"))
            or identity["pid"] != pid or identity["ppid"] < 0 or identity["pgid"] <= 0
            or identity["uid"] < 0 or not isinstance(identity.get("birth"), str)
            or not identity["birth"] or not isinstance(identity.get("state"), str)
            or not identity["state"]):
        raise ValueError("incomplete process identity")
    if argv and (not isinstance(identity.get("argv"), list)
                 or any(not isinstance(value, str) for value in identity["argv"])):
        raise ValueError("incomplete process argv")


def _process_birth(pid: int) -> dict[str, Any]:
    """One bounded scalar-only parent check; an unreaped zombie still anchors PID."""
    try:
        identity = (_darwin_birth if sys.platform == "darwin" else _linux_birth)(pid)
        if identity is None:
            return {"state": "absent", "identity": None}
        _validate_identity(identity, pid, argv=False)
        return {"state": "stable", "identity": identity}
    except (OSError, ValueError, IndexError, KeyError, TypeError) as error:
        failure = {"state": "unknown", "identity": None, "error": type(error).__name__,
                   "errorType": type(error).__name__, "phase": "parent_birth_read",
                   "errorCode": "native_birth_failed"}
        if type(getattr(error, "errno", None)) is int:
            failure["errno"] = error.errno
        return failure


def _process_identity(pid: int) -> dict[str, Any]:
    """Keep both native samples; mutable lifecycle changes are not PID ambiguity."""
    first = second = None
    phase = "first_read"
    error_code = "native_read_failed"
    changed_fields = []
    try:
        reader = _darwin_process if sys.platform == "darwin" else _linux_process
        first = reader(pid)
        if first is not None:
            _validate_identity(first, pid, argv=True)
        phase = "second_read"
        second = reader(pid)
        if second is not None:
            _validate_identity(second, pid, argv=True)
        phase = "compare"
        if second is None:
            return {"state": "absent", "identity": None}
        if first is None:
            error_code = "appeared_between_reads"
            raise ValueError("process appeared during identity observation")
        changed_fields = [key for key in ("pid", "ppid", "pgid", "uid", "birth", "argv")
                          if first[key] != second[key]]
        if any(key in changed_fields for key in ("pid", "uid", "birth")):
            error_code = "identity_changed"
            raise ValueError("process anchor changed during observation")
        if changed_fields:
            return {"state": "transitional", "identity": None, "first": first,
                    "second": second, "changedFields": changed_fields}
        return {"state": "stable", "identity": second}
    except (OSError, ValueError, IndexError, KeyError, TypeError) as error:
        failure = {"state": "unknown", "identity": None, "error": type(error).__name__,
                   "phase": phase, "errorCode": error_code, "errorType": type(error).__name__,
                   "changedFields": changed_fields, "firstIdentity": _identity_scalars(first),
                   "secondIdentity": _identity_scalars(second)}
        if type(getattr(error, "errno", None)) is int:
            failure["errno"] = error.errno
        return failure


def _service_endpoint(identity: dict[str, Any], *, owned: bool = False) -> dict[str, Any]:
    argv = identity["argv"]
    try:
        host = argv[argv.index("--address") + 1]
        port = int(argv[argv.index("--port") + 1])
        base = argv[argv.index("--base-path") + 1] if "--base-path" in argv else ""
        if host not in ("127.0.0.1", "::1") or not 0 < port < 65536:
            raise ValueError("unexpected managed endpoint")
        result = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-a", "-p", str(identity["pid"]),
             "-iTCP", "-sTCP:LISTEN", "-F", "pfnT"],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if result.returncode not in (0, 1) or result.stderr.strip():
            raise OSError("listener observation unavailable")
        listeners = []
        pid_seen = False
        record: dict[str, Any] | None = None
        records = []
        for line in result.stdout.splitlines():
            if line.startswith("p"):
                if pid_seen or line != f"p{identity['pid']}":
                    raise ValueError("listener PID mismatch")
                pid_seen = True
            elif line.startswith("f"):
                if not pid_seen or not line[1:].isdigit():
                    raise ValueError("listener owner/descriptor missing")
                record = {"name": None, "listening": False}
                records.append(record)
            elif line.startswith("n"):
                if record is None or record["name"] is not None:
                    raise ValueError("listener descriptor/name missing")
                record["name"] = line[1:]
            elif line == "TST=LISTEN":
                if record is None or record["listening"]:
                    raise ValueError("listener state malformed")
                record["listening"] = True
            elif not line.startswith(("TQR=", "TQS=")) or record is None:
                raise ValueError("unexpected listener data")
        if result.returncode == 0 and not records:
            raise ValueError("listener records missing")
        if result.returncode == 1 and result.stdout:
            raise ValueError("incomplete listener command")
        for record in records:
            if record["name"] is None or not record["listening"]:
                raise ValueError("incomplete listener record")
            listeners.append(record["name"])
        expected = f"[{host}]:{port}" if host == "::1" else f"{host}:{port}"
        if any(listener != expected for listener in listeners):
            raise ValueError("managed listener endpoint mismatch")
        after = _process_identity(identity["pid"])
        relevant = ("pid", "birth", "uid", "pgid", "argv")
        if after["state"] == "transitional":
            if (not owned or after["changedFields"] != ["ppid"]
                    or any(sample[key] != identity[key]
                           for sample in (after["first"], after["second"]) for key in relevant)):
                raise ValueError("listener identity changed")
        elif after["state"] == "stable":
            if any(after["identity"][key] != identity[key] for key in relevant):
                raise ValueError("listener identity changed")
        elif after["state"] != "absent":
            raise ValueError("listener identity unavailable")
        return {"observed": True, "host": host, "port": port, "basePath": base,
                "listeners": listeners, "identityState": after["state"]}
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as error:
        return {"observed": False, "error": type(error).__name__}


class _ManagedResources:
    """Parent-only birth anchors; ps supplies candidates, never ownership proof."""

    def __init__(self, configuration: dict[str, Any], receipt: dict[str, Any]):
        paths = {}
        for key in ("nodePath", "appiumEntry", "root"):
            value = configuration.get(key)
            if not isinstance(value, str) or not Path(value).is_absolute() or str(Path(value).resolve()) != value:
                raise ValueError("managed service paths must be absolute and canonical")
            paths[key] = value
        if not _inside(Path(paths["appiumEntry"]), Path(paths["root"])):
            raise ValueError("managed Appium entry must be inside its pinned root")
        self.configuration = paths
        self.receipt = receipt
        self.uid = os.getuid()
        self.worker_pid: int | None = None
        self.lineage: dict[int, dict[str, Any]] = {}
        self.services: dict[tuple[int, str], dict[str, Any]] = {}
        self.groups: dict[int, dict[str, Any]] = {}
        self.quiet = False
        self.uncertain = False
        self._worker_signal_pids: list[int] = []
        self.receipt["pendingProcesses"] = []

    def unknown(self, reason: str) -> None:
        self.uncertain = True
        errors = self.receipt.setdefault("errors", [])
        if reason not in errors:
            errors.append(reason)

    @staticmethod
    def _same_anchor(current: dict[str, Any], previous: dict[str, Any]) -> bool:
        return all(current[key] == previous[key] for key in ("pid", "birth", "uid"))

    @staticmethod
    def _samples(observation: dict[str, Any]) -> tuple[dict[str, Any], ...]:
        if observation["state"] == "stable":
            return (observation["identity"],)
        if observation["state"] == "transitional":
            return (observation["first"], observation["second"])
        return ()

    def _block(self, identity: dict[str, Any], reason: str) -> None:
        self.quiet = False
        pending = self.receipt["pendingProcesses"]
        if not any(item["pid"] == identity["pid"] and item["reason"] == reason for item in pending):
            pending.append({**(_identity_scalars(identity) or {}), "reason": reason})

    def _identity_failure(self, pid: int, observation: dict[str, Any],
                          row: dict[str, Any] | None = None, *, baseline: bool = False) -> None:
        if "identityFailure" in self.receipt:
            return
        failure = {
            "pid": pid, "baseline": baseline, "branch": "native_identity_unobserved",
            "phase": observation.get("phase") if observation.get("phase") in (
                "first_read", "second_read", "compare", "parent_birth_read") else None,
            "errorCode": observation.get("errorCode") if observation.get("errorCode") in (
                "native_read_failed", "appeared_between_reads", "identity_changed", "native_birth_failed") else None,
            "changedFields": [key for key in ("pid", "ppid", "pgid", "uid", "birth", "argv")
                              if key in observation.get("changedFields", [])],
            "tableIdentity": _identity_scalars(row),
            "nativeIdentity": _identity_scalars(observation.get("identity")),
            "firstIdentity": _identity_scalars(observation.get("firstIdentity")),
            "secondIdentity": _identity_scalars(observation.get("secondIdentity")),
            "observedAtMonotonic": time.monotonic(),
        }
        error_type = observation.get("errorType", observation.get("error"))
        if type(error_type) is str and len(error_type) <= 128 and error_type.isidentifier():
            failure["errorType"] = error_type
        if type(observation.get("errno")) is int:
            failure["errno"] = observation["errno"]
        self.receipt["identityFailure"] = failure

    @staticmethod
    def _service_receipt(service: dict[str, Any]) -> dict[str, Any]:
        return {**(_identity_scalars(service) or {}), "ownership": service["ownership"],
                "endpoint": service["endpoint"]}

    def _record(self, identity: dict[str, Any], ownership: str) -> dict[str, Any]:
        key = (identity["pid"], identity["birth"])
        endpoint = _service_endpoint(identity, owned=ownership == "owned_descendant")
        service = {**identity, "ownership": ownership, "endpoint": endpoint}
        self.services[key] = service
        projected = self._service_receipt(service)
        for index, previous in enumerate(self.receipt["observedServices"]):
            if (previous["pid"], previous["birth"]) == key:
                self.receipt["observedServices"][index] = projected
                break
        else:
            self.receipt["observedServices"].append(projected)
        if not endpoint["observed"]:
            self.unknown("service_listener_observation_unknown")
        elif endpoint.get("identityState") == "transitional":
            self._block(identity, "owned_transitional")
        return service

    def baseline(self) -> bool:
        self.observe(baseline=True)
        clear = not self.uncertain and self.quiet
        self.receipt["baselineClear"] = clear
        if not clear:
            self.unknown("baseline_not_clear")
        return clear

    def start_worker(self, process: subprocess.Popen) -> None:
        self.worker_pid = process.pid
        observation = _process_identity(process.pid)
        if observation["state"] != "stable":
            self.unknown("worker_identity_unknown")
            if observation["state"] == "unknown":
                self._identity_failure(process.pid, observation)
            return
        identity = observation["identity"]
        if (identity["uid"] != self.uid or identity["pgid"] != process.pid
                or identity["ppid"] != os.getpid() or identity["state"].startswith("Z")):
            self.unknown("worker_identity_mismatch")
        else:
            self.lineage[process.pid] = identity

    def worker_group_safe(self, snapshot: dict[str, Any]) -> bool:
        self._worker_signal_pids = []
        if not snapshot["observed"]:
            self.unknown("worker_group_observation_unknown")
            return False
        candidates = {member["pid"] for member in snapshot["members"]}
        candidates.update(pid for pid, identity in self.lineage.items() if identity["pgid"] == self.worker_pid)
        valid = not any(item["pid"] in candidates and item["reason"] == "owned_transitional"
                        for item in self.receipt["pendingProcesses"])
        for pid in sorted(candidates):
            observation = _process_identity(pid)
            samples = self._samples(observation)
            previous = self.lineage.get(pid)
            if observation["state"] == "absent":
                continue
            if observation["state"] == "unknown":
                self.unknown("worker_group_identity_unknown")
                self._identity_failure(pid, observation)
                self._block({"pid": pid}, "observation_unknown")
                valid = False
                continue
            current = samples[-1]
            if (previous is None or current["uid"] != self.uid
                    or not self._same_anchor(current, previous)):
                self.unknown("worker_group_identity_unknown")
                self._block(current, "observation_unknown")
                valid = False
            elif observation["state"] == "transitional":
                self._block(current, "owned_transitional")
                valid = False
            else:
                self.lineage[pid] = current
                if current["state"].startswith("Z"):
                    continue
                if current["pgid"] != self.worker_pid:
                    self._block(current, "escaped_owned")
                    continue
                self._worker_signal_pids.append(pid)
        return valid and bool(self._worker_signal_pids)

    def observe(self, *, baseline: bool = False) -> None:
        self.receipt["pendingProcesses"] = []
        table = _process_table()
        if not table["observed"]:
            self.quiet = False
            self.unknown("process_table_unknown")
            self.receipt["status"] = "unknown"
            for group in self.groups.values():
                group["safe"] = False
            self.receipt["ownedGroups"] = [{"pgid": pgid, "observed": False,
                                             "runningPids": None, "disappearanceObserved": False}
                                            for pgid in self.groups]
            return
        rows = {row["pid"]: row for row in table["members"]}
        cache: dict[int, dict[str, Any]] = {}
        failed: set[int] = set()
        owned: set[int] = set()
        node = self.configuration["nodePath"]
        entry = self.configuration["appiumEntry"]
        hinted = {pid for pid, row in rows.items() if node in row["command"] and entry in row["command"]}

        def capture(pid: int) -> dict[str, Any]:
            if pid not in cache:
                observation = _process_identity(pid)
                cache[pid] = observation
                if observation["state"] == "unknown":
                    self.unknown("process_identity_unknown")
                    self._identity_failure(pid, observation, rows.get(pid), baseline=baseline)
                    failed.add(pid)
            return cache[pid]

        def claim_owned(pid: int) -> bool:
            if baseline or pid in failed:
                return False
            if pid in owned:
                return True
            observation = capture(pid)
            samples = self._samples(observation)
            if not samples:
                return False
            current = samples[-1]
            previous = self.lineage.get(pid)
            if previous is not None:
                if current["uid"] != self.uid or not self._same_anchor(current, previous):
                    self.unknown("owned_pid_reused")
                    failed.add(pid)
                    return False
            else:
                if current["uid"] != self.uid:
                    self.unknown("descendant_uid_mismatch")
                    failed.add(pid)
                    return False
                parent = samples[0]["ppid"]
                if parent not in owned or current["ppid"] not in (parent, 1):
                    return False
                # This check follows the child samples. A stale ps PPID cannot
                # connect a recycled or already-disappeared parent to the child.
                parent_observation = _process_birth(parent)
                parent_identity = parent_observation["identity"]
                if (parent_observation["state"] != "stable" or parent_identity is None
                        or parent_identity["uid"] != self.uid
                        or not self._same_anchor(parent_identity, self.lineage[parent])):
                    self.unknown("descendant_parent_anchor_unknown")
                    if parent_observation["state"] == "unknown":
                        self._identity_failure(parent, parent_observation, rows.get(parent))
                    failed.add(pid)
                    return False
            owned.add(pid)
            if observation["state"] == "stable" or previous is None:
                self.lineage[pid] = current
            return True

        if not baseline:
            for pid in list(self.lineage):
                claim_owned(pid)
            # Inspect only ps-linked descendants, pinned-service candidates,
            # and registered-group members, never unrelated global native argv.
            discovered: set[int] = set()
            while True:
                children = {pid for pid, row in rows.items() if row["ppid"] in owned and pid not in owned}
                discovered.update(children)
                previous_count = len(owned)
                for pid in sorted(discovered - owned - failed):
                    claim_owned(pid)
                if len(owned) == previous_count:
                    break
            for pid in discovered - owned - failed:
                observation = capture(pid)
                if self._samples(observation):
                    self.unknown("descendant_ownership_unproved")
                    failed.add(pid)

        matched: list[dict[str, Any]] = []
        for pid in sorted(hinted | owned):
            observation = capture(pid)
            if observation["state"] != "stable":
                continue
            identity = observation["identity"]
            if identity["state"].startswith("Z") or identity["argv"][:2] != [node, entry]:
                continue
            if not baseline:
                claim_owned(pid)
            ownership = "preexisting" if baseline else "unproved"
            if not baseline and pid in owned:
                ownership = "owned_descendant"
            service = self._record(identity, ownership)
            matched.append(self._service_receipt(service))
            if ownership == "owned_descendant" and identity["pgid"] == pid:
                group = self.groups.setdefault(pid, {"service": service, "members": {}, "safe": False})
                group["service"] = service
                group["members"][pid] = identity
            elif not baseline and ownership != "owned_descendant":
                self.unknown("service_ownership_unproved")

        terminal = list(matched)
        terminal_pids = {service["pid"] for service in matched}
        group_observations = []
        for pgid, group in self.groups.items():
            candidates = {pid for pid, row in rows.items() if row["pgid"] == pgid}
            candidates.update(group["members"])
            candidates.update(pid for pid in owned if any(sample["pgid"] == pgid for sample in self._samples(cache[pid])))
            running: list[int] = []
            identities = []
            valid = (pgid not in (self.worker_pid, os.getpgrp())
                     and not any(item["pid"] in candidates and item["reason"] == "owned_transitional"
                                 for item in self.receipt["pendingProcesses"]))
            anchor = False
            present = False
            stable_members = {}
            for pid in sorted(candidates):
                observation = capture(pid)
                if observation["state"] == "absent":
                    group["members"].pop(pid, None)
                    continue
                if observation["state"] == "unknown":
                    valid = False
                    present = True
                    running.append(pid)
                    continue
                samples = self._samples(observation)
                current = samples[-1]
                claim_owned(pid)
                previous = group["members"].get(pid)
                if previous is not None and not self._same_anchor(current, previous):
                    self.unknown("managed_group_pid_reused")
                    failed.add(pid)
                    valid = False
                if observation["state"] == "stable" and current["pgid"] != pgid:
                    group["members"].pop(pid, None)
                    continue
                present = True
                identities.append(_identity_scalars(current))
                if observation["state"] == "stable" and current["state"].startswith("Z"):
                    if pid not in owned or current["uid"] != self.uid:
                        self.unknown("managed_group_ownership_unknown")
                        failed.add(pid)
                        valid = False
                    continue
                running.append(pid)
                if observation["state"] != "stable":
                    valid = False
                elif pid not in owned or current["uid"] != self.uid:
                    self.unknown("managed_group_ownership_unknown")
                    failed.add(pid)
                    valid = False
                else:
                    stable_members[pid] = current
                    if previous is not None and self._same_anchor(current, previous):
                        anchor = True
            group["safe"] = valid and (not running or anchor)
            group["runningPids"] = running
            if running and valid and not anchor:
                for identity in stable_members.values():
                    self._block(identity, "pending_group_anchor")
            if valid:
                group["members"].update(stable_members)
            if running:
                terminal_pids.update(running)
                if not any(service["pid"] == group["service"]["pid"] and service["birth"] == group["service"]["birth"]
                           for service in terminal):
                    terminal.append({**self._service_receipt(group["service"]), "runningPids": running,
                                     "groupOwnershipObserved": group["safe"]})
            group_observations.append({"pgid": pgid, "observed": True,
                                       "ownershipObserved": group["safe"], "runningPids": running,
                                       "runningIdentities": identities, "disappearanceObserved": not present})

        # Every on-demand capture retains both sides of an unanchored exec;
        # this guard does not expand the native-read candidate set.
        for pid, observation in cache.items():
            samples = self._samples(observation)
            if pid in failed:
                self._block(samples[-1] if samples else {"pid": pid}, "observation_unknown")
            if observation["state"] == "transitional":
                if pid in owned:
                    self._block(observation["second"], "owned_transitional")
                elif pid in hinted or any(sample["argv"][:2] == [node, entry] for sample in samples):
                    self._block(observation["second"], "unanchored_service_transition")
                    if baseline:
                        self.unknown("baseline_service_transition")
            elif pid in owned and observation["state"] == "stable":
                current = observation["identity"]
                if (not current["state"].startswith("Z") and current["pgid"] != self.worker_pid
                        and pid not in terminal_pids):
                    self._block(current, "escaped_owned")
        self.receipt["terminalServices"] = terminal
        self.receipt["ownedGroups"] = group_observations
        self.quiet = not terminal and not failed and not self.receipt["pendingProcesses"]
        self.receipt["status"] = "unknown"

    def signal_groups(self, sig: signal.Signals) -> list[dict[str, Any]]:
        self.observe()
        signals = []
        for pgid, group in self.groups.items():
            if (not group["safe"] or not group["runningPids"]
                    or pgid in (self.worker_pid, os.getpgrp())):
                continue
            snapshot = _group_snapshot(pgid, self.uid)
            if not snapshot["observed"]:
                self.unknown("signal_group_observation_unknown")
                group["safe"] = False
                continue
            candidates = {member["pid"] for member in snapshot["members"]} | set(group["runningPids"])
            confirmed = []
            valid = True
            for pid in sorted(candidates):
                observation = _process_identity(pid)
                if observation["state"] == "absent":
                    continue
                if observation["state"] == "unknown":
                    self.unknown("signal_identity_unknown")
                    self._identity_failure(pid, observation)
                    self._block({"pid": pid}, "observation_unknown")
                    valid = False
                    continue
                current = self._samples(observation)[-1]
                previous = group["members"].get(pid)
                owner = self.lineage.get(pid)
                if (previous is None or owner is None or current["uid"] != self.uid
                        or previous["pgid"] != pgid or not self._same_anchor(current, previous)
                        or not self._same_anchor(current, owner)):
                    self.unknown("signal_identity_mismatch")
                    self._block(current, "observation_unknown")
                    valid = False
                elif observation["state"] == "transitional":
                    self._block(current, "owned_transitional")
                    valid = False
                elif current["pgid"] != pgid:
                    self.lineage[pid] = current
                    if not current["state"].startswith("Z") and current["pgid"] != self.worker_pid:
                        self._block(current, "escaped_owned")
                    valid = False
                elif not current["state"].startswith("Z"):
                    confirmed.append(pid)
            if not valid:
                group["safe"] = False
                continue
            if confirmed:
                try:
                    os.killpg(pgid, sig)
                except ProcessLookupError:
                    continue
                self.receipt["forced"] = True
                signals.append({"signal": sig.name, "sent": True, "pgid": pgid,
                                "resource": "managed_service", "observedPids": confirmed,
                                "ownershipBasis": "observed_descendant_birth_uid_pgid"})
        return signals

    def finish(self) -> None:
        self.receipt["status"] = "settled" if (
            self.receipt["baselineClear"] and self.quiet and not self.uncertain
            and not self.receipt["forced"] and not self.receipt["pendingProcesses"]
            and not self.receipt["terminalServices"]
        ) else "unknown"


def _supervise(
    command: list[str], *, cwd: Path, environment: dict[str, str],
    log_path: Path, business_deadline: float, cleanup_seconds: float,
    grace_seconds: float, receipt_path: Path | None = None,
    managed_service: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One owned session/group; leader exit alone never proves group cleanup.

    Process-table uncertainty remains unknown. Managed mode also continuously
    registers the independent sessions launched by appium_connect_agent and
    globally checks the exact pinned service argv after the worker exits.
    """
    if cleanup_seconds < 0 or grace_seconds < 0:
        raise ValueError("cleanup/grace durations cannot be negative")
    receipt: dict[str, Any] = {
        "pid": None, "pgid": None, "uid": os.getuid(), "exitCode": None,
        "businessDeadlineReached": False, "terminated": False, "killed": False,
        "workerExitObserved": False, "spawnCount": 0, "elapsedSeconds": 0.0,
        "leaderCleanup": "not_started", "groupCleanup": "unknown",
        "groupOwnership": "not_started", "groupObservation": None,
        "groupObservations": [], "signals": [], "phase": "not_started",
        "managedResources": {"schemaVersion": 1, "status": "not_started",
                             "service": dict(managed_service) if managed_service is not None else None,
                             "baselineClear": False, "observedServices": [],
                             "terminalServices": [], "forced": False},
    }
    started = time.monotonic()
    process: subprocess.Popen | None = None
    resources = _ManagedResources(managed_service, receipt["managedResources"]) if managed_service is not None else None

    def persist() -> None:
        receipt["elapsedSeconds"] = round(time.monotonic() - started, 6)
        if receipt_path is not None:
            private_json(receipt_path, receipt)

    def observe() -> dict[str, Any]:
        assert process is not None
        process.poll()  # Reap our leader when possible, independently of children.
        receipt["exitCode"] = process.returncode
        receipt["workerExitObserved"] = process.returncode is not None
        receipt["leaderCleanup"] = "reaped" if process.returncode is not None else "running"
        snapshot = _group_snapshot(process.pid, receipt["uid"])
        receipt["groupObservation"] = snapshot
        # Record transitions, not every identical polling interval.
        if not receipt["groupObservations"] or snapshot != receipt["groupObservations"][-1]["observation"]:
            receipt["groupObservations"].append({"elapsedSeconds": round(time.monotonic() - started, 6),
                                                 "observation": snapshot})
        if snapshot["observed"] and snapshot["sameOwner"]:
            receipt["groupOwnership"] = "new_session_same_uid_observed"
        elif snapshot["observed"]:
            receipt["groupOwnership"] = "ownership_mismatch"
        if resources is not None:
            resources.observe()
        return snapshot

    def worker_settled(snapshot: dict[str, Any]) -> bool:
        return (snapshot["observed"] and snapshot["sameOwner"] is True
                and not snapshot["runningPids"] and receipt["workerExitObserved"])

    def settled(snapshot: dict[str, Any]) -> bool:
        return worker_settled(snapshot) and (resources is None or resources.quiet)

    def wait_group(seconds: float) -> dict[str, Any]:
        end = time.monotonic() + seconds
        while True:
            snapshot = observe()
            if settled(snapshot) or time.monotonic() >= end:
                return snapshot
            time.sleep(min(0.05, max(0, end - time.monotonic())))

    def signal_owned(sig: signal.Signals) -> bool:
        assert process is not None
        snapshot = observe()
        managed_signals = resources.signal_groups(sig) if resources is not None else []
        if managed_signals:
            receipt["signals"].extend(managed_signals)
            receipt["terminated" if sig == signal.SIGTERM else "killed"] = True
            persist()
        leader_confirms_group = False
        if not snapshot["observed"] and process.returncode is None:
            try:
                leader_confirms_group = os.getpgid(process.pid) == process.pid
            except ProcessLookupError:
                pass
        if resources is not None:
            # Managed mode does not accept a same-UID recycled group or the
            # legacy PID-only fallback as authority to signal anything.
            leader_confirms_group = False
            snapshot = _group_snapshot(process.pid, receipt["uid"])
            if not resources.worker_group_safe(snapshot):
                return bool(managed_signals)
        if process.pid == os.getpgrp() or (resources is None and not (
            leader_confirms_group or (snapshot["observed"] and snapshot["sameOwner"] is True
                                      and snapshot["runningPids"])
        )):
            return bool(managed_signals)
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            receipt["signals"].append({"signal": sig.name, "sent": False, "reason": "group_not_found"})
            return bool(managed_signals)
        receipt["signals"].append({"signal": sig.name, "sent": True,
                                   "observedPids": resources._worker_signal_pids if resources is not None
                                                   else snapshot["runningPids"],
                                   "ownershipBasis": "live_created_leader_pgid" if leader_confirms_group
                                                     else "new_session_same_uid_group_observation"})
        receipt["terminated" if sig == signal.SIGTERM else "killed"] = True
        if resources is not None:
            resources.receipt["forced"] = True
        persist()
        return True

    persist()
    try:
        if resources is not None and not resources.baseline():
            receipt["supervisionError"] = {"type": "ManagedServiceBaselineNotClear"}
            return receipt
        log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as log:
            process = subprocess.Popen(
                command, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
            receipt.update({"pid": process.pid, "pgid": process.pid, "spawnCount": 1,
                            "phase": "started", "leaderCleanup": "running",
                            "groupOwnership": "created_new_session"})
            persist()  # Trusted started evidence precedes any wait or result parsing.
            if resources is not None:
                resources.start_worker(process)
            observe()
            if resources is None:
                try:
                    process.wait(timeout=max(0.001, business_deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    receipt["businessDeadlineReached"] = True
                    persist()
            else:
                while process.returncode is None and time.monotonic() < business_deadline:
                    time.sleep(min(0.05, max(0, business_deadline - time.monotonic())))
                    observe()
                if process.returncode is None:
                    receipt["businessDeadlineReached"] = True
                    persist()
            cleanup_end = time.monotonic() + cleanup_seconds
            force_end = cleanup_end + grace_seconds
            kill_reserve = min(0.5, grace_seconds / 2)
            snapshot = wait_group(max(0, cleanup_end - time.monotonic()))
            if not settled(snapshot):
                signal_owned(signal.SIGTERM)
                snapshot = wait_group(max(0, force_end - kill_reserve - time.monotonic()))
            if not settled(snapshot):
                signal_owned(signal.SIGKILL)
                # Reserve final observation/reaping within the existing grace,
                # never append a second grace window to the frozen allocator.
                snapshot = wait_group(max(0, force_end - time.monotonic()))
            receipt["groupCleanup"] = "settled" if worker_settled(snapshot) else "unknown"
            receipt["groupDisappearanceObserved"] = snapshot["observed"] and not snapshot["members"]
    except BaseException as error:
        receipt["supervisionError"] = {"type": type(error).__name__}
        if process is not None:
            # Cleanup on interruption follows the same observed-ownership policy.
            signal_owned(signal.SIGKILL)
            snapshot = wait_group(max(0.1, grace_seconds))
            receipt["groupCleanup"] = "settled" if worker_settled(snapshot) else "unknown"
        raise
    finally:
        try:
            if resources is not None:
                # The last global observation, not worker-written cleanup state,
                # decides whether the managed service can be called settled.
                if process is not None:
                    resources.observe()
                resources.finish()
        except BaseException as error:
            receipt["managedResources"]["status"] = "unknown"
            receipt["supervisionError"] = {"type": type(error).__name__}
            raise
        finally:
            receipt["phase"] = "terminal"
            persist()
    return receipt


def _worker_sandbox_access(
    *, python: Path, worker_site: Path, private_dir: Path, workspace: Path, output_dir: Path,
    oracle_roots: list[Path], process_receipt_path: Path, native_user_config_root: Path,
    runtime_read_roots: list[Path], runtime_write_roots: list[Path] | None = None,
    runtime_environment: dict[str, str] | None = None, managed_service: dict[str, Any] | None = None,
) -> tuple[str, dict[str, str]]:
    """Shape the exact production policy/environment without creating files.

    Preparation may run an arbitrary staged command under this same policy and
    pass its environment and managed_service to _supervise. The caller creates
    private_dir/tmp, writes the policy, and keeps its receipt outside all grants.
    """
    private_dir = private_dir.expanduser().resolve()
    workspace = workspace.expanduser().resolve()
    output = output_dir.expanduser().resolve()
    worker_site = worker_site.expanduser().resolve()
    process_receipt_path = process_receipt_path.expanduser().resolve()
    native_root = native_user_config_root.expanduser().resolve()
    runtime_writes = [root.expanduser().resolve() for root in (runtime_write_roots or [])]
    writable = [private_dir, workspace, output, *runtime_writes]
    if any(_inside(process_receipt_path, root) for root in writable):
        raise ValueError("trusted process receipt must be outside worker writable roots")
    if any(_overlap(worker_site, root) for root in writable):
        raise ValueError("staged worker modules must be outside worker writable roots")
    if any(_overlap(worker_site, root.expanduser().resolve()) for root in oracle_roots):
        raise ValueError("worker modules must be staged outside oracle trees")
    if _inside(process_receipt_path, native_root):
        raise ValueError("trusted process receipt must be outside native config/auth root")
    additions = runtime_environment or {}
    allowed_runtime_environment = {
        "PATH", "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "APPIUM_HOME",
        "APPIUM_TMP_DIR", "TMPDIR", "npm_config_cache", "NODE_COMPILE_CACHE",
    }
    if any(key not in allowed_runtime_environment or not isinstance(value, str) or "\0" in value
           for key, value in additions.items()):
        raise ValueError("runtime environment must contain only explicit managed runtime settings")
    if "TMPDIR" in additions or "NODE_COMPILE_CACHE" in additions:
        managed_tmp = Path(managed_service["root"]) / "tmp" if managed_service is not None else None
        if managed_tmp is None or managed_tmp.resolve() not in runtime_writes:
            raise ValueError("runtime environment temporary paths require the exact writable managed tmp root")
        if "TMPDIR" in additions and additions["TMPDIR"] != str(managed_tmp):
            raise ValueError("runtime environment TMPDIR must be the frozen managed tmp root")
        if "NODE_COMPILE_CACHE" in additions and (
            not Path(additions["NODE_COMPILE_CACHE"]).is_absolute()
            or not _inside(Path(additions["NODE_COMPILE_CACHE"]).resolve(), managed_tmp.resolve())
        ):
            raise ValueError("runtime environment Node cache must be inside managed tmp")
    lock_directories: list[Path] = []
    account_directories: list[Path] = []
    if managed_service is not None:
        account_home = Path(managed_service["root"]).parent
        library = account_home / "Library"
        support = library / "Application Support"
        lock_directories = [library, support, support / "appium-connect-agent"]
        account_directories = [account_home, *account_home.parents, *lock_directories]
    policy = sandbox_policy(
        [*oracle_roots, process_receipt_path], worker_root=private_dir,
        read_roots=[*runtime_read_roots, worker_site, python.absolute(), python.resolve(),
                    *([Path("/usr/sbin/lsof")] if managed_service is not None else [])],
        write_roots=[workspace, output, *runtime_writes],
        write_mode_roots=lock_directories[-1:],
        directory_read_paths=account_directories,
        directory_create_paths=lock_directories,
        directory_write_paths=[Path(managed_service["root"]) / "driver-home"] if managed_service is not None else [],
        native_user_config_root=native_root,
    )
    allowed_environment = (
        "HOME", "PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR",
        "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
    )
    environment = {key: os.environ[key] for key in allowed_environment if key in os.environ}
    environment.update({"PYTHONPATH": str(worker_site), "PYTHONDONTWRITEBYTECODE": "1",
                        "TMPDIR": str(private_dir / "tmp")})
    environment.update(additions)
    return policy, environment


def run_fsq_worker(
    request: dict[str, Any], *, python: Path, worker_site: Path,
    private_dir: Path, oracle_roots: list[Path], process_receipt_path: Path,
    runtime_read_roots: list[Path], cleanup_seconds: float = 180, grace_seconds: float = 10,
    native_user_config_root: Path | None = None,
    runtime_write_roots: list[Path] | None = None,
    runtime_environment: dict[str, str] | None = None,
    managed_service: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run native FSQ using explicit runtime reads and only owned writable roots.

    Required parent inputs: every canonical oracle/source-copy/result root,
    frozen native package/venv/base-Python/ADB read roots, and a trusted receipt
    path outside all worker writable roots. Native config/auth stays at the
    original native root (default ~/.fsq), with narrowly scoped writer grants.
    """
    sandbox = Path("/usr/bin/sandbox-exec")
    if not sandbox.is_file():
        raise RuntimeError("native FSQ worker requires the reviewed macOS sandbox")
    private_dir = private_dir.expanduser().resolve()
    workspace = Path(request["workspace"]).expanduser().resolve()
    output = Path(request["outputDir"]).expanduser().resolve()
    worker_site = worker_site.expanduser().resolve()
    process_receipt_path = process_receipt_path.expanduser().resolve()
    native_root = Path(request.get("userConfigRoot", Path.home() / ".fsq")).expanduser().resolve()
    if native_user_config_root is not None and native_user_config_root.expanduser().resolve() != native_root:
        raise ValueError("native auth policy root must match the unmodified native loader root")
    policy, environment = _worker_sandbox_access(
        python=python, worker_site=worker_site, private_dir=private_dir, workspace=workspace,
        output_dir=output, oracle_roots=oracle_roots, process_receipt_path=process_receipt_path,
        native_user_config_root=native_root, runtime_read_roots=runtime_read_roots,
        runtime_write_roots=runtime_write_roots, runtime_environment=runtime_environment,
        managed_service=managed_service,
    )
    private_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    temporary_dir = private_dir / "tmp"
    temporary_dir.mkdir(mode=0o700)
    request_path = private_dir / "request.json"
    output_path = private_dir / "worker-result.json"
    policy_path = private_dir / "oracle-isolation.sb"
    private_json(request_path, request)
    descriptor = os.open(policy_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(policy)
    command = [str(sandbox), "-f", str(policy_path), str(python), "-B", "-m",
               "fsq_androidworld_eval.fsq_worker", "--request", str(request_path),
               "--output", str(output_path)]
    process = _supervise(
        command, cwd=workspace, environment=environment, log_path=private_dir / "worker.log",
        business_deadline=request["businessDeadlineMonotonic"], cleanup_seconds=cleanup_seconds,
        grace_seconds=grace_seconds, receipt_path=process_receipt_path, managed_service=managed_service,
    )
    # Persist independently even if a controlled supervisor adapter supplies the receipt.
    private_json(process_receipt_path, process)
    result: dict[str, Any] | None = None
    result_error: dict[str, str] | None = None
    result_reference = None
    try:
        if not output_path.is_file():
            result_error = {"type": "MissingWorkerResult", "reason": "no_worker_result"}
        else:
            if output_path.is_symlink():
                raise ValueError("FSQ worker result cannot be a symlink")
            result_reference = artifact_reference(output_path, private_dir)
            parsed = json.loads(output_path.read_text())
            if not isinstance(parsed, dict):
                raise ValueError("FSQ worker result must be an object")
            result = parsed
    except (OSError, ValueError) as error:
        result_error = {"type": type(error).__name__, "reason": "invalid_worker_result"}
    log_reference = None
    log_error = None
    try:
        log_reference = artifact_reference(private_dir / "worker.log", private_dir)
    except OSError as error:
        log_error = {"type": type(error).__name__, "reason": "unavailable_worker_log"}
    complete = result is not None and process["workerExitObserved"]
    if managed_service is not None:
        managed = process.get("managedResources", {})
        complete = (complete and managed.get("schemaVersion") == 1 and managed.get("status") == "settled"
                    and managed.get("baselineClear") is True and managed.get("terminalServices") == []
                    and managed.get("service") == managed_service and managed.get("forced") is False
                    and process.get("groupCleanup") == "settled"
                    and process.get("exitCode") == 0 and not process.get("supervisionError")
                    and not process.get("businessDeadlineReached")
                    and not process.get("terminated") and not process.get("killed"))
    return {
        "process": process, "result": result, "resultError": result_error,
        "resultReference": result_reference,
        "logReference": log_reference, "logError": log_error,
        "sandboxSha256": hashlib.sha256(policy.encode()).hexdigest(),
        "completionEvidence": "worker_result_and_observed_exit" if complete else "no_complete_worker_result",
        "restoration": "not_provided_by_native_driver_close",
    }
