"""Real macOS lifecycle and trusted-parent receipt boundary proofs only.

Only the C helper forks. Pipes acknowledge every transition; timeouts detect
broken protocols rather than choosing an observation window. No service starts;
this is not a full device/model campaign and produces no FSQ business result.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import time

import pytest

from fsq_androidworld_eval import fsq_supervisor as supervisor
from fsq_androidworld_eval.fsq_evidence import managed_resources_settled


pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="requires real macOS process identities")

_PROTOCOL_TIMEOUT = 10
_HELPER_LIFETIME = 45
_IDENTITY_KEYS = frozenset(("pid", "ppid", "pgid", "uid", "birth", "state"))

_C_HELPER = r"""
#include <errno.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;

static int write_all(int fd, const char *buffer, size_t length) {
    while (length != 0) {
        ssize_t written = write(fd, buffer, length);
        if (written < 0 && errno == EINTR) continue;
        if (written <= 0) return -1;
        buffer += written;
        length -= (size_t)written;
    }
    return 0;
}

static int emit(int fd, const char *name, long a, long b, long c, long d) {
    char buffer[192];
    int length = snprintf(buffer, sizeof(buffer), "%s %ld %ld %ld %ld\n", name, a, b, c, d);
    if (length < 0 || (size_t)length >= sizeof(buffer)) return -1;
    return write_all(fd, buffer, (size_t)length);
}

static void fail(int fd, int stage) {
    int code = errno;
    /* The protocol records only fixed event names and integers, never strerror. */
    if (emit(fd, "ERROR", (long)getpid(), stage, code, 0) != 0) _exit(92);
    _exit(91);
}

static void report(int fd, const char *name, int detail) {
    if (emit(fd, name, (long)getpid(), (long)getppid(), (long)getpgrp(), detail) != 0)
        fail(fd, 1);
}

static int number(const char *text) {
    char *end = NULL;
    errno = 0;
    long value = strtol(text, &end, 10);
    if (errno != 0 || end == text || *end != '\0' || value < 0 || value > INT_MAX) return -1;
    return (int)value;
}

static int command(int fd, int events, char *value) {
    struct pollfd descriptor = {fd, POLLIN, 0};
    int ready;
    do { ready = poll(&descriptor, 1, 45000); } while (ready < 0 && errno == EINTR);
    if (ready == 0) { errno = ETIMEDOUT; fail(events, 2); }
    if (ready < 0) fail(events, 3);
    if ((descriptor.revents & (POLLERR | POLLNVAL)) != 0) { errno = EBADF; fail(events, 4); }
    ssize_t count;
    do { count = read(fd, value, 1); } while (count < 0 && errno == EINTR);
    if (count < 0) fail(events, 5);
    return count == 1;
}

static void close_checked(int fd, int events) {
    if (close(fd) != 0) fail(events, 6);
}

static void format_number(char *buffer, size_t size, int value, int events) {
    int length = snprintf(buffer, size, "%d", value);
    if (length < 0 || (size_t)length >= size) { errno = EOVERFLOW; fail(events, 7); }
}

static void child_loop(const char *executable, const char *marker, int control, int events, int generation) {
    alarm(45);
    report(events, generation == 0 ? "CHILD_READY" : "EXEC", generation);
    char value;
    while (command(control, events, &value)) {
        if (value == 'S') {
            if (setsid() < 0) fail(events, 8);
            report(events, "SESSION", 0);
        } else if (value == 'X') {
            char control_text[32], events_text[32], generation_text[32];
            format_number(control_text, sizeof(control_text), control, events);
            format_number(events_text, sizeof(events_text), events, events);
            format_number(generation_text, sizeof(generation_text), generation + 1, events);
            char *arguments[] = {(char *)executable, (char *)marker, "--child", control_text,
                                 events_text, generation_text, "--address", "127.0.0.1",
                                 "--port", "4723", NULL};
            execve(executable, arguments, environ);
            fail(events, 9);
        } else if (value == 'R') {
            /* Python has already wait/reaped the parent before requesting this ack. */
            if (getppid() != 1) { errno = ECHILD; fail(events, 10); }
            report(events, "REPARENT", 0);
        } else {
            errno = EINVAL;
            fail(events, 11);
        }
    }
    report(events, "CHILD_EXIT", 0);
    close_checked(control, events);
    close_checked(events, events);
    _exit(0);
}

int main(int argc, char **argv) {
    if (signal(SIGPIPE, SIG_IGN) == SIG_ERR) return 80;
    if (signal(SIGALRM, SIG_DFL) == SIG_ERR) return 80;
    alarm(45);
    if (argc == 10 && strcmp(argv[2], "--child") == 0) {
        int control = number(argv[3]), events = number(argv[4]), generation = number(argv[5]);
        if (control < 0 || events < 0 || generation < 1 || generation > 2) return 81;
        child_loop(argv[0], argv[1], control, events, generation);
        return 82;
    }
    if (argc != 6 || strcmp(argv[1], "--worker") != 0) return 83;
    int parent_control = number(argv[3]), child_control = number(argv[4]), events = number(argv[5]);
    if (parent_control < 0 || child_control < 0 || events < 0) return 84;
    report(events, "PARENT", 0);
    pid_t child = fork();
    if (child < 0) fail(events, 12);
    if (child == 0) {
        close_checked(parent_control, events);
        child_loop(argv[0], argv[2], child_control, events, 0);
        return 85;
    }
    close_checked(child_control, events);
    if (emit(events, "FORK", (long)child, (long)getpid(), (long)getpgrp(), 0) != 0) fail(events, 13);
    char value;
    while (command(parent_control, events, &value)) {
        if (value != 'Q') { errno = EINVAL; fail(events, 14); }
        report(events, "PARENT_EXIT", 0);
        /* Deliberately leave a living child for the PID-1 reparent case. */
        _exit(0);
    }
    int status;
    pid_t reaped;
    do { reaped = waitpid(child, &status, 0); } while (reaped < 0 && errno == EINTR);
    if (reaped != child) fail(events, 15);
    if (emit(events, "REAPED", (long)child, (long)getpid(), (long)getpgrp(), status) != 0)
        fail(events, 16);
    close_checked(parent_control, events);
    close_checked(events, events);
    return WIFEXITED(status) && WEXITSTATUS(status) == 0 ? 0 : 86;
}
"""


def _scalars(identity):
    if identity is None:
        return None
    return {key: value for key, value in identity.items() if key in _IDENTITY_KEYS}


def _native_identity(pid):
    observation = supervisor._process_identity(pid)
    assert observation["state"] == "stable", observation
    assert observation["identity"] is not None
    return observation["identity"]


def _table_row(table, pid):
    assert table["observed"] is True, table.get("error")
    matches = [row for row in table["members"] if row["pid"] == pid]
    assert len(matches) == 1
    return matches[0]




def _new_resources(binary, tmp_path):
    root = (tmp_path / "managed-marker-root").resolve()
    root.mkdir()
    marker = root / "lifecycle-marker"
    marker.write_text("synthetic lifecycle marker; not an Appium entry point\n")
    configuration = {"root": str(root), "nodePath": str(binary), "appiumEntry": str(marker)}
    receipt = {"schemaVersion": 1, "service": configuration, "status": "not_started",
               "baselineClear": False, "observedServices": [], "terminalServices": [], "forced": False}
    resources = supervisor._ManagedResources(configuration, receipt)
    assert resources.baseline() is True
    return resources, configuration


@pytest.fixture(scope="module")
def lifecycle_binary(tmp_path_factory):
    compiler = shutil.which("cc")
    if compiler is None:
        pytest.skip("requires a C compiler (cc, normally Xcode Command Line Tools)")
    directory = tmp_path_factory.mktemp("macos-lifecycle-helper").resolve()
    source = directory / "lifecycle_helper.c"
    binary = directory / "lifecycle-helper"
    source.write_text(_C_HELPER)
    subprocess.run(
        [compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", "-O0", str(source), "-o", str(binary)],
        cwd=directory, capture_output=True, text=True, timeout=30, check=True,
    )
    return binary


@pytest.fixture
def lifecycle_evidence(tmp_path, request):
    path = tmp_path / "lifecycle-evidence.json"
    evidence = {"case": request.node.name, "mechanismOnly": True, "historicalR3CauseClaimed": False,
                "trustedParentReceiptBoundaryOnly": True, "fullDeviceModelCampaign": False}
    request.node.user_properties.append(("lifecycleEvidence", str(path)))
    yield evidence
    path.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")


class _Lifecycle:
    """An owned launcher, a pipe-controlled C child, and an exit-only kqueue watch."""

    def __init__(self, binary, configuration, evidence):
        self.binary = binary
        self.configuration = configuration
        self.evidence = evidence
        self.process = None
        self.child_pid = None
        self.parent_write = None
        self.child_write = None
        self.events_read = None
        self.exit_queue = None
        self.generation = 0
        self.parent_exited_early = False
        self.buffer = b""
        self.pending = []
        self.protocol = []
        self.evidence["protocol"] = self.protocol

    def start(self):
        parent_read, self.parent_write = os.pipe()
        child_read, self.child_write = os.pipe()
        self.events_read, events_write = os.pipe()
        try:
            self.process = subprocess.Popen(
                [str(self.binary), "--worker", self.configuration["appiumEntry"],
                 str(parent_read), str(child_read), str(events_write)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                pass_fds=(parent_read, child_read, events_write), start_new_session=True,
            )
        finally:
            for fd in (parent_read, child_read, events_write):
                os.close(fd)
        parent = self.event("PARENT")
        assert parent[0] == self.process.pid
        assert parent[2] == self.process.pid
        fork = self.event("FORK")
        self.child_pid = fork[0]
        assert fork[1] == self.process.pid
        # Watch before any transition; the child is still blocked on its pipe.
        self.exit_queue = select.kqueue()
        self.exit_queue.control([
            select.kevent(self.child_pid, filter=select.KQ_FILTER_PROC,
                          flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT),
        ], 0, 0)
        child = self.event("CHILD_READY")
        assert child[:3] == [self.child_pid, self.process.pid, self.process.pid]
        self.evidence["initialParent"] = _scalars(_native_identity(self.process.pid))
        self.evidence["initialChild"] = _scalars(_native_identity(self.child_pid))

    def _line(self, deadline):
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            assert remaining > 0, "helper protocol timed out"
            ready, _, _ = select.select([self.events_read], [], [], remaining)
            assert ready, "helper protocol timed out"
            chunk = os.read(self.events_read, 4096)
            if not chunk:
                assert not self.buffer, "truncated helper event"
                return None
            self.buffer += chunk
            assert len(self.buffer) <= 8192, "unbounded helper output"
        line, self.buffer = self.buffer.split(b"\n", 1)
        return line

    def _message(self, deadline):
        line = self._line(deadline)
        if line is None:
            return None
        fields = line.decode("ascii").split()
        assert len(fields) == 5
        name = fields[0]
        assert name in {"PARENT", "FORK", "CHILD_READY", "SESSION", "EXEC", "REPARENT",
                        "CHILD_EXIT", "PARENT_EXIT", "REAPED", "ERROR"}
        values = [int(value) for value in fields[1:]]
        self.protocol.append({"event": name, "values": values})
        return name, values

    def event(self, expected):
        deadline = time.monotonic() + _PROTOCOL_TIMEOUT
        while True:
            for index, (name, values) in enumerate(self.pending):
                if name == "ERROR":
                    raise AssertionError(f"C helper failure: {values}")
                if name == expected:
                    del self.pending[index]
                    return values
            message = self._message(deadline)
            assert message is not None, f"helper closed before {expected}"
            self.pending.append(message)

    def _send(self, descriptor, command):
        assert os.write(descriptor, command) == 1

    def setsid(self):
        self._send(self.child_write, b"S")
        ack = self.event("SESSION")
        assert ack[:3] == [self.child_pid, self.process.pid, self.child_pid]

    def exec_next(self):
        self._send(self.child_write, b"X")
        self.generation += 1
        ack = self.event("EXEC")
        assert ack[0] == self.child_pid
        assert ack[3] == self.generation

    def exit_parent_and_ack_reparent(self):
        self._send(self.parent_write, b"Q")
        assert self.event("PARENT_EXIT")[0] == self.process.pid
        assert self.process.wait(timeout=_PROTOCOL_TIMEOUT) == 0
        self.parent_exited_early = True
        self._send(self.child_write, b"R")
        ack = self.event("REPARENT")
        assert ack[:3] == [self.child_pid, 1, self.child_pid]

    def close(self):
        # EOF is the only cleanup request: no process name matching or PID kills.
        cleanup = {"parentReaped": False, "childExitNoteObserved": False,
                   "childReapedByHelper": False, "parentExitedBeforeChild": self.parent_exited_early}
        self.evidence["cleanup"] = cleanup
        try:
            for name in ("child_write", "parent_write"):
                descriptor = getattr(self, name)
                if descriptor is not None:
                    os.close(descriptor)
                    setattr(self, name, None)
            if self.process is not None:
                cleanup["parentExitCode"] = self.process.wait(timeout=_HELPER_LIFETIME + 5)
                cleanup["parentReaped"] = True
            if self.exit_queue is not None:
                notes = self.exit_queue.control(None, 1, _HELPER_LIFETIME + 5)
                cleanup["childExitNoteObserved"] = any(
                    note.ident == self.child_pid and note.filter == select.KQ_FILTER_PROC
                    and bool(note.fflags & select.KQ_NOTE_EXIT) for note in notes
                )
                cleanup["childExitNotes"] = [
                    {"pid": int(note.ident), "flags": int(note.flags),
                     "fflags": int(note.fflags), "data": int(note.data)} for note in notes
                ]
            if self.events_read is not None:
                deadline = time.monotonic() + _PROTOCOL_TIMEOUT
                while self._message(deadline) is not None:
                    pass
            reaped = [entry["values"] for entry in self.protocol if entry["event"] == "REAPED"]
            child_exits = [entry["values"] for entry in self.protocol if entry["event"] == "CHILD_EXIT"]
            cleanup["childExitAcknowledged"] = any(values[0] == self.child_pid for values in child_exits)
            cleanup["childReapedByHelper"] = any(
                values[0] == self.child_pid and os.waitstatus_to_exitcode(values[3]) == 0 for values in reaped
            )
            assert not any(entry["event"] == "ERROR" for entry in self.protocol), self.protocol
            if self.process is not None:
                assert cleanup["parentExitCode"] == 0, cleanup
            if self.child_pid is not None:
                assert cleanup["childExitNoteObserved"] is True, cleanup
                assert cleanup["childExitAcknowledged"] is True, cleanup
                assert cleanup["childReapedByHelper"] is (not self.parent_exited_early), cleanup
        finally:
            if self.exit_queue is not None:
                self.exit_queue.close()
            if self.events_read is not None:
                os.close(self.events_read)


@contextmanager
def _running_helper(binary, configuration, evidence):
    helper = _Lifecycle(binary, configuration, evidence)
    try:
        helper.start()
        yield helper
    finally:
        helper.close()


@contextmanager
def _exec_between_reads(monkeypatch, helper):
    """Return each actual libproc/sysctl sample unchanged, coordinating only exec."""
    native_reader = supervisor._darwin_process
    samples = []

    def reader(pid):
        actual = native_reader(pid)
        if pid == helper.child_pid:
            samples.append(_scalars(actual))
            if len(samples) == 1:
                helper.exec_next()
        return actual

    with monkeypatch.context() as patch:
        patch.setattr(supervisor, "_darwin_process", reader)
        yield samples
    assert len(samples) == 2
    assert samples[0] is not None and samples[1] is not None
    assert samples[0]["pid"] == samples[1]["pid"] == helper.child_pid
    assert samples[0]["birth"] == samples[1]["birth"]


def _consume_parent_receipt(resources, helper, tmp_path, evidence, *, phase, settled):
    """Serialize the real registry, not a worker-supplied settlement claim."""
    resources.finish()
    registry_path = tmp_path / f"{phase}-registry.private.json"
    supervisor.private_json(registry_path, resources.receipt)
    registry = json.loads(registry_path.read_text())
    exit_code = helper.process.poll()
    envelope = {"pid": helper.process.pid, "pgid": helper.process.pid,
                "exitCode": exit_code, "workerExitObserved": exit_code is not None,
                "managedResources": registry}
    if "cleanup" in evidence:
        envelope["helperCleanup"] = evidence["cleanup"]
    path = tmp_path / f"{phase}-trusted-parent-process.private.json"
    supervisor.private_json(path, envelope)
    trusted = json.loads(path.read_text())
    assert managed_resources_settled(trusted, helper.configuration) is settled
    assert trusted["managedResources"]["status"] == ("settled" if settled else "unknown")
    assert '"argv"' not in json.dumps(registry)
    assert resources.uncertain is False
    assert "identityFailure" not in registry
    evidence.setdefault("parentReceiptConsumption", []).append({
        "phase": phase, "registryPath": str(registry_path), "processPath": str(path),
        "settled": settled, "workerExitObserved": trusted["workerExitObserved"],
        "exitCode": trusted["exitCode"],
    })


def _assert_settled_after_exit(resources, helper, tmp_path, evidence):
    resources.observe()
    assert resources.quiet is True
    assert evidence["cleanup"]["parentReaped"] is True
    assert evidence["cleanup"]["childExitNoteObserved"] is True
    _consume_parent_receipt(resources, helper, tmp_path, evidence, phase="after-eof", settled=True)
    evidence["finalStatus"] = resources.receipt["status"]


def test_a1_real_setsid_between_ps_and_native_identity(
    lifecycle_binary, lifecycle_evidence, tmp_path, monkeypatch,
):
    resources, configuration = _new_resources(lifecycle_binary, tmp_path)
    native_table = supervisor._process_table
    with _running_helper(lifecycle_binary, configuration, lifecycle_evidence) as helper:
        resources.start_worker(helper.process)
        assert resources.uncertain is False
        old_pgid = helper.process.pid
        snapshots = []

        def table_then_setsid():
            snapshot = native_table()
            row = _table_row(snapshot, helper.child_pid)
            assert row["ppid"] == helper.process.pid
            assert row["pgid"] == old_pgid
            snapshots.append(_scalars(row))
            helper.setsid()
            after = _native_identity(helper.child_pid)
            assert after["pgid"] == helper.child_pid
            assert after["birth"] == lifecycle_evidence["initialChild"]["birth"]
            lifecycle_evidence["afterSetsid"] = _scalars(after)
            return snapshot

        with monkeypatch.context() as patch:
            patch.setattr(supervisor, "_process_table", table_then_setsid)
            resources.observe()
        assert len(snapshots) == 1
        lifecycle_evidence["sampledTableIdentity"] = snapshots[0]
        assert resources.lineage[helper.child_pid]["birth"] == lifecycle_evidence["initialChild"]["birth"]
        assert resources.quiet is False
        assert resources.receipt["observedServices"] == []
        assert any(item["pid"] == helper.child_pid and item["reason"] == "escaped_owned"
                   for item in resources.receipt["pendingProcesses"])
        _consume_parent_receipt(resources, helper, tmp_path, lifecycle_evidence,
                                phase="setsid-before-exec", settled=False)
        # A stale pre-exec ps command must not hide an owned child's native exec.
        before_exec = native_table()
        helper.exec_next()
        with monkeypatch.context() as patch:
            patch.setattr(supervisor, "_process_table", lambda: before_exec)
            resources.observe()
        service = resources.services[(helper.child_pid, lifecycle_evidence["initialChild"]["birth"])]
        assert service["ownership"] == "owned_descendant"
        assert resources.quiet is False
    _assert_settled_after_exit(resources, helper, tmp_path, lifecycle_evidence)


def test_a2_real_exec_between_native_double_reads(
    lifecycle_binary, lifecycle_evidence, tmp_path, monkeypatch,
):
    resources, configuration = _new_resources(lifecycle_binary, tmp_path)
    with _running_helper(lifecycle_binary, configuration, lifecycle_evidence) as helper:
        resources.start_worker(helper.process)
        assert resources.uncertain is False
        helper.setsid()
        # Both genuine samples retain one anchor while exec changes native argv.
        with _exec_between_reads(monkeypatch, helper) as direct_samples:
            direct = supervisor._process_identity(helper.child_pid)
        assert direct["state"] == "transitional"
        assert direct["identity"] is None
        assert "argv" in direct["changedFields"]
        for key in ("pid", "birth", "uid"):
            assert direct["first"][key] == direct["second"][key]
        lifecycle_evidence["directNativeSamples"] = direct_samples
        lifecycle_evidence["directIdentityTransition"] = {
            "state": direct["state"], "changedFields": direct["changedFields"],
            "firstIdentity": _scalars(direct["first"]), "secondIdentity": _scalars(direct["second"]),
        }
        # A second exec changes a real argv generation during observe.capture.
        with _exec_between_reads(monkeypatch, helper) as capture_samples:
            resources.observe()
        lifecycle_evidence["captureNativeSamples"] = capture_samples
        assert resources.quiet is False
        assert resources.receipt["observedServices"] == []
        assert helper.child_pid in resources.lineage
        _consume_parent_receipt(resources, helper, tmp_path, lifecycle_evidence,
                                phase="exec-transition", settled=False)
        resources.observe()
        service = resources.services[(helper.child_pid, lifecycle_evidence["initialChild"]["birth"])]
        assert service["ownership"] == "owned_descendant"
        assert resources.quiet is False
    _assert_settled_after_exit(resources, helper, tmp_path, lifecycle_evidence)


def test_b_real_owned_child_reparents_to_pid_one_after_ps_snapshot(
    lifecycle_binary, lifecycle_evidence, tmp_path, monkeypatch,
):
    resources, configuration = _new_resources(lifecycle_binary, tmp_path)
    native_table = supervisor._process_table
    with _running_helper(lifecycle_binary, configuration, lifecycle_evidence) as helper:
        resources.start_worker(helper.process)
        helper.setsid()
        helper.exec_next()
        resources.observe()
        assert resources.uncertain is False
        parent = resources.lineage[helper.process.pid]
        child = resources.lineage[helper.child_pid]
        assert child["ppid"] == parent["pid"]
        assert child["pgid"] == child["pid"]
        service = resources.services[(child["pid"], child["birth"])]
        assert service["ownership"] == "owned_descendant"
        assert resources.groups[child["pgid"]]["safe"] is True
        lifecycle_evidence["registeredParent"] = _scalars(parent)
        lifecycle_evidence["registeredOwnedChild"] = _scalars(child)
        lifecycle_evidence["registeredOwnership"] = service["ownership"]
        snapshots = []

        def table_then_parent_exit():
            snapshot = native_table()
            row = _table_row(snapshot, helper.child_pid)
            assert row["ppid"] == helper.process.pid
            snapshots.append(_scalars(row))
            helper.exit_parent_and_ack_reparent()
            after = _native_identity(helper.child_pid)
            assert after["ppid"] == 1
            assert after["birth"] == child["birth"]
            lifecycle_evidence["afterReparent"] = _scalars(after)
            return snapshot

        with monkeypatch.context() as patch:
            patch.setattr(supervisor, "_process_table", table_then_parent_exit)
            resources.observe()
        assert len(snapshots) == 1
        lifecycle_evidence["sampledTableIdentity"] = snapshots[0]
        assert resources.lineage[helper.child_pid]["birth"] == child["birth"]
        assert resources.services[(child["pid"], child["birth"])]["ownership"] == "owned_descendant"
        assert resources.quiet is False
        assert resources.receipt["terminalServices"][0]["ownership"] == "owned_descendant"
        _consume_parent_receipt(resources, helper, tmp_path, lifecycle_evidence,
                                phase="reparented-live", settled=False)
    _assert_settled_after_exit(resources, helper, tmp_path, lifecycle_evidence)


def test_real_unreaped_zombie_procargs_einval_and_exit_race(monkeypatch, lifecycle_evidence):
    """Keep a real child unreaped; coordinate exit after an actual live birth read."""
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(write_fd)
        os.read(read_fd, 1)
        os._exit(0)
    os.close(read_fd)
    native_birth = supervisor._darwin_birth
    released = False
    try:
        live = native_birth(pid)
        assert live is not None and live["state"] != "Z"

        def wait_for_zombie():
            deadline = time.monotonic() + _PROTOCOL_TIMEOUT
            while time.monotonic() < deadline:
                row = _table_row(supervisor._process_table(), pid)
                if row["state"].startswith("Z"):
                    return row
                time.sleep(0.005)
            pytest.fail("child did not become an unreaped zombie")

        def birth_then_exit(target):
            nonlocal released
            result = native_birth(target)
            if target == pid and not released:
                assert result is not None and result["state"] != "Z"
                released = True
                os.write(write_fd, b"x")
                lifecycle_evidence["zombieTableIdentity"] = _scalars(wait_for_zombie())
            return result

        monkeypatch.setattr(supervisor, "_darwin_birth", birth_then_exit)
        observation = supervisor._process_identity(pid)
        assert observation["state"] in ("absent", "stable", "transitional"), observation
        if observation["state"] == "stable":
            assert observation["identity"]["state"] == "Z"
        # Direct real sysctl, no mocked errno or synthetic native response.
        with pytest.raises(OSError) as caught:
            supervisor._darwin_argv(pid)
        assert caught.value.errno == 22
        lifecycle_evidence.update(rawProcargsErrno=caught.value.errno,
                                  exitRaceObservation=observation, childUnreaped=True)
    finally:
        os.close(write_fd)
        os.waitpid(pid, 0)
