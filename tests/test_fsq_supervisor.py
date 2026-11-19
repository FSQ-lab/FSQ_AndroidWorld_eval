import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from fsq_androidworld_eval import fsq_supervisor as supervisor
from fsq_androidworld_eval.fsq_supervisor import _group_snapshot, _supervise, run_fsq_worker, sandbox_policy


def test_process_exit_is_observed_without_fabricated_completion(tmp_path):
    receipt = _supervise(
        [sys.executable, "-B", "-c", "raise SystemExit(7)"],
        cwd=tmp_path, environment=dict(os.environ), log_path=tmp_path / "worker.log",
        business_deadline=time.monotonic() + 10, cleanup_seconds=0.1, grace_seconds=0.1,
    )
    assert receipt["exitCode"] == 7
    assert receipt["workerExitObserved"] is True
    assert receipt["businessDeadlineReached"] is False
    assert receipt["spawnCount"] == 1
    assert receipt["groupCleanup"] == "settled"
    assert receipt["leaderCleanup"] == "reaped"
    assert receipt["pgid"] == receipt["pid"]


def test_deadline_terminates_one_worker_without_business_retry(tmp_path):
    receipt = _supervise(
        [sys.executable, "-B", "-c", "import time; time.sleep(60)"],
        cwd=tmp_path, environment=dict(os.environ), log_path=tmp_path / "worker.log",
        business_deadline=time.monotonic() + 0.03, cleanup_seconds=0.02, grace_seconds=0.05,
    )
    assert receipt["businessDeadlineReached"] is True
    assert receipt["terminated"] is True
    assert receipt["exitCode"] != 0
    assert receipt["workerExitObserved"] is True
    assert receipt["spawnCount"] == 1
    with pytest.raises(ProcessLookupError):
        os.kill(receipt["pid"], 0)


def test_oracle_tree_cannot_contain_worker_workspace(tmp_path):
    oracle = tmp_path / "oracle"
    with pytest.raises(ValueError, match="outside"):
        sandbox_policy([oracle], worker_root=oracle / "agent")
    with pytest.raises(ValueError, match="outside"):
        sandbox_policy([oracle], worker_root=oracle)


def test_invalid_window_fails_before_process_or_log(tmp_path):
    with pytest.raises(ValueError, match="negative"):
        _supervise([sys.executable], cwd=tmp_path, environment={},
                   log_path=tmp_path / "not-created", business_deadline=0,
                   cleanup_seconds=-1, grace_seconds=0)
    assert not (tmp_path / "not-created").exists()


def test_writable_root_cannot_contain_oracle_or_readonly_staging(tmp_path):
    with pytest.raises(ValueError, match="outside"):
        sandbox_policy([tmp_path / "owned" / "oracle"], worker_root=tmp_path / "owned")
    with pytest.raises(ValueError, match="outside"):
        sandbox_policy([tmp_path / "oracle"], worker_root=tmp_path / "worker",
                       write_roots=[tmp_path / "oracle" / "nested"])




@pytest.mark.parametrize("broad", [Path("/"), Path.home(), Path("/private"), Path("/tmp")])
def test_broad_runtime_root_is_not_a_read_allowlist(tmp_path, broad):
    with pytest.raises(ValueError, match="explicit"):
        sandbox_policy([], worker_root=tmp_path / "worker", read_roots=[broad])


def test_native_auth_permissions_are_precise_and_reject_oracle_overlap(tmp_path):
    native_root = tmp_path / "native-fsq-user"
    with pytest.raises(ValueError, match="separate"):
        sandbox_policy([native_root], worker_root=tmp_path / "worker",
                       native_user_config_root=native_root)
    with pytest.raises(ValueError, match="broaden"):
        sandbox_policy([], worker_root=tmp_path / "worker", read_roots=[tmp_path],
                       native_user_config_root=native_root)


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("sandbox-exec"),
                    reason="requires macOS Seatbelt")
def test_directory_write_access_does_not_authorize_contents_or_mutation(tmp_path):
    worker = tmp_path / "worker"
    driver = tmp_path / "driver-home"
    worker.mkdir()
    driver.mkdir()
    canary = driver / "immutable"
    canary.write_text("retained")
    before_mode = driver.stat().st_mode
    python = Path(sys.executable).absolute()
    policy = sandbox_policy(
        [], worker_root=worker,
        read_roots=[python, python.resolve(), Path(sys.base_prefix), driver],
        directory_write_paths=[driver],
    )
    path = worker / "policy.sb"
    path.write_text(policy)
    probe = '''import json, os, pathlib, sys
p = pathlib.Path(sys.argv[1])
denied = []
for name, operation in [
    ("data", lambda: (p / "immutable").write_text("BAD")),
    ("create", lambda: (p / "new").write_text("BAD")),
    ("mkdir", lambda: (p / "newdir").mkdir()),
    ("mode", lambda: p.chmod(0o700)),
    ("unlink", lambda: (p / "immutable").unlink()),
]:
    try:
        operation()
    except PermissionError:
        denied.append(name)
print(json.dumps({"writeAccess": os.access(p, os.W_OK), "denied": denied}))
'''
    result = subprocess.run(
        ["sandbox-exec", "-f", str(path), str(python), "-I", "-S", "-B", "-c", probe, str(driver)],
        cwd=worker, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "writeAccess": True, "denied": ["data", "create", "mkdir", "mode", "unlink"],
    }
    assert canary.read_text() == "retained"
    assert driver.stat().st_mode == before_mode
    assert not (driver / "new").exists()
    assert not (driver / "newdir").exists()


@pytest.mark.parametrize("leader_exits", [False, True])
def test_same_owned_group_child_is_settled_after_leader_exit_or_term(tmp_path, leader_exits):
    pid_file = tmp_path / "owned-pids.json"
    source = """
import json, os, signal, sys, time
from pathlib import Path
pid_file = Path(sys.argv[1])
child = os.fork()
if child == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    pid_file.write_text(json.dumps({'leader': os.getppid(), 'child': os.getpid(), 'pgid': os.getpgrp()}))
    while True:
        time.sleep(1)
while not pid_file.exists():
    time.sleep(.005)
if sys.argv[2] == 'exit':
    raise SystemExit(0)
while True:
    time.sleep(1)
"""
    receipt = None
    try:
        receipt = _supervise(
            [sys.executable, "-B", "-c", source, str(pid_file), "exit" if leader_exits else "wait"],
            cwd=tmp_path, environment=dict(os.environ), log_path=tmp_path / "group.log",
            business_deadline=time.monotonic() + (10 if leader_exits else 0.5),
            cleanup_seconds=0.1, grace_seconds=0.15, receipt_path=tmp_path / "process.json",
        )
        pids = json.loads(pid_file.read_text())
        assert pids["pgid"] == receipt["pgid"] == receipt["pid"] == pids["leader"]
        assert receipt["businessDeadlineReached"] is not leader_exits
        assert receipt["workerExitObserved"] is True
        assert receipt["leaderCleanup"] == "reaped"
        assert receipt["terminated"] is True
        assert receipt["killed"] is True
        assert receipt["groupCleanup"] == "settled"
        assert receipt["groupObservation"]["runningPids"] == []
        assert any(pids["child"] in entry["observation"].get("runningPids", [])
                   for entry in receipt["groupObservations"])
        final = _group_snapshot(pids["pgid"], os.getuid())
        assert final["observed"] is True
        assert pids["child"] not in final["runningPids"]
        assert json.loads((tmp_path / "process.json").read_text()) == receipt
    finally:
        # Only the probe's freshly created process group can be signaled.
        group = receipt["pgid"] if receipt else None
        if group is None and (tmp_path / "process.json").is_file():
            group = json.loads((tmp_path / "process.json").read_text()).get("pgid")
        if group is not None:
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_process_table_uncertainty_never_claims_group_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "_group_snapshot", lambda *_: {
        "observed": False, "sameOwner": None, "members": None,
        "runningPids": None, "error": "ControlledUnavailable"})
    receipt = _supervise(
        [sys.executable, "-B", "-c", "raise SystemExit(0)"], cwd=tmp_path,
        environment=dict(os.environ), log_path=tmp_path / "unknown.log",
        business_deadline=time.monotonic() + 10, cleanup_seconds=0, grace_seconds=0,
        receipt_path=tmp_path / "process.json",
    )
    assert receipt["workerExitObserved"] is True
    assert receipt["leaderCleanup"] == "reaped"
    assert receipt["groupCleanup"] == "unknown"
    assert receipt["signals"] == []
    assert json.loads((tmp_path / "process.json").read_text()) == receipt


def test_unknown_process_table_cleans_known_leader_without_claiming_group_settled(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "_group_snapshot", lambda *_: {
        "observed": False, "sameOwner": None, "members": None,
        "runningPids": None, "error": "ControlledUnavailable"})
    receipt = _supervise(
        [sys.executable, "-B", "-c", "import time; time.sleep(60)"], cwd=tmp_path,
        environment=dict(os.environ), log_path=tmp_path / "unknown-running.log",
        business_deadline=time.monotonic() + 0.1, cleanup_seconds=0, grace_seconds=0.3,
        receipt_path=tmp_path / "process.json",
    )
    assert receipt["workerExitObserved"] is True
    assert receipt["groupCleanup"] == "unknown"
    assert receipt["terminated"] is True
    assert receipt["signals"][0]["ownershipBasis"] == "live_created_leader_pgid"
    assert receipt["signals"][0]["observedPids"] is None
    assert json.loads((tmp_path / "process.json").read_text()) == receipt


def test_supervision_exception_preserves_terminal_process_evidence(tmp_path, monkeypatch):
    original = supervisor._group_snapshot
    calls = 0
    def interrupt_once(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("controlled supervisor interruption")
        return original(*args)
    monkeypatch.setattr(supervisor, "_group_snapshot", interrupt_once)
    receipt_path = tmp_path / "process.json"
    with pytest.raises(RuntimeError, match="controlled"):
        _supervise([sys.executable, "-B", "-c", "import time; time.sleep(60)"],
                   cwd=tmp_path, environment=dict(os.environ), log_path=tmp_path / "exception.log",
                   business_deadline=time.monotonic() + 10, cleanup_seconds=0,
                   grace_seconds=0.2, receipt_path=receipt_path)
    receipt = json.loads(receipt_path.read_text())
    assert receipt["spawnCount"] == 1
    assert receipt["phase"] == "terminal"
    assert receipt["supervisionError"]["type"] == "RuntimeError"
    assert receipt["workerExitObserved"] is True
    assert receipt["groupCleanup"] == "settled"
    assert receipt["killed"] is True


@pytest.mark.parametrize("payload,error_type", [('{"truncated":', "JSONDecodeError"),
                                              ("[]", "ValueError"), (None, "MissingWorkerResult")])
def test_malformed_result_keeps_consumer_visible_forced_receipt(tmp_path, monkeypatch, payload, error_type):
    real_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda path: path == Path("/usr/bin/sandbox-exec") or real_is_file(path))
    receipt = {"pid": 999999, "pgid": 999999, "exitCode": -9,
               "businessDeadlineReached": True, "terminated": True, "killed": True,
               "workerExitObserved": True, "spawnCount": 1, "groupCleanup": "unknown"}
    def controlled_supervisor(*args, **kwargs):
        assert Path(kwargs["environment"]["TMPDIR"]) == kwargs["log_path"].parent / "tmp"
        assert Path(kwargs["environment"]["TMPDIR"]).is_dir()
        kwargs["log_path"].write_text("controlled offline worker")
        if payload is not None:
            (kwargs["log_path"].parent / "worker-result.json").write_text(payload)
        return receipt
    monkeypatch.setattr(supervisor, "_supervise", controlled_supervisor)
    workspace = tmp_path / "owned" / "workspace"
    workspace.mkdir(parents=True)
    receipt_path = tmp_path / "evaluator-private" / "process.json"
    outcome = run_fsq_worker(
        {"workspace": str(workspace), "outputDir": str(tmp_path / "owned" / "worker"),
         "userConfigRoot": str(tmp_path / "native-fsq-user"), "businessDeadlineMonotonic": time.monotonic()},
        python=Path(sys.executable), worker_site=tmp_path / "owned" / "worker-site",
        private_dir=tmp_path / "owned" / "worker", oracle_roots=[tmp_path / "oracle"],
        process_receipt_path=receipt_path, runtime_read_roots=[Path(sys.prefix)],
    )
    assert outcome["process"] == receipt
    assert json.loads(receipt_path.read_text()) == receipt
    assert outcome["result"] is None
    assert outcome["resultError"]["type"] == error_type
    assert outcome["completionEvidence"] == "no_complete_worker_result"
    assert (outcome["resultReference"] is None) is (payload is None)


def test_receipt_must_be_outside_worker_writable_roots(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "is_file", lambda _: True)
    worker = tmp_path / "worker"
    with pytest.raises(ValueError, match="trusted process receipt"):
        run_fsq_worker(
            {"workspace": str(tmp_path / "workspace"), "outputDir": str(worker)},
            python=Path(sys.executable), worker_site=tmp_path / "worker-site", private_dir=worker,
            oracle_roots=[], process_receipt_path=worker / "receipt.json", runtime_read_roots=[],
        )
    assert not worker.exists()


@pytest.mark.skipif(sys.platform != "darwin" or not os.environ.get("FSQ_NATIVE_SANDBOX_SMOKE"),
                    reason="opt-in real macOS sandbox/native FileOps proof; no device/model")
def test_real_sandbox_native_fileops_allowlist(tmp_path, monkeypatch):
    """Set FSQ_NATIVE_PYTHON, FSQ_NATIVE_PACKAGE_ROOT and JSON FSQ_NATIVE_RUNTIME_READ_ROOTS.

    Runtime roots must be the frozen native venv/base Python and required library
    roots, not HOME/project. This only imports native code and reads owned probes;
    it never constructs a provider, Harness, device or model.
    """
    native_python = Path(os.environ["FSQ_NATIVE_PYTHON"]).absolute()
    package = Path(os.environ["FSQ_NATIVE_PACKAGE_ROOT"]).resolve()
    runtime = [Path(path) for path in json.loads(os.environ["FSQ_NATIVE_RUNTIME_READ_ROOTS"])]
    workspace = tmp_path / "owned" / "workspace"
    workspace.mkdir(parents=True)
    stage = tmp_path / "owned" / "worker-site" / "fsq_androidworld_eval"
    stage.mkdir(parents=True)
    for filename in ("__init__.py", "fsq_native.py", "fsq_worker.py"):
        shutil.copyfile(Path(supervisor.__file__).parent / filename, stage / filename)
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _: fake_home))
    targets = {
        "retained": tmp_path / "retained-corrected-source" / "android_world" / "tasks.textproto",
        "external": tmp_path / "external-results" / "raw-private" / "sentinel.txt",
        "omitted_retained": tmp_path / "unlisted-copy" / "tasks.textproto",
        "omitted_external": tmp_path / "unlisted-results" / "raw-private" / "sentinel.txt",
        "host_tmp_oracle": tmp_path / "host-shared-tmp" / "default.textproto",
        "omp": fake_home / ".omp" / "sentinel.txt",
        "copilot": fake_home / ".copilot" / "sentinel.txt",
    }
    for label, target in targets.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("private-test-" + label)
    (workspace / "readable.txt").write_text("owned-readable")
    link = workspace / "oracle-link.txt"
    link.symlink_to(targets["retained"])
    policy = sandbox_policy(
        [tmp_path / "retained-corrected-source", tmp_path / "external-results"],
        worker_root=workspace,
        read_roots=[*runtime, native_python, native_python.resolve(), package, stage.parent],
        native_user_config_root=fake_home / ".fsq",
    )
    policy_path = workspace / "policy.sb"
    policy_path.write_text(policy)
    probe = """
import asyncio, json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
from fsq_agent.tools._file_ops import FileOps
from fsq_agent.config import activate_github_copilot_provider, load_user_provider_config
from fsq_androidworld_eval.fsq_worker import load_native_bindings
load_native_bindings()  # Import-only: proves real worker dependency imports survive.
native_root = Path(os.environ['HOME']) / '.fsq'
load_user_provider_config(native_root)
(native_root / 'auth' / 'openai.json').write_text('{"api_key":"fake-offline-only"}')
for _ in range(2):
    activate_github_copilot_provider(model='gpt-6.1-sol',
        github_token={'access_token': 'fake-offline-only'},
        provider_token={'token': 'fake-offline-only', 'plan': 'individual'}, user_config_root=native_root)
assert not (native_root / 'auth' / 'openai.json').exists()
for denied in (native_root / 'unrelated-secret.txt', native_root / 'auth' / '.unrecognized.abc.tmp'):
    try:
        denied.write_text('must-not-write')
    except PermissionError:
        pass
    else:
        raise AssertionError('native root received broad write permissions')
root = Path.cwd()
ops = FileOps(root=root)
async def probe():
    observed = {}
    owned = await ops.read_text({'path': 'readable.txt'})
    assert owned.status == 'success' and owned.output == 'owned-readable'
    written = await ops.write_text({'path': 'written.txt', 'content': 'owned-written'})
    assert written.status == 'success'
    for label, path in json.loads(sys.argv[3]).items():
        result = await ops.read_text({'path': os.path.relpath(path, root)})
        assert result.status == 'failed', label
        assert not result.output, label
        observed[label] = result.status
    linked = await ops.read_text({'path': 'oracle-link.txt'})
    assert linked.status == 'failed'
    try:
        Path(sys.argv[4]).write_text('must-not-write')
    except PermissionError:
        pass
    else:
        raise AssertionError('outside write unexpectedly allowed')
    print(json.dumps({'nativeImports': True, 'ownedReadWrite': True, 'denied': observed, 'symlinkDenied': True}))
asyncio.run(probe())
"""
    environment = {"HOME": str(fake_home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                   "TMPDIR": str(workspace), "PYTHONDONTWRITEBYTECODE": "1"}
    completed = subprocess.run(
        ["/usr/bin/sandbox-exec", "-f", str(policy_path), str(native_python), "-B", "-c", probe,
         str(package.parent), str(stage.parent), json.dumps({key: str(path.resolve()) for key, path in targets.items()}),
         str(tmp_path / "outside-write.txt")],
        cwd=workspace, env=environment, capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    observed = json.loads(completed.stdout.splitlines()[-1])
    assert observed["nativeImports"] is True
    assert observed["ownedReadWrite"] is True
    assert observed["denied"] == {label: "failed" for label in targets}
    assert (workspace / "written.txt").read_text() == "owned-written"
    assert not (tmp_path / "outside-write.txt").exists()


def _managed_configuration(tmp_path):
    account = (tmp_path / "account").resolve()
    root = account / ".appium-connect-agent"
    return {"root": str(root), "nodePath": str(account / "node with spaces" / "node"),
            "appiumEntry": str(root / "appium" / "node_modules" / "appium" / "index.js")}


def _observed_process(pid, *, ppid=None, pgid=None, argv=None, birth=None, uid=None):
    return {"pid": pid, "ppid": os.getpid() if ppid is None else ppid, "pgid": pid if pgid is None else pgid,
            "uid": os.getuid() if uid is None else uid,
            "birth": birth or f"1000.{pid:06d}", "state": "R", "argv": argv or ["owned-probe"]}


def _transition(first, second):
    return {"state": "transitional", "identity": None, "first": first, "second": second,
            "changedFields": [key for key in ("ppid", "pgid", "argv") if first[key] != second[key]]}


def _managed_world(tmp_path, monkeypatch):
    configuration = _managed_configuration(tmp_path)
    state = {"processes": {}, "unknown": set(), "tableObserved": True,
             "identities": {}, "births": {}, "rows": {}}

    def table():
        if not state["tableObserved"]:
            return {"observed": False, "members": None, "error": "ControlledUnavailable"}
        return {"observed": True, "members": [
            state["rows"].get(identity["pid"], {**identity, "command": " ".join(identity["argv"])})
            for identity in state["processes"].values()
        ]}

    def identity(pid):
        if pid in state["identities"]:
            return state["identities"][pid]
        if pid in state["unknown"]:
            return {"state": "unknown", "identity": None, "error": "ControlledUnavailable"}
        current = state["processes"].get(pid)
        return {"state": "stable" if current is not None else "absent", "identity": current}

    def birth(pid):
        if pid in state["births"]:
            return state["births"][pid]
        observation = identity(pid)
        current = observation["identity"]
        return {**observation, "identity": None if current is None else {
            key: current[key] for key in ("pid", "ppid", "pgid", "uid", "birth", "state")
        }}

    def group(pgid, uid):
        snapshot = table()
        if not snapshot["observed"]:
            return {"observed": False, "sameOwner": None, "members": None, "runningPids": None}
        members = [row for row in snapshot["members"] if row["pgid"] == pgid]
        return {"observed": True, "sameOwner": all(row["uid"] == uid for row in members),
                "members": members,
                "runningPids": [row["pid"] for row in members if not row["state"].startswith("Z")]}

    monkeypatch.setattr(supervisor, "_process_table", table)
    monkeypatch.setattr(supervisor, "_process_identity", identity)
    monkeypatch.setattr(supervisor, "_process_birth", birth)
    monkeypatch.setattr(supervisor, "_group_snapshot", group)
    monkeypatch.setattr(supervisor, "_service_endpoint", lambda _, **_kwargs: {
        "observed": True, "host": "127.0.0.1", "port": 4723, "basePath": "",
        "listeners": ["127.0.0.1:4723"],
    })
    receipt = {"schemaVersion": 1, "service": configuration, "status": "not_started",
               "baselineClear": False, "observedServices": [], "terminalServices": [], "forced": False}
    resources = supervisor._ManagedResources(configuration, receipt)
    return state, resources, configuration


def _managed_process(configuration, *, ppid=1000001, **overrides):
    return _observed_process(1000002, ppid=ppid, argv=[
        configuration["nodePath"], configuration["appiumEntry"],
        "--address", "127.0.0.1", "--port", "4723", "--log-level", "info",
    ], **overrides)


def test_managed_independent_group_has_parent_owned_birth_and_terminal_proof(tmp_path, monkeypatch):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline() is True
    worker = _observed_process(1000001)
    state["processes"] = {worker["pid"]: worker}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    service = _managed_process(configuration)
    state["processes"][service["pid"]] = service
    resources.observe()
    assert resources.receipt["observedServices"] == [
        {**{key: service[key] for key in ("pid", "ppid", "pgid", "uid", "birth", "state")},
         "ownership": "owned_descendant", "endpoint": {
            "observed": True, "host": "127.0.0.1", "port": 4723, "basePath": "",
            "listeners": ["127.0.0.1:4723"],
        }}
    ]
    assert service["pgid"] != worker["pgid"]
    state["processes"] = {}
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "settled"
    assert resources.receipt["terminalServices"] == []
    assert resources.receipt["forced"] is False


def test_reparented_service_is_not_settled_with_its_worker_group(tmp_path, monkeypatch):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration)
    state["processes"] = {worker["pid"]: worker, service["pid"]: service}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    state["processes"] = {service["pid"]: {**service, "ppid": 1}}
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    assert resources.receipt["terminalServices"][0]["pid"] == service["pid"]
    signals = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))
    assert resources.signal_groups(signal.SIGKILL)[0]["resource"] == "managed_service"
    assert signals == [(service["pgid"], signal.SIGKILL)]
    state["processes"] = {}
    resources.observe()
    resources.finish()
    assert resources.receipt["forced"] is True
    assert resources.receipt["status"] == "unknown"


def test_final_global_scan_catches_service_missed_before_reparenting(tmp_path, monkeypatch):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    state["processes"] = {worker["pid"]: worker}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    service = _managed_process(configuration, ppid=1)
    state["processes"] = {service["pid"]: service}
    resources.observe()
    resources.finish()
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("unproved service must not be killed"))
    assert resources.signal_groups(signal.SIGKILL) == []
    assert resources.receipt["baselineClear"] is True
    assert resources.receipt["status"] == "unknown"
    assert resources.receipt["terminalServices"][0]["ownership"] == "unproved"
    state["processes"] = {}
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "unknown"


@pytest.mark.parametrize("baseline_state", ["shared", "table_unknown", "identity_unknown", "identity_transitional"])
def test_shared_managed_service_or_unknown_baseline_refuses_worker_spawn(tmp_path, monkeypatch, baseline_state):
    state, _, configuration = _managed_world(tmp_path, monkeypatch)
    service = _managed_process(configuration, ppid=1)
    state["processes"] = {service["pid"]: service}
    state["tableObserved"] = baseline_state != "table_unknown"
    if baseline_state == "identity_unknown":
        state["unknown"].add(service["pid"])
    elif baseline_state == "identity_transitional":
        state["identities"][service["pid"]] = _transition(service, {**service, "ppid": 2})
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("baseline must refuse spawn"))
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("preexisting services must not be killed"))
    receipt = _supervise(
        ["unused"], cwd=tmp_path, environment={}, log_path=tmp_path / "not-created.log",
        business_deadline=1, cleanup_seconds=0, grace_seconds=0,
        receipt_path=tmp_path / "trusted.json", managed_service=configuration,
    )
    managed = receipt["managedResources"]
    assert receipt["spawnCount"] == 0
    assert receipt["supervisionError"]["type"] == "ManagedServiceBaselineNotClear"
    assert managed["baselineClear"] is False
    assert managed["status"] == "unknown"
    assert managed["service"] == configuration
    if baseline_state == "shared":
        assert managed["terminalServices"][0]["ownership"] == "preexisting"
    elif baseline_state == "identity_unknown":
        assert managed["identityFailure"]["branch"] == "native_identity_unobserved"
        assert managed["identityFailure"]["pid"] == service["pid"]
        assert managed["identityFailure"]["baseline"] is True
    assert not (tmp_path / "not-created.log").exists()
    assert json.loads((tmp_path / "trusted.json").read_text()) == receipt


@pytest.mark.parametrize("changed", ["birth", "uid", "pgid", "unknown"])
def test_owned_service_identity_changes_never_authorize_group_kill(tmp_path, monkeypatch, changed):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration)
    state["processes"] = {worker["pid"]: worker, service["pid"]: service}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    if changed == "unknown":
        state["unknown"].add(service["pid"])
    else:
        value = {"birth": "2000.000001", "uid": os.getuid() + 1, "pgid": 1000003}[changed]
        state["processes"][service["pid"]] = {**service, changed: value}
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("changed identity must not be killed"))
    assert resources.signal_groups(signal.SIGKILL) == []
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    assert resources.receipt["forced"] is False


def test_managed_group_child_remains_registered_after_service_leader_exit(tmp_path, monkeypatch):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration)
    child = _observed_process(1000003, ppid=service["pid"], pgid=service["pgid"])
    state["processes"] = {identity["pid"]: identity for identity in (worker, service, child)}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    state["processes"] = {child["pid"]: {**child, "ppid": 1}}
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    assert resources.receipt["terminalServices"][0]["runningPids"] == [child["pid"]]
    signals = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))
    resources.signal_groups(signal.SIGTERM)
    assert signals == [(service["pgid"], signal.SIGTERM)]


@pytest.mark.parametrize("cleanup_signal", [False, True])
def test_new_owned_member_outlives_zombie_leader_without_permanent_unknown(tmp_path, monkeypatch, cleanup_signal):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration)
    state["processes"] = {identity["pid"]: identity for identity in (worker, service)}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    child = _observed_process(1000003, ppid=service["pid"], pgid=service["pgid"])
    state["processes"][service["pid"]] = {**service, "state": "Z"}
    state["processes"][child["pid"]] = child
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    assert resources.uncertain is False
    assert resources.groups[service["pgid"]]["safe"] is False
    assert any(item["pid"] == child["pid"] and item["reason"] == "pending_group_anchor"
               for item in resources.receipt["pendingProcesses"])
    signals = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))
    if cleanup_signal:
        resources.signal_groups(signal.SIGTERM)
        assert signals == [(service["pgid"], signal.SIGTERM)]
    state["processes"] = {}
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == ("unknown" if cleanup_signal else "settled")
    assert resources.receipt["forced"] is cleanup_signal
    assert resources.uncertain is False


@pytest.mark.parametrize("foreign_uid", [False, True])
def test_unowned_zombie_blocks_new_group_member_registration(tmp_path, monkeypatch, foreign_uid):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration)
    state["processes"] = {identity["pid"]: identity for identity in (worker, service)}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    child = _observed_process(1000003, ppid=service["pid"], pgid=service["pgid"])
    foreign = {**_observed_process(1000004, ppid=1, pgid=service["pgid"]), "state": "Z"}
    if foreign_uid:
        foreign["uid"] += 1
    state["processes"].update({service["pid"]: {**service, "state": "Z"},
                               child["pid"]: child, foreign["pid"]: foreign})
    resources.observe()
    assert resources.uncertain is True
    assert child["pid"] not in resources.groups[service["pgid"]]["members"]
    signals = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))
    resources.signal_groups(signal.SIGTERM)
    assert signals == []
    state["processes"] = {}
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "unknown"


def test_unknown_service_observation_is_not_erased_by_later_empty_table(tmp_path, monkeypatch):
    state, resources, _ = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    state["tableObserved"] = False
    resources.observe()
    state["tableObserved"] = True
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    assert "process_table_unknown" in resources.receipt["errors"]


def test_command_substrings_do_not_claim_an_unrelated_process(tmp_path, monkeypatch):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    decoy = _observed_process(1000002, argv=[
        "python", "-c", "print(" + repr(configuration["nodePath"] + " " + configuration["appiumEntry"]) + ")",
    ])
    state["processes"] = {decoy["pid"]: decoy}
    assert resources.baseline() is True
    assert resources.receipt["observedServices"] == []


@pytest.mark.parametrize("changed", ["pid", "birth", "uid", "appearance"])
def test_native_identity_anchor_changes_remain_unknown(monkeypatch, changed):
    first = _observed_process(1000002)
    second = {**first, **{"pid": 1000003, "birth": "2000.000001", "uid": os.getuid() + 1}}
    if changed != "appearance":
        second = {**first, changed: second[changed]}
    samples = iter((None if changed == "appearance" else first, second))
    reader = "_darwin_process" if sys.platform == "darwin" else "_linux_process"
    monkeypatch.setattr(supervisor, reader, lambda _: next(samples))
    assert supervisor._process_identity(1000002)["state"] == "unknown"


@pytest.mark.parametrize("mode", ["normal", "owned_residual", "missed_residual"])
def test_supervisor_samples_independent_service_and_checks_after_worker_exit(tmp_path, monkeypatch, mode):
    state, _, configuration = _managed_world(tmp_path, monkeypatch)
    clock = [0.0]
    launched = [False]
    service_dead = [False]
    signals = []
    worker = _observed_process(1000001)

    def update():
        processes = {}
        if launched[0] and clock[0] < 0.2:
            processes[worker["pid"]] = worker
        service_start = 0.2 if mode == "missed_residual" else 0.05
        service_end = 0.15 if mode == "normal" else 10
        if launched[0] and not service_dead[0] and service_start <= clock[0] < service_end:
            service = _managed_process(configuration, ppid=worker["pid"] if clock[0] < 0.2 else 1)
            processes[service["pid"]] = service
        state["processes"] = processes

    class Process:
        pid = worker["pid"]
        returncode = None

        def __init__(self, *args, **kwargs):
            assert kwargs["start_new_session"] is True
            launched[0] = True
            update()

        def poll(self):
            if clock[0] >= 0.2:
                self.returncode = 0
            return self.returncode

    def sleep(seconds):
        clock[0] += seconds
        update()

    def group(pgid, uid):
        members = [identity for identity in state["processes"].values() if identity["pgid"] == pgid]
        return {"observed": True, "sameOwner": True, "members": members,
                "runningPids": [identity["pid"] for identity in members]}

    def kill(pgid, sig):
        assert pgid == 1000002
        signals.append((pgid, sig))
        service_dead[0] = True
        update()

    monkeypatch.setattr(subprocess, "Popen", Process)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(supervisor, "_group_snapshot", group)
    monkeypatch.setattr(os, "killpg", kill)
    receipt = _supervise(
        ["offline-controlled-worker"], cwd=tmp_path, environment={}, log_path=tmp_path / "worker.log",
        business_deadline=1, cleanup_seconds=0.02, grace_seconds=0.1,
        receipt_path=tmp_path / "trusted.json", managed_service=configuration,
    )
    managed = receipt["managedResources"]
    assert receipt["exitCode"] == 0
    assert receipt["workerExitObserved"] is True
    assert receipt["groupCleanup"] == "settled"
    assert managed["baselineClear"] is True
    assert managed["observedServices"][0]["pgid"] == 1000002
    assert managed["service"] == configuration
    assert managed["status"] == ("settled" if mode == "normal" else "unknown")
    assert bool(managed["terminalServices"]) is (mode == "missed_residual")
    assert managed["forced"] is (mode == "owned_residual")
    assert signals == ([(1000002, signal.SIGTERM)] if mode == "owned_residual" else [])
    assert json.loads((tmp_path / "trusted.json").read_text()) == receipt


@pytest.mark.parametrize("returncode,stdout,valid", [
    (0, "p1000002\nf12\nn127.0.0.1:4723\nTST=LISTEN\n", True),
    (1, "", True),
    (0, "p1000003\nf12\nn127.0.0.1:4723\nTST=LISTEN\n", False),
    (0, "p1000002\nf12\nn0.0.0.0:4723\nTST=LISTEN\n", False),
    (0, "p1000002\nf12\nn127.0.0.1:4723\n", False),
    (0, "", False),
    (2, "", False),
])
def test_parent_listener_observation_requires_owned_pid_and_exact_loopback_endpoint(
    tmp_path, monkeypatch, returncode, stdout, valid,
):
    service = _managed_process(_managed_configuration(tmp_path))
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: subprocess.CompletedProcess(
        ["/usr/sbin/lsof"], returncode, stdout, ""))
    monkeypatch.setattr(supervisor, "_process_identity", lambda _: {"state": "stable", "identity": service})
    assert supervisor._service_endpoint(service)["observed"] is valid


def test_parent_listener_probe_rechecks_process_birth(tmp_path, monkeypatch):
    service = _managed_process(_managed_configuration(tmp_path))
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: subprocess.CompletedProcess(
        ["/usr/sbin/lsof"], 0, "p1000002\nf12\nn127.0.0.1:4723\nTST=LISTEN\n", ""))
    monkeypatch.setattr(supervisor, "_process_identity", lambda _: {
        "state": "stable", "identity": {**service, "birth": "2000.000001"}})
    assert supervisor._service_endpoint(service)["observed"] is False


def test_runtime_roots_and_environment_keep_auth_oracle_and_install_writes_narrow(tmp_path, monkeypatch):
    real_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda path: path == Path("/usr/bin/sandbox-exec") or real_is_file(path))
    configuration = _managed_configuration(tmp_path)
    managed_root = Path(configuration["root"])
    account = managed_root.parent
    lock_parent = account / "Library" / "Application Support" / "appium-connect-agent"
    lock_parent.mkdir(parents=True)
    lock = lock_parent / "runtime.lock"
    lock.write_text("")
    writes = [managed_root / name for name in ("records", "tmp", "cache")] + [lock]
    for path in writes[:-1]:
        path.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    worker = tmp_path / "private-worker"
    stage = tmp_path / "worker-site"
    native_root = account / ".fsq"
    oracle = tmp_path / "oracle"
    additions = {"JAVA_HOME": str(tmp_path / "java"), "ANDROID_HOME": str(tmp_path / "sdk"),
                 "ANDROID_SDK_ROOT": str(tmp_path / "sdk"), "PATH": "/frozen/node:/usr/bin:/bin",
                 "TMPDIR": str(managed_root / "tmp"),
                 "NODE_COMPILE_CACHE": str(managed_root / "tmp" / "node-compile-cache")}
    monkeypatch.setenv("JAVA_HOME", "/unfrozen-java")
    monkeypatch.setenv("PYTHONPATH", "/untrusted-python")
    monkeypatch.setenv("TMPDIR", "/untrusted-temp")
    captured = {}

    def controlled(*args, **kwargs):
        captured.update(kwargs)
        kwargs["log_path"].write_text("offline-controlled-worker")
        (worker / "worker-result.json").write_text('{"status":"complete"}')
        return {"exitCode": 0, "workerExitObserved": True, "groupCleanup": "settled",
                "terminated": False, "killed": False, "businessDeadlineReached": False,
                "managedResources": {"schemaVersion": 1, "service": configuration, "status": "settled",
                                     "baselineClear": True, "observedServices": [], "terminalServices": [], "forced": False}}

    monkeypatch.setattr(supervisor, "_supervise", controlled)
    outcome = run_fsq_worker(
        {"workspace": str(workspace), "outputDir": str(worker), "userConfigRoot": str(native_root),
         "businessDeadlineMonotonic": 1}, python=Path(sys.executable), worker_site=stage,
        private_dir=worker, oracle_roots=[oracle], process_receipt_path=tmp_path / "trusted" / "process.json",
        runtime_read_roots=[managed_root, lock_parent], runtime_write_roots=writes,
        runtime_environment=additions, managed_service=configuration,
    )
    assert captured["managed_service"] == configuration
    assert all(captured["environment"][key] == value for key, value in additions.items())
    assert captured["environment"]["PYTHONPATH"] == str(stage.resolve())
    assert captured["environment"]["TMPDIR"] == str(managed_root / "tmp")
    policy = (worker / "oracle-isolation.sb").read_text()
    write_rule = next(line for line in policy.splitlines() if line.startswith("(deny file-write-acl"))
    create_rule = next(line for line in policy.splitlines() if line.startswith("(deny file-write-create"))
    mode_rule = next(line for line in policy.splitlines() if line.startswith("(deny file-write-mode"))
    read_rule = next(line for line in policy.splitlines() if line.startswith("(deny file-read-data"))
    for path in writes[:-1]:
        assert f"(subpath {json.dumps(str(path))})" in write_rule
    assert f"(literal {json.dumps(str(lock))})" in write_rule
    assert f"(subpath {json.dumps(str(managed_root))})" not in write_rule
    assert f"(literal {json.dumps(str(lock_parent))})" not in write_rule
    assert f"(literal {json.dumps(str(lock_parent))})" in mode_rule
    for path in (account / "Library", account / "Library" / "Application Support", lock_parent):
        assert f"(literal {json.dumps(str(path))})" in create_rule
        assert f"(literal {json.dumps(str(path))})" in read_rule
        assert f"(subpath {json.dumps(str(path))})" not in write_rule
    for path in (account, *account.parents):
        assert f"(literal {json.dumps(str(path))})" in read_rule
        assert f"(subpath {json.dumps(str(path))})" not in read_rule
    assert str(oracle.resolve()) in policy.splitlines()[-1]
    assert str(native_root / "auth" / "github-copilot-token.json") in policy
    assert f"(subpath {json.dumps(str(native_root))})" not in policy
    assert outcome["completionEvidence"] == "worker_result_and_observed_exit"


@pytest.mark.parametrize("key", ["HOME", "PYTHONPATH", "TMPDIR", "DYLD_INSERT_LIBRARIES"])
def test_runtime_environment_cannot_redirect_auth_python_or_owned_temp(tmp_path, monkeypatch, key):
    monkeypatch.setattr(Path, "is_file", lambda _: True)
    with pytest.raises(ValueError, match="runtime environment"):
        run_fsq_worker(
            {"workspace": str(tmp_path / "workspace"), "outputDir": str(tmp_path / "worker"),
             "userConfigRoot": str(tmp_path / "native")}, python=Path(sys.executable),
            worker_site=tmp_path / "site", private_dir=tmp_path / "worker", oracle_roots=[],
            process_receipt_path=tmp_path / "trusted.json", runtime_read_roots=[],
            runtime_environment={key: "/redirect"},
        )
    assert not (tmp_path / "worker").exists()


def test_runtime_write_roots_cannot_include_trusted_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "is_file", lambda _: True)
    records = tmp_path / "managed" / "records"
    with pytest.raises(ValueError, match="trusted process receipt"):
        run_fsq_worker(
            {"workspace": str(tmp_path / "workspace"), "outputDir": str(tmp_path / "worker")},
            python=Path(sys.executable), worker_site=tmp_path / "site", private_dir=tmp_path / "worker",
            oracle_roots=[], process_receipt_path=records / "receipt.json", runtime_read_roots=[],
            runtime_write_roots=[records],
        )


@pytest.mark.parametrize("protected", ["oracle", "auth", "worker-site"])
def test_managed_runtime_writes_preserve_existing_denials(tmp_path, monkeypatch, protected):
    monkeypatch.setattr(Path, "is_file", lambda _: True)
    roots = {"oracle": tmp_path / "oracle", "auth": tmp_path / "native",
             "worker-site": tmp_path / "site"}
    with pytest.raises(ValueError):
        run_fsq_worker(
            {"workspace": str(tmp_path / "workspace"), "outputDir": str(tmp_path / "worker"),
             "userConfigRoot": str(roots["auth"])}, python=Path(sys.executable), worker_site=roots["worker-site"],
            private_dir=tmp_path / "worker", oracle_roots=[roots["oracle"]],
            process_receipt_path=tmp_path / "trusted.json", runtime_read_roots=[],
            runtime_write_roots=[roots[protected]],
        )
    assert not (tmp_path / "worker").exists()


@pytest.mark.parametrize("forced", [False, True])
def test_managed_worker_result_cannot_override_unknown_or_forced_settlement(tmp_path, monkeypatch, forced):
    real_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda path: path == Path("/usr/bin/sandbox-exec") or real_is_file(path))
    configuration = _managed_configuration(tmp_path)
    worker = tmp_path / "worker"

    def controlled(*args, **kwargs):
        kwargs["log_path"].write_text("offline-controlled-worker")
        (worker / "worker-result.json").write_text('{"status":"complete"}')
        return {"exitCode": 0, "workerExitObserved": True, "groupCleanup": "settled",
                "terminated": forced, "killed": forced,
                "managedResources": {"schemaVersion": 1, "service": configuration,
                                     "status": "settled" if forced else "unknown", "baselineClear": True,
                                     "observedServices": [], "terminalServices": [], "forced": forced}}

    monkeypatch.setattr(supervisor, "_supervise", controlled)
    outcome = run_fsq_worker(
        {"workspace": str(tmp_path / "workspace"), "outputDir": str(worker),
         "userConfigRoot": str(tmp_path / "native"), "businessDeadlineMonotonic": 1},
        python=Path(sys.executable), worker_site=tmp_path / "site", private_dir=worker,
        oracle_roots=[], process_receipt_path=tmp_path / "trusted.json", runtime_read_roots=[],
        managed_service=configuration,
    )
    assert outcome["result"] == {"status": "complete"}
    assert outcome["completionEvidence"] == "no_complete_worker_result"


def test_unknown_native_argv_at_baseline_cannot_be_treated_as_no_service(tmp_path, monkeypatch):
    process_identity = supervisor._process_identity
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    service = _managed_process(configuration, ppid=1)
    state["processes"] = {service["pid"]: service}
    def unavailable(_):
        raise PermissionError(13, "private argv/environment must not enter diagnostics")

    reader = "_darwin_process" if sys.platform == "darwin" else "_linux_process"
    monkeypatch.setattr(supervisor, reader, unavailable)
    monkeypatch.setattr(supervisor, "_process_identity", process_identity)
    monkeypatch.setattr(supervisor.time, "monotonic", lambda: 42.5)
    assert resources.baseline() is False
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    assert "process_identity_unknown" in resources.receipt["errors"]
    detail = resources.receipt["identityFailure"]
    assert detail == {
        "pid": service["pid"], "baseline": True, "branch": "native_identity_unobserved",
        "phase": "first_read",
        "errorCode": "native_read_failed",
        "errorType": "PermissionError",
        "changedFields": [],
        "tableIdentity": {key: service[key] for key in ("pid", "ppid", "pgid", "uid", "birth", "state")},
        "nativeIdentity": None, "firstIdentity": None, "secondIdentity": None,
        "observedAtMonotonic": 42.5,
        "errno": 13,
    }
    assert "private argv/environment" not in json.dumps(detail)
    state["processes"] = {}
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    assert resources.receipt["identityFailure"] is detail


@pytest.mark.parametrize("field,value", [("ppid", 1), ("pgid", 1000003), ("argv", ["after-exec"])])
def test_stale_ps_mutable_metadata_does_not_revoke_owned_native_anchor(tmp_path, monkeypatch, field, value):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration)
    state["processes"] = {worker["pid"]: worker, service["pid"]: service}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    state["rows"][service["pid"]] = {**service, "command": " ".join(service["argv"])}
    state["processes"][service["pid"]] = {**service, field: value}
    resources.observe()
    assert resources.lineage[service["pid"]]["birth"] == service["birth"]
    assert resources.uncertain is False
    assert "identityFailure" not in resources.receipt
    assert resources.quiet is False
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    state["processes"] = {}
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "settled"


def test_multiple_identity_failures_store_only_first_bounded_redacted_detail(tmp_path, monkeypatch):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    service = _managed_process(configuration, ppid=1)
    secret = "private-argv-and-environment-token"
    first = {**service, "argv": [*service["argv"], secret],
             "command": secret, "env": {"TOKEN": secret}}
    second = {**first, "ppid": 2, "birth": "2000.000002", "argv": [secret]}
    other = {**first, "pid": service["pid"] + 1, "pgid": service["pgid"] + 1}
    state["processes"] = {first["pid"]: first, other["pid"]: other}

    def unobserved(_):
        return {"state": "unknown", "identity": None, "error": "ValueError", "errorType": "ValueError",
                "phase": "compare", "errorCode": "identity_changed", "changedFields": ["birth", "argv"],
                "firstIdentity": first, "secondIdentity": second}

    monkeypatch.setattr(supervisor, "_process_identity", unobserved)
    resources.observe(baseline=True)
    detail = resources.receipt["identityFailure"]
    assert detail["pid"] == first["pid"]
    assert detail["changedFields"] == ["birth", "argv"]
    assert detail["firstIdentity"]["ppid"] == 1
    assert detail["secondIdentity"]["ppid"] == 2
    serialized = json.dumps(detail, sort_keys=True)
    assert secret not in serialized
    assert "command" not in serialized
    assert "env" not in serialized
    for key in ("tableIdentity", "firstIdentity", "secondIdentity"):
        assert set(detail[key]) == {"pid", "ppid", "pgid", "uid", "birth", "state"}
    first["ppid"] = 999
    state["processes"] = {other["pid"]: other}
    resources.observe(baseline=True)
    assert json.dumps(resources.receipt["identityFailure"], sort_keys=True) == serialized
    assert detail["firstIdentity"]["ppid"] == 1
    state["processes"] = {}
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    assert json.dumps(resources.receipt["identityFailure"], sort_keys=True) == serialized


def test_unknown_global_observation_invalidates_previously_owned_group_signal(tmp_path, monkeypatch):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration)
    state["processes"] = {worker["pid"]: worker, service["pid"]: service}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    assert resources.groups[service["pgid"]]["safe"] is True
    state["tableObserved"] = False
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("stale group observation cannot authorize a kill"))
    assert resources.signal_groups(signal.SIGKILL) == []
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    assert resources.receipt["ownedGroups"][0]["observed"] is False


def test_normal_group_disappearance_is_recorded_separately_from_leader_exit(tmp_path, monkeypatch):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration)
    state["processes"] = {worker["pid"]: worker, service["pid"]: service}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    state["processes"] = {}
    resources.observe()
    resources.finish()
    group = resources.receipt["ownedGroups"][0]
    assert group == {"pgid": service["pgid"], "observed": True, "ownershipObserved": True,
                     "runningPids": [], "runningIdentities": [], "disappearanceObserved": True}
    assert resources.receipt["status"] == "settled"


@pytest.mark.parametrize("initially_present", [False, True])
def test_native_last_observed_absence_is_not_an_unknown_live_identity(monkeypatch, initially_present):
    samples = iter((_observed_process(1000002) if initially_present else None, None))
    reader = "_darwin_process" if sys.platform == "darwin" else "_linux_process"
    monkeypatch.setattr(supervisor, reader, lambda _: next(samples))
    assert supervisor._process_identity(1000002) == {"state": "absent", "identity": None}


@pytest.mark.parametrize("field,value", [("ppid", 1000001), ("pgid", 1000003), ("argv", ["after-exec"])])
def test_native_mutable_transition_preserves_both_actual_samples(monkeypatch, field, value):
    first = _observed_process(1000002, argv=["private-native-argv-token"])
    second = {**first, field: value}
    samples = iter((first, second))
    reader = "_darwin_process" if sys.platform == "darwin" else "_linux_process"
    monkeypatch.setattr(supervisor, reader, lambda _: next(samples))
    observation = supervisor._process_identity(first["pid"])
    assert observation == {"state": "transitional", "identity": None,
                           "first": first, "second": second, "changedFields": [field]}
    assert observation["first"] is first
    assert observation["second"] is second


@pytest.mark.parametrize("phase", ["first_read", "second_read"])
@pytest.mark.parametrize("error_number", [13, None, True])
def test_native_read_failure_preserves_phase_safe_error_type_and_only_integer_errno(monkeypatch, phase, error_number):
    identity = _observed_process(1000002)
    secret = "private-native-error-body"
    error = ValueError(secret) if error_number is None else OSError(error_number, secret)
    calls = []

    def reader(pid):
        calls.append(pid)
        if phase == "first_read" or len(calls) == 2:
            raise error
        return identity

    native_reader = "_darwin_process" if sys.platform == "darwin" else "_linux_process"
    monkeypatch.setattr(supervisor, native_reader, reader)
    failure = supervisor._process_identity(identity["pid"])
    assert failure == {
        "state": "unknown", "identity": None, "error": type(error).__name__, "errorType": type(error).__name__,
        "phase": phase, "errorCode": "native_read_failed", "changedFields": [],
        "firstIdentity": ({key: identity[key] for key in ("pid", "ppid", "pgid", "uid", "birth", "state")}
                          if phase == "second_read" else None),
        "secondIdentity": None,
        **({"errno": error_number} if type(error_number) is int else {}),
    }
    assert secret not in json.dumps(failure)


@pytest.fixture
def darwin_native_failure(monkeypatch):
    state = SimpleNamespace(stage=None, error_number=None)

    def proc_pidinfo(pid, flavor, argument, pointer, size):
        if state.stage == "proc_pidinfo":
            return 0
        info = supervisor.ctypes.cast(pointer, supervisor.ctypes.POINTER(supervisor._BSDProcessInfo)).contents
        info.pid = pid
        info.ppid = 1
        info.pgid = pid
        info.uid = os.getuid()
        info.start_seconds = 1000
        info.status = 2
        return size

    def sysctl(mib, count, buffer, length, replacement, replacement_size):
        stage = "sysctl_size" if buffer is None else "sysctl_argv"
        if state.stage == stage:
            return -1
        supervisor.ctypes.cast(length, supervisor.ctypes.POINTER(supervisor.ctypes.c_size_t)).contents.value = 256
        return 0

    def library(path, *, use_errno):
        assert use_errno is True
        assert path in ("/usr/lib/libproc.dylib", None)
        return SimpleNamespace(proc_pidinfo=proc_pidinfo, sysctl=sysctl)

    def get_errno():
        return state.error_number

    monkeypatch.setattr(supervisor.ctypes, "CDLL", library)
    monkeypatch.setattr(supervisor.ctypes, "get_errno", get_errno)
    reader = "_darwin_process" if sys.platform == "darwin" else "_linux_process"
    monkeypatch.setattr(supervisor, reader, supervisor._darwin_process)
    return state


@pytest.mark.parametrize("stage", ["proc_pidinfo", "sysctl_size", "sysctl_argv"])
@pytest.mark.parametrize("error_number", [3, 13])
def test_darwin_native_syscall_failure_preserves_errno_without_changing_absence(darwin_native_failure, stage, error_number):
    state = darwin_native_failure
    state.stage = stage
    state.error_number = error_number
    observation = supervisor._process_identity(1000002)
    if error_number == 3:
        assert observation == {"state": "absent", "identity": None}
    else:
        assert observation == {
            "state": "unknown", "identity": None, "error": "PermissionError", "errorType": "PermissionError",
            "phase": "first_read", "errorCode": "native_read_failed", "changedFields": [],
            "firstIdentity": None, "secondIdentity": None, "errno": 13,
        }
        assert "unavailable" not in json.dumps(observation)


def test_native_identity_appearing_between_reads_remains_unknown_with_comparison_cause(monkeypatch):
    identity = _observed_process(1000002)
    samples = iter((None, identity))
    reader = "_darwin_process" if sys.platform == "darwin" else "_linux_process"
    monkeypatch.setattr(supervisor, reader, lambda _: next(samples))
    assert supervisor._process_identity(identity["pid"]) == {
        "state": "unknown", "identity": None, "error": "ValueError", "errorType": "ValueError",
        "phase": "compare", "errorCode": "appeared_between_reads", "changedFields": [],
        "firstIdentity": None,
        "secondIdentity": {key: identity[key] for key in ("pid", "ppid", "pgid", "uid", "birth", "state")},
    }


def test_stable_native_identity_returns_second_complete_sample(monkeypatch):
    first = _observed_process(1000002)
    second = {**first, "argv": list(first["argv"])}
    samples = iter((first, second))
    reader = "_darwin_process" if sys.platform == "darwin" else "_linux_process"
    monkeypatch.setattr(supervisor, reader, lambda _: next(samples))
    observation = supervisor._process_identity(first["pid"])
    assert observation == {"state": "stable", "identity": second}
    assert observation["identity"] is second


@pytest.mark.parametrize("key,value", [
    ("TMPDIR", "/unowned-temp"), ("NODE_COMPILE_CACHE", "/unowned-cache"),
])
def test_managed_temp_environment_cannot_leave_its_writable_frozen_root(tmp_path, monkeypatch, key, value):
    monkeypatch.setattr(Path, "is_file", lambda _: True)
    configuration = _managed_configuration(tmp_path)
    with pytest.raises(ValueError, match="runtime environment"):
        run_fsq_worker(
            {"workspace": str(tmp_path / "workspace"), "outputDir": str(tmp_path / "worker"),
             "userConfigRoot": str(tmp_path / "native")}, python=Path(sys.executable),
            worker_site=tmp_path / "site", private_dir=tmp_path / "worker", oracle_roots=[],
            process_receipt_path=tmp_path / "trusted.json", runtime_read_roots=[],
            runtime_write_roots=[Path(configuration["root"]) / "tmp"],
            runtime_environment={key: value}, managed_service=configuration,
        )
    assert not (tmp_path / "worker").exists()


def test_arbitrary_preparation_command_can_reuse_production_sandbox_access_without_writes(tmp_path):
    configuration = _managed_configuration(tmp_path)
    managed_root = Path(configuration["root"])
    private = tmp_path / "private"
    stage = tmp_path / "staged-smoke"
    policy, environment = supervisor._worker_sandbox_access(
        python=Path(sys.executable), worker_site=stage, private_dir=private,
        workspace=tmp_path / "workspace", output_dir=tmp_path / "output",
        oracle_roots=[tmp_path / "oracle"], process_receipt_path=tmp_path / "trusted" / "process.json",
        native_user_config_root=managed_root.parent / ".fsq", runtime_read_roots=[managed_root],
        runtime_write_roots=[managed_root / name for name in ("records", "tmp", "cache")],
        runtime_environment={"TMPDIR": str(managed_root / "tmp")}, managed_service=configuration,
    )
    assert environment["PYTHONPATH"] == str(stage.resolve())
    assert environment["TMPDIR"] == str(managed_root / "tmp")
    assert '"/usr/sbin/lsof"' in policy
    assert str((tmp_path / "oracle").resolve()) in policy.splitlines()[-1]
    assert list(tmp_path.iterdir()) == []


def test_frozen_executable_library_aliases_and_parents_are_literal_not_recursive(tmp_path):
    root = tmp_path.resolve()
    homebrew = root / "homebrew"
    prefix = homebrew / "Cellar" / "llhttp" / "9.4.3"
    library = prefix / "lib" / "libllhttp.9.4.3.dylib"
    library.parent.mkdir(parents=True)
    library.write_bytes(b"frozen-library")
    intermediate = library.with_name("libllhttp.9.4.dylib")
    intermediate.symlink_to(library.name)
    opt = homebrew / "opt" / "llhttp"
    opt.parent.mkdir(parents=True)
    opt.symlink_to(prefix, target_is_directory=True)
    loader_alias = opt / "lib" / intermediate.name
    node = homebrew / "Cellar" / "node" / "25" / "bin" / "node"
    node.parent.mkdir(parents=True)
    node.write_bytes(b"frozen-executable")
    roots = [node, loader_alias, intermediate, library]
    oracle = root / "oracle"
    native = root / "native"
    policy = sandbox_policy([oracle], worker_root=root / "worker", read_roots=roots,
                            native_user_config_root=native)
    data = next(line for line in policy.splitlines() if line.startswith("(deny file-read-data"))
    metadata = next(line for line in policy.splitlines() if line.startswith("(deny file-read-metadata"))
    writes = next(line for line in policy.splitlines() if line.startswith("(deny file-write*"))
    directory_reads = data.split("(require-all (vnode-type DIRECTORY) ", 1)[1]
    for path in roots:
        assert f"(literal {json.dumps(str(path))})" in data
        assert f"(literal {json.dumps(str(path))})" in metadata
    for parent in {path.parent for path in roots} | {path.resolve().parent for path in roots}:
        assert f"(literal {json.dumps(str(parent))})" in directory_reads
        assert f"(subpath {json.dumps(str(parent))})" not in data
        assert f"(subpath {json.dumps(str(parent))})" not in writes
    assert f"(literal {json.dumps(str(homebrew))})" not in data
    assert f"(subpath {json.dumps(str(homebrew))})" not in data
    assert f"(subpath {json.dumps(str(native))})" not in data
    assert str(oracle) in policy.splitlines()[-1]


def test_os_descriptor_and_loader_probes_do_not_broaden_directory_access(tmp_path):
    policy = sandbox_policy([], worker_root=tmp_path / "worker")
    data = next(line for line in policy.splitlines() if line.startswith("(deny file-read-data"))
    metadata = next(line for line in policy.splitlines() if line.startswith("(deny file-read-metadata"))
    writes = next(line for line in policy.splitlines() if line.startswith("(deny file-write*"))
    assert ('(require-all (vnode-type DIRECTORY) (require-any '
            '(literal "/System/Volumes/Preboot/Cryptexes/OS") (literal "/dev/fd")))') in data
    assert '(subpath "/System/Volumes/Preboot/Cryptexes/OS")' not in data
    assert '"/System/Volumes/Preboot/Cryptexes/OS"' not in writes
    assert '(literal "/dev/dtracehelper")' in data
    assert '"/dev/fd"' not in writes
    assert '"/dev/dtracehelper"' not in writes
    mountpoints = (
        "/System/Volumes/VM", "/System/Volumes/Update", "/System/Volumes/xarts",
        "/System/Volumes/iSCPreboot", "/System/Volumes/Hardware", "/System/Volumes/Data",
        "/System/Volumes/Data/home",
    )
    for path in ("/var", "/System/Cryptexes", "/System/Cryptexes/OS", *mountpoints):
        assert f"(literal {json.dumps(path)})" in metadata
        assert f"(literal {json.dumps(path)})" not in data
        assert f"(subpath {json.dumps(path)})" not in data
        assert f"(literal {json.dumps(path)})" not in writes
    disk_metadata = '(regex #"^/dev/disk[0-9]+(s[0-9]+)*$")'
    assert disk_metadata in metadata
    assert disk_metadata not in data
    assert disk_metadata not in writes
    for path in (Path("/dev"), Path("/Library"), Path.home().resolve()):
        assert f"(subpath {json.dumps(str(path))})" not in data


def test_stale_ps_parent_cannot_adopt_native_pid_one_service(tmp_path, monkeypatch):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    state["processes"] = {worker["pid"]: worker}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    service = _managed_process(configuration, ppid=1)
    state["processes"][service["pid"]] = service
    state["rows"][service["pid"]] = {**service, "ppid": worker["pid"],
                                       "command": " ".join(service["argv"])}
    resources.observe()
    assert service["pid"] not in resources.lineage
    assert resources.receipt["observedServices"][0]["ownership"] == "unproved"
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("stale ancestry grants no signal authority"))
    assert resources.signal_groups(signal.SIGTERM) == []
    resources.finish()
    assert resources.quiet is False
    assert resources.receipt["status"] == "unknown"


@pytest.mark.parametrize("parent_state", ["birth", "uid", "pid", "absent", "denied"])
def test_new_child_requires_post_sample_parent_anchor(tmp_path, monkeypatch, parent_state):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    state["processes"] = {worker["pid"]: worker}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    service = _managed_process(configuration)
    state["processes"][service["pid"]] = service
    if parent_state in ("absent", "denied"):
        check = {"state": "absent" if parent_state == "absent" else "unknown", "identity": None}
        if parent_state == "denied":
            check.update(error="PermissionError", errorType="PermissionError", errno=13)
    else:
        changed = {"birth": "2000.000001", "uid": os.getuid() + 1, "pid": 1000009}[parent_state]
        check = {"state": "stable", "identity": {
            key: (changed if key == parent_state else worker[key])
            for key in ("pid", "ppid", "pgid", "uid", "birth", "state")
        }}
    state["births"][worker["pid"]] = check
    resources.observe()
    assert service["pid"] not in resources.lineage
    assert resources.receipt["observedServices"][0]["ownership"] == "unproved"
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("an unproved parent edge cannot authorize signaling"))
    assert resources.signal_groups(signal.SIGKILL) == []
    resources.finish()
    assert resources.receipt["status"] == "unknown"


@pytest.mark.parametrize("ppids,owned", [((1000001, 1000001), True), ((1000001, 1), True), ((1, 1), False)])
def test_new_child_transition_uses_both_native_parent_edges(tmp_path, monkeypatch, ppids, owned):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    state["processes"] = {worker["pid"]: worker}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    first = _managed_process(configuration, ppid=ppids[0], pgid=worker["pgid"])
    second = {**first, "ppid": ppids[1], "pgid": first["pid"]}
    state["processes"][first["pid"]] = first
    state["rows"][first["pid"]] = {**first, "ppid": worker["pid"], "command": " ".join(first["argv"])}
    state["identities"][first["pid"]] = _transition(first, second)
    resources.observe()
    assert (first["pid"] in resources.lineage) is owned
    assert resources.receipt["observedServices"] == []
    assert resources.quiet is False
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("transitional identities cannot authorize signaling"))
    assert resources.signal_groups(signal.SIGTERM) == []
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    if owned:
        assert resources.uncertain is False
        state["identities"].clear()
        state["processes"][first["pid"]] = second
        resources.observe()
        assert resources.receipt["observedServices"][0]["ownership"] == "owned_descendant"
        state["processes"] = {}
        resources.observe()
        resources.finish()
        assert resources.receipt["status"] == "settled"


@pytest.mark.parametrize("field,value", [("ppid", 1), ("pgid", 1000003), ("argv", ["private-exec-token"])])
def test_owned_transition_blocks_signal_and_quiet_without_permanent_unknown(tmp_path, monkeypatch, field, value):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration)
    state["processes"] = {worker["pid"]: worker, service["pid"]: service}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    second = {**service, field: value}
    state["identities"][service["pid"]] = _transition(service, second)
    resources.observe()
    assert resources.lineage[service["pid"]]["birth"] == service["birth"]
    assert resources.quiet is False
    assert any(item["pid"] == service["pid"] and item["reason"] == "owned_transitional"
               for item in resources.receipt["pendingProcesses"])
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("owned transition cannot authorize signaling"))
    assert resources.signal_groups(signal.SIGKILL) == []
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    assert resources.uncertain is False
    assert "private-exec-token" not in json.dumps(resources.receipt)
    assert '"argv"' not in json.dumps(resources.receipt)
    state["identities"].clear()
    state["processes"] = {}
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "settled"


def test_owned_setsid_helper_blocks_quiet_before_matching_service_exec(tmp_path, monkeypatch):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    child = _observed_process(1000002, ppid=worker["pid"], argv=["private-before-exec-token"])
    state["processes"] = {worker["pid"]: worker, child["pid"]: child}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    assert resources.receipt["observedServices"] == []
    assert resources.quiet is False
    assert any(item["pid"] == child["pid"] and item["reason"] == "escaped_owned"
               for item in resources.receipt["pendingProcesses"])
    resources.finish()
    assert resources.receipt["status"] == "unknown"
    assert resources.uncertain is False
    assert "private-before-exec-token" not in json.dumps(resources.receipt)
    state["rows"][child["pid"]] = {**child, "command": " ".join(child["argv"])}
    state["processes"][child["pid"]] = _managed_process(configuration)
    resources.observe()
    assert resources.receipt["observedServices"][0]["ownership"] == "owned_descendant"
    state["processes"] = {}
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "settled"


def test_owned_service_joining_foreign_group_never_registers_kill_authority(tmp_path, monkeypatch):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration, pgid=1000008)
    foreign = _observed_process(1000008, ppid=1)
    state["processes"] = {item["pid"]: item for item in (worker, service, foreign)}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    assert service["pgid"] not in resources.groups
    assert resources.quiet is False
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("foreign group join must not grant kill authority"))
    assert resources.signal_groups(signal.SIGTERM) == []
    resources.finish()
    assert resources.receipt["status"] == "unknown"


@pytest.mark.parametrize("member_state", ["unowned", "transitional", "unknown"])
def test_registered_group_rejects_unproved_or_transitional_member(tmp_path, monkeypatch, member_state):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration)
    state["processes"] = {worker["pid"]: worker, service["pid"]: service}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    member = _observed_process(1000003, ppid=1 if member_state == "unowned" else service["pid"],
                               pgid=service["pgid"])
    state["processes"][member["pid"]] = member
    if member_state == "transitional":
        state["identities"][member["pid"]] = _transition(member, {**member, "ppid": 1})
    elif member_state == "unknown":
        state["unknown"].add(member["pid"])
    resources.observe()
    assert resources.receipt["ownedGroups"][0]["ownershipObserved"] is False
    assert resources.quiet is False
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("every group member needs positive stable ownership"))
    assert resources.signal_groups(signal.SIGKILL) == []
    resources.finish()
    assert resources.receipt["status"] == "unknown"


@pytest.mark.parametrize("matching_sample", ["ps", "first", "second"])
def test_unanchored_captured_transition_checks_both_argv_sides(tmp_path, monkeypatch, matching_sample):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration)
    state["processes"] = {worker["pid"]: worker, service["pid"]: service}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    candidate = _observed_process(1000003, ppid=1, pgid=service["pgid"], argv=["nonmatching-before"])
    first = {**candidate, "argv": service["argv"] if matching_sample == "first" else candidate["argv"]}
    second = {**candidate, "argv": service["argv"] if matching_sample == "second" else ["nonmatching-after"]}
    state["processes"][candidate["pid"]] = candidate
    command = " ".join(service["argv"]) if matching_sample == "ps" else "nonmatching-ps-command"
    state["rows"][candidate["pid"]] = {**candidate, "command": command}
    state["identities"][candidate["pid"]] = _transition(first, second)
    resources.observe()
    assert candidate["pid"] not in resources.lineage
    assert not any(item["pid"] == candidate["pid"] for item in resources.receipt["observedServices"])
    assert any(item["pid"] == candidate["pid"] and item["reason"] == "unanchored_service_transition"
               for item in resources.receipt["pendingProcesses"])
    assert resources.quiet is False
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("unanchored transition cannot authorize signaling"))
    assert resources.signal_groups(signal.SIGTERM) == []
    resources.finish()
    assert resources.receipt["status"] == "unknown"


def test_unrelated_background_processes_are_not_native_argv_candidates(tmp_path, monkeypatch):
    state, resources, _ = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    state["processes"] = {worker["pid"]: worker}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    background = [_observed_process(pid, ppid=1, pgid=pid, argv=["unrelated-background"])
                  for pid in range(1000010, 1000030)]
    state["processes"].update({item["pid"]: item for item in background})
    original = supervisor._process_identity

    def candidate_identity(pid):
        assert pid not in {item["pid"] for item in background}, "unrelated background native argv read"
        return original(pid)

    monkeypatch.setattr(supervisor, "_process_identity", candidate_identity)
    resources.observe()
    assert resources.receipt["observedServices"] == []
    assert resources.receipt.get("pendingProcesses", []) == []
    state["processes"].pop(worker["pid"])
    resources.observe()
    resources.finish()
    assert resources.receipt["status"] == "settled"


@pytest.mark.parametrize("state_change", ["absent", "migrated", "transitional", "reused", "unowned"])
def test_worker_group_snapshot_requires_current_native_membership(tmp_path, monkeypatch, state_change):
    state, resources, _ = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    child = _observed_process(1000002, ppid=worker["pid"], pgid=worker["pgid"])
    state["processes"] = {worker["pid"]: worker, child["pid"]: child}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    snapshot = {"observed": True, "sameOwner": True, "members": [worker, child],
                "runningPids": [worker["pid"], child["pid"]]}
    if state_change == "absent":
        state["processes"].pop(child["pid"])
    elif state_change == "migrated":
        state["processes"][child["pid"]] = {**child, "pgid": child["pid"]}
    elif state_change == "transitional":
        state["identities"][child["pid"]] = _transition(child, {**child, "pgid": child["pid"]})
    elif state_change == "reused":
        state["processes"][child["pid"]] = {**child, "birth": "2000.000002"}
    else:
        resources.lineage.pop(child["pid"])
        state["processes"][child["pid"]] = {**child, "ppid": 1}
    assert resources.worker_group_safe(snapshot) is (state_change in ("absent", "migrated"))
    if state_change in ("absent", "migrated", "transitional"):
        assert resources.uncertain is False
    if state_change == "migrated":
        resources.observe()
        assert resources.quiet is False
        assert any(item["pid"] == child["pid"] and item["reason"] == "escaped_owned"
                   for item in resources.receipt["pendingProcesses"])
    if state_change in ("absent", "migrated", "transitional"):
        state["identities"].clear()
        state["processes"] = {}
        resources.observe()
        resources.finish()
        assert resources.receipt["status"] == "settled"


@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize("field,value,valid", [("ppid", 1, True), ("pgid", 1000003, False),
                                               ("argv", ["after-exec"], False)])
def test_listener_revalidation_only_tolerates_endpoint_irrelevant_transition(tmp_path, monkeypatch, field, value, valid, owned):
    service = _managed_process(_managed_configuration(tmp_path))
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: subprocess.CompletedProcess(
        ["/usr/sbin/lsof"], 0, "p1000002\nf12\nn127.0.0.1:4723\nTST=LISTEN\n", ""))
    monkeypatch.setattr(supervisor, "_process_identity", lambda _: _transition(service, {**service, field: value}))
    assert supervisor._service_endpoint(service, owned=owned)["observed"] is (valid and owned)


@pytest.mark.parametrize("failure", ["transitional", "wrong_parent", "wrong_group", "wrong_uid", "absent", "unknown"])
def test_worker_registration_requires_stable_direct_child_anchor(tmp_path, monkeypatch, failure):
    state, resources, _ = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    state["processes"][worker["pid"]] = worker
    if failure == "transitional":
        state["identities"][worker["pid"]] = _transition(worker, {**worker, "ppid": 1})
    elif failure == "absent":
        state["processes"].clear()
    elif failure == "unknown":
        state["unknown"].add(worker["pid"])
    else:
        field, value = {"wrong_parent": ("ppid", 1), "wrong_group": ("pgid", 1000009),
                        "wrong_uid": ("uid", os.getuid() + 1)}[failure]
        state["processes"][worker["pid"]] = {**worker, field: value}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    assert worker["pid"] not in resources.lineage
    assert resources.uncertain is True
    resources.finish()
    assert resources.receipt["status"] == "unknown"


@pytest.mark.parametrize("missing_field", ["pid", "uid", "birth", "argv"])
def test_incomplete_native_identity_is_unknown_without_exception_body(monkeypatch, missing_field):
    native = _observed_process(1000002, argv=["private-malformed-native-token"])
    native.pop(missing_field)
    reader = "_darwin_process" if sys.platform == "darwin" else "_linux_process"
    monkeypatch.setattr(supervisor, reader, lambda _: native)
    observation = supervisor._process_identity(1000002)
    assert observation["state"] == "unknown"
    assert observation["identity"] is None
    assert "private-malformed-native-token" not in json.dumps(observation)


@pytest.mark.parametrize("zombie", [False, True])
def test_parent_birth_anchor_uses_native_scalars_without_argv(monkeypatch, zombie):
    def proc_pidinfo(pid, _flavor, _argument, pointer, size):
        info = supervisor.ctypes.cast(pointer, supervisor.ctypes.POINTER(supervisor._BSDProcessInfo)).contents
        info.pid = pid
        info.ppid = 1
        info.pgid = pid
        info.uid = os.getuid()
        info.start_seconds = 1000
        info.start_microseconds = 123456
        info.status = 5 if zombie else 2
        return size

    def library(_path, *, use_errno):
        return SimpleNamespace(proc_pidinfo=proc_pidinfo)

    monkeypatch.setattr(supervisor.ctypes, "CDLL", library)
    if sys.platform != "darwin":
        monkeypatch.setattr(supervisor, "_linux_birth", supervisor._darwin_birth)
    observation = supervisor._process_birth(1000001)
    assert observation == {"state": "stable", "identity": {
        "pid": 1000001, "ppid": 1, "pgid": 1000001, "uid": os.getuid(),
        "birth": "1000.123456", "state": "Z" if zombie else "R",
    }}


@pytest.mark.parametrize("zombie", [False, True])
def test_new_child_parent_birth_check_accepts_unreaped_zombie_anchor(tmp_path, monkeypatch, zombie):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    state["processes"][worker["pid"]] = worker
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    state["births"][worker["pid"]] = {"state": "stable", "identity": {
        key: ("Z" if zombie else "R") if key == "state" else worker[key]
        for key in ("pid", "ppid", "pgid", "uid", "birth", "state")
    }}
    service = _managed_process(configuration)
    state["processes"][service["pid"]] = service
    resources.observe()
    assert resources.receipt["observedServices"][0]["ownership"] == "owned_descendant"
    assert resources.uncertain is False
    assert resources.quiet is False


@pytest.mark.parametrize("change", ["transitional", "unknown", "birth", "uid", "pgid", "absent"])
def test_group_signal_rechecks_native_identity_after_listener_observation(tmp_path, monkeypatch, change):
    state, resources, configuration = _managed_world(tmp_path, monkeypatch)
    assert resources.baseline()
    worker = _observed_process(1000001)
    service = _managed_process(configuration)
    state["processes"] = {worker["pid"]: worker, service["pid"]: service}
    resources.start_worker(SimpleNamespace(pid=worker["pid"]))
    resources.observe()
    endpoint = dict(resources.receipt["observedServices"][0]["endpoint"])

    def listener_then_transition(_identity, **_kwargs):
        if change == "transitional":
            observation = _transition(service, {**service, "ppid": 1})
        elif change in ("unknown", "absent"):
            observation = {"state": change, "identity": None}
        else:
            value = {"birth": "2000.000002", "uid": os.getuid() + 1, "pgid": 1000008}[change]
            observation = {"state": "stable", "identity": {**service, change: value}}
        state["identities"][service["pid"]] = observation
        return endpoint

    monkeypatch.setattr(supervisor, "_service_endpoint", listener_then_transition)
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("post-observation identity change cannot authorize signaling"))
    assert resources.signal_groups(signal.SIGTERM) == []
    resources.finish()
    assert resources.receipt["forced"] is False
    assert resources.receipt["status"] == "unknown"


def test_native_multi_field_lifecycle_transition_keeps_one_anchor(monkeypatch):
    first = _observed_process(1000002, ppid=1000001, pgid=1000001)
    second = {**first, "ppid": 1, "pgid": first["pid"], "argv": ["private-after-exec"]}
    samples = iter((first, second))
    reader = "_darwin_process" if sys.platform == "darwin" else "_linux_process"
    monkeypatch.setattr(supervisor, reader, lambda _: next(samples))
    observation = supervisor._process_identity(first["pid"])
    assert observation == _transition(first, second)
    assert observation["first"] is first
    assert observation["second"] is second


def test_anchor_change_is_not_hidden_by_simultaneous_lifecycle_mutation(monkeypatch):
    first = _observed_process(1000002, ppid=1000001)
    second = {**first, "ppid": 1, "birth": "2000.000002", "argv": ["private-reused-pid-token"]}
    samples = iter((first, second))
    reader = "_darwin_process" if sys.platform == "darwin" else "_linux_process"
    monkeypatch.setattr(supervisor, reader, lambda _: next(samples))
    observation = supervisor._process_identity(first["pid"])
    assert observation["state"] == "unknown"
    assert observation["identity"] is None
    assert "birth" in observation["changedFields"]
    assert "private-reused-pid-token" not in json.dumps(observation)


@pytest.mark.parametrize("native_result", ["absent", "denied"])
def test_native_parent_birth_observation_distinguishes_absence_and_denial(monkeypatch, native_result):
    def birth(_pid):
        if native_result == "denied":
            raise PermissionError(13, "private-parent-birth-error-body")
        return None

    reader = "_darwin_birth" if sys.platform == "darwin" else "_linux_birth"
    monkeypatch.setattr(supervisor, reader, birth)
    observation = supervisor._process_birth(1000001)
    assert observation["state"] == ("absent" if native_result == "absent" else "unknown")
    assert observation["identity"] is None
    assert "private-parent-birth-error-body" not in json.dumps(observation)


@pytest.mark.parametrize("stage", ["proc_pidinfo", "sysctl_size", "sysctl_argv"])
def test_darwin_einval_without_exit_evidence_stays_unknown(darwin_native_failure, stage):
    darwin_native_failure.stage = stage
    darwin_native_failure.error_number = 22
    observation = supervisor._process_identity(1000002)
    assert observation["state"] == "unknown"
    assert observation["errno"] == 22


@pytest.mark.parametrize("pid", [0, -1, True, 2147483648, "123"])
@pytest.mark.parametrize("reader", [supervisor._darwin_birth, supervisor._darwin_argv])
def test_darwin_invalid_pid_never_reaches_native_syscalls(monkeypatch, pid, reader):
    monkeypatch.setattr(supervisor.ctypes, "CDLL", lambda *_a, **_k: pytest.fail("invalid pid syscall"))
    with pytest.raises(ValueError, match="invalid process pid"):
        reader(pid)


@pytest.mark.parametrize("state", ["absent", "zombie", "alive", "reused", "denied"])
def test_darwin_argv_einval_requires_current_exit_evidence(monkeypatch, state):
    initial = _observed_process(1000002)
    reads = 0

    def birth(_pid):
        nonlocal reads
        reads += 1
        if reads == 1:
            return initial
        if state == "denied":
            raise PermissionError(13, "unavailable")
        if state == "absent":
            return None
        return {**initial, "state": "Z" if state in ("zombie", "reused") else "R",
                "birth": "different" if state == "reused" else initial["birth"]}

    def argv(_pid):
        raise OSError(22, "process argv unavailable")

    monkeypatch.setattr(supervisor, "_darwin_birth", birth)
    monkeypatch.setattr(supervisor, "_darwin_argv", argv)
    if state == "absent":
        assert supervisor._darwin_process(initial["pid"]) is None
    elif state == "zombie":
        result = supervisor._darwin_process(initial["pid"])
        assert result["state"] == "Z" and result["birth"] == initial["birth"]
        assert result["argv"] == []
    else:
        with pytest.raises(OSError) as caught:
            supervisor._darwin_process(initial["pid"])
        assert caught.value.errno == (13 if state == "denied" else 22)


@pytest.mark.parametrize("recheck", ["absent", "zombie", "alive", "einval", "denied"])
def test_darwin_birth_einval_has_one_bounded_exit_recheck(monkeypatch, recheck):
    calls = 0

    def proc_pidinfo(pid, _flavor, _argument, pointer, size):
        nonlocal calls
        calls += 1
        if calls == 1 or recheck in ("absent", "einval", "denied"):
            supervisor.ctypes.set_errno(22 if calls == 1 or recheck == "einval" else
                                        3 if recheck == "absent" else 13)
            return 0
        info = supervisor.ctypes.cast(pointer, supervisor.ctypes.POINTER(supervisor._BSDProcessInfo)).contents
        info.pid, info.ppid, info.pgid, info.uid = pid, 1, pid, os.getuid()
        info.start_seconds, info.status = 1000, 5 if recheck == "zombie" else 2
        return size

    monkeypatch.setattr(supervisor.ctypes, "CDLL", lambda *_a, **_k: SimpleNamespace(proc_pidinfo=proc_pidinfo))
    if recheck == "absent":
        assert supervisor._darwin_birth(1000002) is None
    elif recheck == "zombie":
        assert supervisor._darwin_birth(1000002)["state"] == "Z"
    else:
        with pytest.raises(OSError) as caught:
            supervisor._darwin_birth(1000002)
        assert caught.value.errno == 22
    assert calls == 2
