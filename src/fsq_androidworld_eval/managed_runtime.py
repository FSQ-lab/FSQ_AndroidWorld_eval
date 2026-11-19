"""Read-only identity and least-privilege access for the native managed backend.

No Runtime is imported, runtime executable launched, lock acquired, installation changed,
service contacted, or device inspected. macOS otool reads linked-image metadata;
it never runs the inspected image. Mutable service records/cache/lock bytes are
not frozen: they are not evidence of process ownership or successful settlement.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
from typing import Any

BACKEND = "appium_connect_agent"
APPIUM_VERSION = "3.7.0"
DRIVER_VERSION = "8.7.0"


def _account_home() -> Path:
    # The backend uses the login account, not HOME (the worker has a private HOME).
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _file(path: Path) -> dict[str, Any]:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"runtime identity must be a regular file: {path}")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "sizeBytes": info.st_size}


def _owned(path: Path, *, directory: bool, private: bool = False) -> None:
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022
            or (not directory and info.st_nlink != 1)
            or (private and stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600))):
        raise ValueError(f"unsafe managed runtime ownership or permissions: {path}")


def _json(path: Path, *, private: bool = False) -> Any:
    _owned(path, directory=False, private=private)
    if path.stat().st_size > 1024 * 1024:
        raise ValueError(f"oversized managed metadata: {path}")
    return json.loads(path.read_text())


def _tree(root: Path, *, frozen_peers: tuple[Path, ...] = ()) -> dict[str, Any]:
    """Complete installed bytes; links may target only this tree or frozen peers.

    Managed Appium and driver-home form one immutable installation. Their npm
    cross-link is retained here; target bytes are hashed by the peer's full tree.
    Mutable records/tmp/cache are deliberately never supplied as frozen peers.
    """
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"runtime identity root must be a nonsymlink directory: {root}")
    files = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if "__pycache__" in relative.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        if path.is_symlink():
            target = path.resolve(strict=True)
            if not any(target.is_relative_to(boundary) for boundary in (root, *frozen_peers)):
                raise ValueError(f"symlink escapes frozen runtime tree: {path}")
            files.append({"path": relative.as_posix(), "symlink": os.readlink(path), "resolvedTarget": str(target)})
        elif path.is_file():
            files.append({**_file(path), "path": relative.as_posix()})
        elif not path.is_dir():
            raise ValueError(f"unsupported object in frozen runtime tree: {path}")
    if not files:
        raise ValueError(f"empty runtime identity tree: {root}")
    return {"path": str(root), "sha256": _digest(files), "files": files}


def _executable(name: str) -> Path:
    candidate = shutil.which(name)
    if candidate is None or not Path(candidate).is_absolute():
        raise ValueError(f"managed runtime requires an absolute {name} executable")
    path = Path(candidate).resolve(strict=True)
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"managed runtime executable is unavailable: {path}")
    return path


def _configured_root(keys: tuple[str, ...], required_file: str) -> Path:
    candidates = [Path(os.environ[key]).expanduser() for key in keys if os.environ.get(key, "").strip()]
    if keys == ("JAVA_HOME",):
        jvms = Path("/Library/Java/JavaVirtualMachines")
        if jvms.is_dir():
            candidates.extend(path / "Contents" / "Home" for path in sorted(jvms.iterdir(), reverse=True))
        candidates.extend(Path(prefix) / "opt/openjdk/libexec/openjdk.jdk/Contents/Home" for prefix in ("/opt/homebrew", "/usr/local"))
    else:
        adb = shutil.which("adb")
        if adb and Path(adb).resolve().parent.name == "platform-tools":
            candidates.append(Path(adb).resolve().parent.parent)
        candidates.append(Path.home() / "Library" / "Android" / "sdk")
    for candidate in candidates:
        if candidate.is_absolute() and (candidate / required_file).is_file():
            return candidate.resolve(strict=True)
    raise ValueError(f"managed runtime requires {keys[0]} with {required_file}")


def _image_aliases(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    """Expand symlink prefixes without discarding the still-unresolved suffix."""
    current = Path(os.path.normpath(path))
    aliases = []
    symlinks = []
    seen = set()
    while True:
        if current in seen or len(aliases) > 256:
            raise ValueError(f"cyclic runtime library alias: {path}")
        seen.add(current)
        aliases.append(str(current))
        for index in range(1, len(current.parts)):
            prefix = Path(*current.parts[:index + 1])
            if not prefix.is_symlink():
                continue
            target = os.readlink(prefix)
            symlinks.append({"path": str(prefix), "target": target})
            expanded = Path(target) if Path(target).is_absolute() else prefix.parent / target
            current = Path(os.path.normpath(expanded.joinpath(*current.parts[index + 1:])))
            break
        else:
            if current.resolve(strict=True) != current:
                raise ValueError(f"unresolved runtime library alias: {path}")
            return aliases, symlinks


def _linked_images(executables: list[Path]) -> list[dict[str, Any]]:
    """Freeze non-system Mach-O dependency closure, including Homebrew aliases."""
    pending = [(path, path.parent, ()) for path in executables]
    seen: set[Path] = set()
    libraries: dict[str, dict[str, Any]] = {}
    magic = {b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca", b"\xca\xfe\xba\xbf"}
    while pending:
        path, executable_dir, inherited = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        with path.open("rb") as stream:
            if stream.read(4) not in magic:
                continue
        commands = []
        for flag in ("-l", "-L"):
            result = subprocess.run(["/usr/bin/otool", flag, str(path)], capture_output=True, text=True, check=False, timeout=30)
            if result.returncode:
                raise ValueError(f"cannot inspect managed runtime linked images: {path}")
            commands.append(result.stdout)
        runpaths = list(inherited)
        lines = commands[0].splitlines()
        for index, line in enumerate(lines):
            if line.strip() == "cmd LC_RPATH":
                for entry in lines[index + 1:index + 4]:
                    if entry.strip().startswith("path "):
                        value = entry.strip()[5:].split(" (offset", 1)[0]
                        value = value.replace("@loader_path", str(path.parent)).replace("@executable_path", str(executable_dir))
                        runpaths.append(Path(value))
        for line in commands[1].splitlines():
            if " (compatibility version" not in line:
                continue
            value = line.strip().split(" (compatibility version", 1)[0]
            if value.startswith(("/usr/lib/", "/System/Library/")):
                continue  # OS shared-cache images are part of the host sandbox policy.
            if value.startswith("@rpath/"):
                candidates = [root / value[len("@rpath/"):] for root in runpaths]
            else:
                value = value.replace("@loader_path", str(path.parent)).replace("@executable_path", str(executable_dir))
                candidates = [Path(value)]
            candidate = next((candidate for candidate in candidates if candidate.is_absolute() and candidate.is_file()), None)
            if candidate is None:
                raise ValueError(f"unresolved runtime library {value} in {path}")
            candidate = Path(os.path.normpath(candidate))
            resolved = candidate.resolve(strict=True)
            aliases, symlinks = _image_aliases(candidate)
            libraries[str(candidate)] = {"loadPath": str(candidate), "aliasPaths": aliases, "symlinks": symlinks, **_file(resolved)}
            # Preserve the loader spelling for its @loader_path and LC_RPATH dependencies.
            pending.append((candidate, executable_dir, tuple(runpaths)))
    return [libraries[key] for key in sorted(libraries)]


def _runtime_configurations(images: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pin OpenSSL's compiled default config, not its surrounding etc directory."""
    configurations = {}
    for image in images:
        library = Path(image["path"])
        if not library.name.startswith("libcrypto."):
            continue
        # Read the linked image's compiled version string; never invoke openssl.
        directories = set(re.findall(rb'OPENSSLDIR: "([^"\x00]+)"', library.read_bytes()))
        if len(directories) != 1:
            raise ValueError(f"missing or ambiguous OpenSSL default configuration directory: {library}")
        for raw in directories:
            directory = Path(os.fsdecode(raw))
            if not directory.is_absolute() or ".." in directory.parts:
                raise ValueError(f"invalid OpenSSL default configuration directory: {library}")
            config = directory / "openssl.cnf"
            aliases, symlinks = _image_aliases(config)
            configurations[str(config)] = {"kind": "openssl_default_config", "loadPath": str(config),
                                           "aliasPaths": aliases, "symlinks": symlinks, **_file(config.resolve(strict=True))}
    return [configurations[key] for key in sorted(configurations)]


def _access_values(identity: dict[str, Any]) -> dict[str, Any]:
    root = Path(identity["root"])
    node = Path(identity["node"]["path"])
    java = Path(identity["java"]["path"])
    sdk = Path(identity["sdkRoot"])
    lock = Path(identity["accountLock"])
    # Runtime validates directory entries and reads its mutable caches as well as install bytes.
    reads = {root, node, java, lock.parent}
    reads.update(Path(tree["path"]) for tree in identity["sdk"])
    for library in [*identity["linkedImages"], *identity["configurations"]]:
        reads.update((Path(library["loadPath"]), Path(library["path"])))
        reads.update(Path(path) for path in library["aliasPaths"])
    writes = {root / name for name in ("records", "tmp", "cache")} | {lock}
    environment = {
        "PATH": os.pathsep.join(map(str, (node.parent, java / "bin", sdk / "platform-tools", Path("/usr/bin"), Path("/bin"), Path("/usr/sbin"), Path("/sbin")))),
        "JAVA_HOME": str(java), "ANDROID_HOME": str(sdk), "ANDROID_SDK_ROOT": str(sdk),
        "APPIUM_HOME": str(root / "driver-home"), "APPIUM_TMP_DIR": str(root / "tmp"),
        "TMPDIR": str(root / "tmp"), "npm_config_cache": str(root / "cache"),
        "NODE_COMPILE_CACHE": str(root / "tmp" / "node-compile-cache"),
    }
    return {"readRoots": sorted(map(str, reads)), "writeRoots": sorted(map(str, writes)), "environment": environment,
            "service": {"nodePath": str(node), "appiumEntry": identity["appiumEntry"], "root": str(root)}}


def managed_runtime_identity() -> dict[str, Any]:
    """Freeze an existing, idle account installation; never initialize or repair it."""
    home = _account_home()
    if not home.is_absolute() or home.resolve(strict=True) != home:
        raise ValueError("managed account home must be canonical and absolute")
    root = home / ".appium-connect-agent"
    _owned(root, directory=True, private=True)
    expected = {"managed.json", "appium", "driver-home", "records", "tmp", "cache"}
    if {entry.name for entry in root.iterdir()} != expected:
        raise ValueError("managed runtime root has missing or unrecognized entries")
    if _json(root / "managed.json", private=True) != {"owner": "appium-connect-agent", "schema": 1}:
        raise ValueError("managed runtime ownership marker mismatch")
    for name in expected - {"managed.json"}:
        _owned(root / name, directory=True)
    records = root / "records"
    if {entry.name for entry in records.iterdir()} - {"installation.json", "service.json", "maintenance.json"}:
        raise ValueError("unrecognized managed runtime record")
    installation = _json(records / "installation.json")
    if (not isinstance(installation, dict) or set(installation) != {"schema", "state", "operation_id", "combination_id", "changed"}
            or type(installation["schema"]) is not int or installation["schema"] != 1 or installation["state"] != "complete"
            or installation["combination_id"] != "macos-android-uiautomator2" or type(installation["changed"]) is not bool
            or not isinstance(installation["operation_id"], str) or not installation["operation_id"]):
        raise ValueError("managed runtime installation is not complete")
    service = records / "service.json"
    if service.exists() or service.is_symlink():
        state = _json(service, private=True)
        if (not isinstance(state, dict) or set(state) != {"schema", "state", "operation_id", "host", "port", "base_path"}
                or type(state["schema"]) is not int or state["schema"] != 1 or state["state"] != "stopped"
                or state["host"] not in {"127.0.0.1", "::1"} or type(state["port"]) is not int or not 1 <= state["port"] <= 65535
                or not isinstance(state["operation_id"], str) or not state["operation_id"] or not isinstance(state["base_path"], str)):
            raise ValueError("managed runtime service record is not stopped")
    maintenance = records / "maintenance.json"
    if maintenance.exists() or maintenance.is_symlink():
        state = _json(maintenance, private=True)
        if (not isinstance(state, dict) or set(state) != {"schema", "state", "operation_id", "operation", "driver", "may_have_changed"}
                or type(state["schema"]) is not int or state["schema"] != 1 or state["state"] not in {"complete", "failed"}
                or state["operation"] not in {"driver_install", "driver_doctor"} or state["driver"] not in {"uiautomator2", "xcuitest", "mac2"}
                or type(state["may_have_changed"]) is not bool):
            raise ValueError("managed runtime maintenance is not settled")
    appium = root / "appium" / "node_modules" / "appium"
    driver = root / "driver-home" / "node_modules" / "appium-uiautomator2-driver"
    for package, name, version in ((appium, "appium", APPIUM_VERSION), (driver, "appium-uiautomator2-driver", DRIVER_VERSION)):
        _owned(package, directory=True)
        metadata = _json(package / "package.json")
        if not isinstance(metadata, dict) or metadata.get("name") != name or metadata.get("version") != version:
            raise ValueError(f"managed runtime requires {name} exactly {version}")
    entry = appium / "index.js"
    _owned(entry, directory=False)
    lock = home / "Library" / "Application Support" / "appium-connect-agent" / "runtime.lock"
    _owned(lock.parent, directory=True, private=True)
    if lock.exists() or lock.is_symlink():
        _owned(lock, directory=False, private=True)
    node = _executable("node")
    java = _configured_root(("JAVA_HOME",), "bin/java")
    if not (java / "release").is_file():
        raise ValueError("managed runtime JAVA_HOME release metadata missing")
    sdk = _configured_root(("ANDROID_HOME", "ANDROID_SDK_ROOT"), "platform-tools/source.properties")
    if not (sdk / "platform-tools" / "adb").is_file():
        raise ValueError("managed runtime SDK adb missing")
    sdk_dirs = [sdk / name for name in ("platform-tools", "build-tools", "platforms") if (sdk / name).is_dir()]
    identity = {
        "schemaVersion": 1, "backend": BACKEND, "root": str(root), "accountLock": str(lock),
        "appiumVersion": APPIUM_VERSION, "driverVersion": DRIVER_VERSION, "appiumEntry": str(entry),
        "marker": _file(root / "managed.json"), "installation": _file(records / "installation.json"),
        "appium": _tree(root / "appium", frozen_peers=(root / "driver-home",)),
        "driverHome": _tree(root / "driver-home", frozen_peers=(root / "appium",)),
        "node": _file(node), "java": _tree(java), "sdkRoot": str(sdk), "sdk": [_tree(path) for path in sdk_dirs],
        "linkedImages": _linked_images([node, java / "bin" / "java"]),
    }
    identity["configurations"] = _runtime_configurations(identity["linkedImages"])
    identity.update(_access_values(identity))
    return identity


def managed_runtime_access(identity: dict[str, Any]) -> dict[str, Any]:
    """Project a verified frozen managedRuntime identity to supervisor keywords.

    Call only after load_manifest has revalidated the complete identity. This
    helper never re-observes mutable records or trusts them as settlement proof.
    Oracle deny rules remain authoritative over every runtime allow rule.
    """
    try:
        if (identity["schemaVersion"] != 1 or identity["backend"] != BACKEND or identity["appiumVersion"] != APPIUM_VERSION
                or identity["driverVersion"] != DRIVER_VERSION):
            raise ValueError("unsupported managed runtime identity")
        expected = _access_values(identity)
        if any(identity[key] != value for key, value in expected.items()):
            raise ValueError("managed runtime access bindings changed")
        root = Path(identity["root"])
        if (not root.is_absolute() or root.name != ".appium-connect-agent" or ".." in root.parts
                or Path(identity["accountLock"]) != root.parent / "Library" / "Application Support" / "appium-connect-agent" / "runtime.lock"
                or Path(identity["appiumEntry"]) != root / "appium" / "node_modules" / "appium" / "index.js"
                or any(not Path(path).is_absolute() or ".." in Path(path).parts for key in ("readRoots", "writeRoots") for path in identity[key])):
            raise ValueError("invalid managed runtime path binding")
    except (KeyError, TypeError) as error:
        raise ValueError("invalid managed runtime identity shape") from error
    return {
        "runtime_read_roots": [Path(path) for path in identity["readRoots"]],
        "runtime_write_roots": [Path(path) for path in identity["writeRoots"]],
        "runtime_environment": dict(identity["environment"]),
        "managed_service": dict(identity["service"]),
    }
