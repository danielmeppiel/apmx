"""Real local processes and independent exact-byte assessment workspaces."""

import contextlib
import errno
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from apmx.contracts import process, records, workspace
from apmx.contracts.models import (
    Artifact,
    CheckObservation,
    ContractError,
    ContractLimits,
    ContractSource,
    LeafContract,
    LeafPlan,
    Outcome,
    ProcessObservation,
    ProcessRequest,
    RunResult,
)
from apmx.utils.atomic_io import atomic_write_text

pytestmark = [
    pytest.mark.component,
    pytest.mark.skipif(os.name != "posix", reason="Native contract execution is POSIX-only"),
]


def _plan(root: Path) -> LeafPlan:
    source = root / "test.contract.md"
    source.write_bytes(b"---\nproduces: fix.patch\n---\nWrite a patch.\n")
    (root / "apm.yml").write_text("name: fixture\nversion: 0.0.0\n", encoding="utf-8")
    (root / "input.txt").write_bytes(b"old\r\n")
    return LeafPlan(
        LeafContract(
            source,
            hashlib.sha256(source.read_bytes()).hexdigest(),
            "Patch",
            ("input.txt",),
            "fix.patch",
            (),
        ),
        root,
        Path(sys.executable),
    )


def _capture(tmp_path: Path) -> tuple[LeafPlan, Path]:
    plan = _plan(tmp_path)
    run = tmp_path / "run"
    run.mkdir()
    return plan, run


def test_exact_bytes_and_independent_self_applied_patch(tmp_path: Path) -> None:
    plan, run = _capture(tmp_path)
    snapshot = workspace.capture_workspace(plan, run)
    assert (snapshot.root / "input.txt").read_bytes() == b"old\r\n"
    assert workspace.local_git(snapshot.root, "show", "HEAD:input.txt") == b"old\r\n"
    patch = b"diff --git a/input.txt b/input.txt\n--- a/input.txt\n+++ b/input.txt\n@@ -1 +1 @@\n-old\r\n+new\r\n"
    (snapshot.producer / "fix.patch").write_bytes(patch)
    artifact = workspace.capture_output(snapshot, "fix.patch", run)
    assert artifact is not None
    assert artifact.sha256 == hashlib.sha256(patch).hexdigest()
    for name in ("one", "two"):
        check = workspace.prepare_check_workspace(snapshot, artifact, run, name)
        assert (check / "input.txt").read_bytes() == b"old\r\n"
        workspace.local_git(check, "apply", "--", "fix.patch")
        assert (check / "input.txt").read_bytes() == b"new\r\n"
        assert workspace.verify_check_integrity(snapshot, artifact, check)
    assert (tmp_path / "input.txt").read_bytes() == b"old\r\n"


def test_effective_tracked_edits_deletions_and_selected_untracked(tmp_path: Path) -> None:
    plan, run = _capture(tmp_path)
    workspace.local_git(tmp_path, "init", "--quiet")
    (tmp_path / "deleted.txt").write_text("remove", encoding="utf-8")
    workspace.local_git(tmp_path, "add", "--", "input.txt", "deleted.txt")
    workspace.local_git(tmp_path, "commit", "--quiet", "-m", "Original")
    original = workspace.local_git(tmp_path, "rev-parse", "HEAD").decode().strip()
    (tmp_path / "input.txt").write_bytes(b"working bytes\n")
    (tmp_path / "deleted.txt").unlink()
    (tmp_path / ".gitignore").write_text("unselected-secret.txt\n", encoding="utf-8")
    (tmp_path / "unselected-secret.txt").write_text("not selected", encoding="utf-8")
    snapshot = workspace.capture_workspace(plan, run)
    assert snapshot.original_head == original
    assert workspace.local_git(snapshot.root, "show", "HEAD:input.txt") == b"working bytes\n"
    assert not (snapshot.root / "deleted.txt").exists()
    assert not (snapshot.root / "unselected-secret.txt").exists()
    assert (snapshot.root / "test.contract.md").exists()
    assert workspace.local_git(snapshot.root, "remote") == b""


def test_inventory_never_executes_configured_fsmonitor(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    workspace.local_git(tmp_path, "init", "--quiet")
    workspace.local_git(tmp_path, "add", "--", "input.txt")
    hook = tmp_path / "fsmonitor-hook"
    marker = tmp_path / "hook-executed"
    hook.write_text(
        f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)
    workspace.local_git(tmp_path, "config", "core.fsmonitor", str(hook))
    entries = workspace.inspect_workspace(plan)
    assert any(entry.relative_path == "input.txt" for entry in entries)
    assert not marker.exists()


def test_missing_empty_and_symlink_outputs_are_distinct(tmp_path: Path) -> None:
    plan, run = _capture(tmp_path)
    snapshot = workspace.capture_workspace(plan, run)
    assert workspace.capture_output(snapshot, "fix.patch", run) is None
    output = snapshot.producer / "fix.patch"
    output.symlink_to(tmp_path / "input.txt")
    with pytest.raises(ContractError):
        workspace.capture_output(snapshot, "fix.patch", run)
    output.unlink()
    output.write_bytes(b"")
    artifact = workspace.capture_output(snapshot, "fix.patch", run)
    assert artifact is not None
    assert artifact.size == 0
    assert artifact.sha256 == hashlib.sha256(b"").hexdigest()


def test_changed_check_resource_is_incomplete(tmp_path: Path) -> None:
    plan, run = _capture(tmp_path)
    (tmp_path / "checks").mkdir()
    (tmp_path / "checks" / "condition.txt").write_bytes(b"authoritative")
    snapshot = workspace.capture_workspace(plan, run)
    (snapshot.producer / "fix.patch").write_bytes(b"candidate")
    artifact = workspace.capture_output(snapshot, "fix.patch", run)
    assert artifact is not None
    root = workspace.prepare_check_workspace(snapshot, artifact, run, "one")
    assert workspace.verify_check_integrity(snapshot, artifact, root)
    (root / "checks" / "condition.txt").write_bytes(b"changed")
    assert not workspace.verify_check_integrity(snapshot, artifact, root)
    assert records.normalize_check(ProcessObservation(0), integrity_ok=False) == 2


@pytest.mark.parametrize(
    ("raw", "expected"), [(0, 0), (1, 1), (2, 2), (127, 2), (-9, 2), (None, 2)]
)
def test_raw_check_normalization(raw: int | None, expected: int) -> None:
    assert records.normalize_check(ProcessObservation(raw)) == expected
    assert records.normalize_check(ProcessObservation(raw, cleanup_confirmed=False)) == 2


def test_empty_checks_and_failure_plus_incomplete_outcomes() -> None:
    incomplete = CheckObservation("missing", "", ProcessObservation(127), 2, "", "", "missing")
    failed = replace(incomplete, name="failed", normalized=1, process=ProcessObservation(1))
    assert records.reduce_outcome(None, (), None) == Outcome.UNPROVEN
    assert records.reduce_outcome(None, (incomplete, failed), None) == Outcome.REJECTED
    assert records.reduce_outcome(None, (failed,), "cancelled") == Outcome.HALTED


@pytest.mark.parametrize(
    ("statuses", "has_output", "stop_reason", "expected", "limited"),
    [
        ((0,), True, None, Outcome.UNPROVEN, True),
        ((0, 0), True, None, Outcome.UNPROVEN, True),
        ((0,), False, None, Outcome.UNPROVEN, False),
        ((), True, None, Outcome.UNPROVEN, False),
        ((0, 2), True, None, Outcome.UNPROVEN, False),
        ((0, 1, 2), True, None, Outcome.REJECTED, False),
        ((1,), False, None, Outcome.REJECTED, False),
        ((0,), True, "cancelled", Outcome.HALTED, False),
        ((1,), True, "producer_failed", Outcome.HALTED, False),
    ],
)
def test_native_outcome_keeps_check_success_separate_from_isolation(
    tmp_path: Path,
    statuses: tuple[int, ...],
    has_output: bool,
    stop_reason: str | None,
    expected: Outcome,
    limited: bool,
) -> None:
    artifact = Artifact("output.txt", tmp_path / "output.txt", "digest", 1) if has_output else None
    checks = tuple(
        CheckObservation(str(index), "", ProcessObservation(status), status, "digest", "", "")
        for index, status in enumerate(statuses)
    )
    outcome = records.reduce_outcome(artifact, checks, stop_reason)
    assert outcome == expected
    result = RunResult("run", tmp_path, outcome, artifact, checks, stop_reason)
    assert records.native_assurance_limited(result) is limited


def test_passing_native_run_still_requires_a_retained_transcript(tmp_path: Path) -> None:
    store = records.AttemptStore.create(_plan(tmp_path))
    artifact = Artifact("output.txt", store.directory / "output.txt", "digest", 1)
    check = CheckObservation("shape", "", ProcessObservation(0), 0, "digest", "", "")
    result = RunResult(store.run_id, store.directory, Outcome.UNPROVEN, artifact, (check,))
    with pytest.raises(ContractError) as failure:
        store.finish(result)
    assert failure.value.code == "finalization_failure"
    assert isinstance(failure.value.__cause__, ContractError)
    assert failure.value.__cause__.code == "transcript_missing"
    assert json.loads(store.record_path.read_text(encoding="utf-8"))["complete"] is False


def test_both_streams_are_drained_and_spawn_failure_is_observed(tmp_path: Path) -> None:
    chunks: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    observation = process.supervise_process(
        ProcessRequest(
            (sys.executable, "-c", "import os; os.write(1,b'a'*200000); os.write(2,b'b'*200000)"),
            tmp_path,
            10,
        ),
        on_bytes=lambda stream, data: chunks[stream].extend(data),
    )
    assert observation.returncode == 0
    assert observation.cleanup_confirmed
    assert chunks == {"stdout": b"a" * 200000, "stderr": b"b" * 200000}
    missing = process.supervise_process(
        ProcessRequest((str(tmp_path / "no-executable"),), tmp_path, 1),
        on_bytes=lambda *args: None,
    )
    assert missing.returncode is None
    assert missing.error


def test_watchdog_kills_term_ignoring_child_with_bounded_cleanup(tmp_path: Path) -> None:
    started = time.monotonic()
    observation = process.supervise_process(
        ProcessRequest(
            (
                sys.executable,
                "-c",
                "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print('ready',flush=True); time.sleep(30)",
            ),
            tmp_path,
            0.2,
        ),
        on_bytes=lambda *args: None,
        limits=ContractLimits(cleanup_seconds=0.4),
    )
    assert observation.stop_reason == "timeout"
    assert observation.cleanup_confirmed
    assert observation.returncode == -signal.SIGKILL
    assert time.monotonic() - started < 2
    assert observation.signals == ("SIGTERM", "SIGKILL")


@pytest.mark.parametrize("delay", [0.15, 0.8, 3.0])
def test_natural_child_shutdown_is_not_an_operational_failure(tmp_path: Path, delay: float) -> None:
    chunks = bytearray()
    code = (
        "import subprocess,sys\n"
        "subprocess.Popen([sys.executable,'-c',"
        f"'import time; time.sleep({delay}); print(\"closed\",flush=True)'])\n"
    )
    observation = process.supervise_process(
        ProcessRequest((sys.executable, "-c", code), tmp_path, 10),
        on_bytes=lambda stream, data: chunks.extend(data),
    )
    assert observation.returncode == 0
    assert observation.stop_reason is None
    assert observation.cleanup_confirmed
    assert observation.signals == ()
    assert b"closed" in chunks


def test_truly_lingering_child_still_halts_within_cleanup_window(tmp_path: Path) -> None:
    started = time.monotonic()
    observation = process.supervise_process(
        ProcessRequest(
            (
                sys.executable,
                "-c",
                (
                    "import subprocess,sys; subprocess.Popen([sys.executable,'-c',"
                    "'import time; time.sleep(30)'])"
                ),
            ),
            tmp_path,
            10,
        ),
        on_bytes=lambda *args: None,
        limits=ContractLimits(cleanup_seconds=0.4),
    )
    assert observation.returncode == 0
    assert observation.stop_reason == "lingering_children"
    assert "SIGTERM" in observation.signals
    assert time.monotonic() - started < 2
    assert records.reduce_outcome(None, (), observation.stop_reason) == Outcome.HALTED


def _leave_running(code: str) -> tuple[str, ...]:
    """Start a program in a session of its own, which gets the output, and end."""
    start = f"subprocess.Popen([sys.executable,'-c',{code!r}],start_new_session=True)"
    return (sys.executable, "-c", f"import subprocess,sys; print({start}.pid)")


@pytest.mark.parametrize(
    "code", ["import time; time.sleep(30)", "while True: print('x' * 999, flush=True)"]
)
def test_a_program_that_left_the_group_with_the_output_is_named(tmp_path: Path, code: str) -> None:
    started = time.monotonic()
    first: list[bytes] = []
    observation = process.supervise_process(
        ProcessRequest(_leave_running(code), tmp_path, 20),
        on_bytes=lambda stream, data: first or first.extend(data.split(b"\n")),
        limits=ContractLimits(cleanup_seconds=3),
    )
    assert time.monotonic() - started < 15
    (left,) = observation.residual_group
    try:
        assert observation.stop_reason == "lingering_children"
        assert observation.returncode == 0 and observation.cleanup_confirmed
        assert observation.signals == ()
        assert "python" in str(left["name"]).lower()
        if "sleep" in code:
            assert left["pid"] == int(first[0])
            os.kill(left["pid"], 0)
        text, runs = process.describe_leftovers(observation, "check")
        assert runs and f"(process {left['pid']}). It still runs" in text
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(left["pid"], signal.SIGKILL)


def test_the_number_of_an_empty_group_is_never_used_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_killpg = os.killpg
    after: list[int] = []
    gone = False

    def killpg(pgid: int, selected: int) -> None:
        nonlocal gone
        if gone:
            after.append(selected)  # As if a new group had the number now.
            return
        try:
            real_killpg(pgid, selected)
        except ProcessLookupError:
            gone = True
            raise

    monkeypatch.setattr(process.os, "killpg", killpg)
    observation = process.supervise_process(
        ProcessRequest(_leave_running("import time; time.sleep(1)"), tmp_path, 20),
        on_bytes=lambda *args: None,
    )
    assert gone and after == []
    assert observation.stop_reason is None and observation.cleanup_confirmed


def test_a_new_process_with_the_number_proves_that_the_group_is_gone() -> None:
    with subprocess.Popen(("sleep", "30"), start_new_session=True) as new:
        try:
            assert process._group_exists(new.pid)
            assert not process._outlives_leader(new.pid)
        finally:
            new.kill()


def test_group_signal_permission_error_defers_to_observed_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # macOS reports EPERM while a group's members are exiting or orphaned zombies.
    real_killpg = os.killpg

    def killpg(pgid: int, selected: int) -> None:
        real_killpg(pgid, selected)
        if selected:
            raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(process.os, "killpg", killpg)
    observation = process.supervise_process(
        ProcessRequest(
            (
                sys.executable,
                "-c",
                "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print('ready',flush=True); time.sleep(30)",
            ),
            tmp_path,
            0.2,
        ),
        on_bytes=lambda *args: None,
        limits=ContractLimits(cleanup_seconds=0.4),
    )
    assert observation.stop_reason == "timeout"
    assert observation.signals == ("SIGTERM", "SIGKILL")
    assert observation.returncode == -signal.SIGKILL
    assert observation.cleanup_confirmed


_SLEEPER = "import time; print('ready',flush=True); time.sleep(30)"


@pytest.fixture
def default_sigint() -> Iterator[None]:
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def _assert_cancelled_and_reaped(observation: ProcessObservation) -> None:
    assert observation.cleanup_confirmed is True
    assert observation.returncode == -signal.SIGTERM
    assert observation.stop_reason == "cancelled"
    assert observation.signals == ("SIGTERM",)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_ctrl_c_inside_popen_poll_lock_still_confirms_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, default_sigint: None
) -> None:
    """Regression: a real SIGINT just after poll() takes its waitpid lock."""
    armed: list[bool] = []
    fired: list[bool] = []
    children: list[subprocess.Popen[bytes]] = []

    class InterruptingLock:
        def __init__(self, lock: Any) -> None:
            self._lock = lock

        def acquire(self, *args: Any, **kwargs: Any) -> bool:
            acquired = self._lock.acquire(*args, **kwargs)
            if acquired and armed and not fired:
                fired.append(True)
                # Delivered and handled before poll() reaches its try/finally.
                signal.raise_signal(signal.SIGINT)
            return acquired

        def release(self) -> None:
            self._lock.release()

        def locked(self) -> bool:
            return self._lock.locked()

        def __enter__(self) -> bool:
            return self.acquire()

        def __exit__(self, *exc: object) -> None:
            self.release()

    class InterruptingPopen(subprocess.Popen):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._waitpid_lock = InterruptingLock(self._waitpid_lock)
            children.append(self)

    def on_bytes(stream: str, data: bytes) -> None:
        if b"ready" in data:
            armed.append(True)

    monkeypatch.setattr(process.subprocess, "Popen", InterruptingPopen)
    observation = process.supervise_process(
        ProcessRequest((sys.executable, "-c", _SLEEPER), tmp_path, 10),
        on_bytes=on_bytes,
        limits=ContractLimits(cleanup_seconds=2),
    )
    assert fired, "the SIGINT was never injected"
    _assert_cancelled_and_reaped(observation)
    assert not children[0]._waitpid_lock.locked()


def _supervise_with_sigint_at(
    tmp_path: Path, target: tuple[str, int] | None
) -> tuple[list[tuple[str, int]], tuple[str, int] | None, ProcessObservation]:
    """Deliver one real SIGINT when ``target`` next executes after the child is ready."""
    poll_code = {subprocess.Popen.poll.__code__, subprocess.Popen._internal_poll.__code__}
    seen: list[tuple[str, int]] = []
    state: dict[str, Any] = {"armed": False, "fired": None}

    def local(frame: Any, event: str, arg: object) -> Any:
        if event == "line" and state["armed"] and state["fired"] is None:
            where = (frame.f_code.co_filename, frame.f_lineno)
            seen.append(where)
            # The fallback keeps every run bounded if the target is not reached.
            if where == target or len(seen) >= 400:
                state["fired"] = where
                signal.raise_signal(signal.SIGINT)
        return local

    def tracer(frame: Any, event: str, arg: object) -> Any:
        code = frame.f_code
        return local if code.co_filename == process.__file__ or code in poll_code else None

    def on_bytes(stream: str, data: bytes) -> None:
        state["armed"] = state["armed"] or b"ready" in data

    previous = sys.gettrace()
    sys.settrace(tracer)
    try:
        observation = process.supervise_process(
            ProcessRequest((sys.executable, "-c", _SLEEPER), tmp_path, 20),
            on_bytes=on_bytes,
            limits=ContractLimits(cleanup_seconds=2),
        )
    finally:
        sys.settrace(previous)
    return seen, state["fired"], observation


def test_ctrl_c_at_every_supervision_line_is_cooperative(
    tmp_path: Path, default_sigint: None
) -> None:
    """A real SIGINT at each executed loop/poll line, including the loop back-edge."""
    seen, _, observation = _supervise_with_sigint_at(tmp_path, None)
    _assert_cancelled_and_reaped(observation)
    targets = list(dict.fromkeys(seen))
    assert any(path == subprocess.__file__ for path, _ in targets)
    for target in targets:
        _, fired, observation = _supervise_with_sigint_at(tmp_path, target)
        assert fired == target
        _assert_cancelled_and_reaped(observation)


def test_ctrl_c_before_supervision_still_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, default_sigint: None
) -> None:
    def spawn_failure(*args: Any, **kwargs: Any) -> None:
        signal.raise_signal(signal.SIGINT)
        raise OSError("spawn failed")

    monkeypatch.setattr(process.subprocess, "Popen", spawn_failure)
    with pytest.raises(KeyboardInterrupt):
        process.supervise_process(
            ProcessRequest((sys.executable, "-c", "pass"), tmp_path, 10),
            on_bytes=lambda *args: None,
        )
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_callback_failure_still_reaps_the_child(tmp_path: Path) -> None:
    pids = []

    def fail(stream: str, data: bytes) -> None:
        raise OSError("transcript storage failed")

    with pytest.raises(OSError, match="transcript storage failed"):
        process.supervise_process(
            ProcessRequest(
                (sys.executable, "-c", "import time; print('ready',flush=True); time.sleep(30)"),
                tmp_path,
                10,
            ),
            on_bytes=fail,
            on_started=lambda pid, pgid: pids.append(pid),
        )
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)


def test_record_is_private_atomic_and_observed_not_claimed(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    store = records.AttemptStore.create(plan)
    store.update("execution", producer=ProcessObservation(7), observed_models=("gpt-6-astra",))
    data = json.loads(store.record_path.read_text())
    assert data["complete"] is False
    assert data["producer"]["returncode"] == 7
    assert data["observed_models"] == ["gpt-6-astra"]
    assert store.record_path.stat().st_mode & 0o777 == 0o600
    assert store.directory.stat().st_mode & 0o777 == 0o700
    assert "not protected" in data["provenance"]


def test_record_redacts_credentials_in_package_reference(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    plan = replace(
        plan,
        source=ContractSource(
            tmp_path,
            "test.contract.md",
            "https://user:private-token@github.com/org/repo?token=query-secret",
        ),
    )
    store = records.AttemptStore.create(plan)
    retained = store.record_path.read_text(encoding="utf-8")
    assert "private-token" not in retained
    assert "query-secret" not in retained
    assert json.loads(retained)["source"]["package"]["package_ref"]


def test_local_git_uses_trusted_lookup_and_preserves_loader_restoration_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supervisor, not request construction, restores child library paths."""
    requests = []
    monkeypatch.setattr(process, "get_git_executable", lambda: "/trusted/git")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/bundle/_internal")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/system/lib")
    monkeypatch.setenv("GIT_DIR", "/foreign/repository")

    def observe(request, **kwargs):
        requests.append(request)
        return ProcessObservation(0)

    monkeypatch.setattr(process, "supervise_process", observe)
    assert process.local_git(tmp_path, "status") == b""
    assert requests[0].argv[0] == "/trusted/git"
    assert requests[0].env["LD_LIBRARY_PATH"] == "/bundle/_internal"
    assert requests[0].env["LD_LIBRARY_PATH_ORIG"] == "/system/lib"
    assert "GIT_DIR" not in requests[0].env


def test_local_git_applies_only_process_scoped_native_path_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = []
    monkeypatch.setattr(process, "get_git_executable", lambda: "/trusted/git")
    monkeypatch.setattr(process, "git_long_paths_args", lambda: ["-c", "core.longpaths=true"])
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "http.extraheader")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "sensitive-fixture")
    monkeypatch.setenv("GIT_SSH_COMMAND", "untrusted-fixture")

    def observe(request, **kwargs):
        requests.append(request)
        return ProcessObservation(0)

    monkeypatch.setattr(process, "supervise_process", observe)
    process.local_git(tmp_path, "status")
    request = requests[0]
    assert request.argv[1:3] == ("-c", "core.longpaths=true")
    assert f"core.hooksPath={os.devnull}" in request.argv
    assert "core.fsmonitor=false" in request.argv
    assert "GIT_SSH_COMMAND" not in request.env
    assert "GIT_CONFIG_COUNT" not in request.env
    assert os.environ["GIT_CONFIG_VALUE_0"] == "sensitive-fixture"


def test_native_local_git_preserves_long_workspace_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    padding = 210 - len(str(tmp_path)) - 1
    assert 0 < padding <= 255
    root = tmp_path / ("w" * padding)
    assert len(str(root / ".git")) <= 220
    assert len(str(root / ".git/objects/ab" / ("c" * 38))) > 260
    root.mkdir(parents=True)
    (root / "input.txt").write_bytes(b"exact baseline\r\n")
    if os.name == "nt":
        native_supervise = process.supervise_process
        errors = bytearray()

        def observe(request, *, on_bytes, **kwargs):
            def capture(stream, chunk):
                if stream == "stderr":
                    errors.extend(chunk)
                on_bytes(stream, chunk)

            return native_supervise(request, on_bytes=capture, **kwargs)

        with monkeypatch.context() as flagless:
            flagless.setattr(process, "git_long_paths_args", list)
            flagless.setattr(process, "supervise_process", observe)
            with pytest.raises(ContractError, match="Local Git baseline operation failed"):
                process.local_git(root, "init", "--quiet", "--template=")
                process.local_git(root, "add", "--", "input.txt")
            assert b"filename too long" in bytes(errors).lower()

    process.local_git(root, "init", "--quiet", "--template=")
    process.local_git(root, "add", "--", "input.txt")
    process.local_git(root, "commit", "--quiet", "-m", "Long path baseline")
    assert process.local_git(root, "show", "HEAD:input.txt") == b"exact baseline\r\n"
    assert b"core.longpaths" not in (root / ".git/config").read_bytes()


def test_durable_atomic_writer_syncs_file_and_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced = []
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(os.fstat(fd).st_mode))
    atomic_write_text(tmp_path / "record.json", "{}\n", durable=True)
    assert len(synced) == 2
    assert (tmp_path / "record.json").read_bytes() == b"{}\n"


def test_post_replace_directory_sync_failure_cannot_leave_verified_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan(tmp_path)
    store = records.AttemptStore.create(plan)
    (store.directory / "transcript.log").write_text("observed\n", encoding="ascii")
    original_sync = os.fsync

    def fail_directory_sync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory sync failed after replacement")
        original_sync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory_sync)
    result = RunResult(store.run_id, store.directory, Outcome.COMPLETE, None, ())
    with pytest.raises(ContractError) as failure:
        store.finish(result)
    assert failure.value.code == "finalization_failure"
    visible = json.loads(store.record_path.read_text(encoding="utf-8"))
    assert visible["complete"] is False
    assert visible["phase"] == "finalization_failed"
    assert visible["result"]["outcome"]["name"] == "HALTED"
    assert visible["result"]["stop_reason"] == "finalization_failure"


def test_local_git_never_starts_auto_maintenance_or_gc(tmp_path: Path) -> None:
    """A captured .git is copied right after commit; background gc must not mutate it.

    Repository config forces synchronous auto-gc at a one-object threshold, so a
    commit would pack and prune loose objects if apmx did not disable it.
    """
    root = tmp_path / "repo"
    root.mkdir()
    process.local_git(root, "init", "--quiet")
    with (root / ".git" / "config").open("a", encoding="ascii") as config:
        config.write(
            "[gc]\n\tauto = 1\n\tautoPackLimit = 1\n\tautoDetach = false\n"
            "[maintenance]\n\tauto = true\n\tautoDetach = false\n"
        )
    for index in range(5):
        (root / f"file{index}.txt").write_text(f"content {index}\n", encoding="ascii")
        process.local_git(root, "add", "--all")
        process.local_git(root, "commit", "--quiet", "-m", f"commit {index}")
    assert process.local_git(root, "config", "--get", "maintenance.auto") == b"false\n"
    assert process.local_git(root, "config", "--get", "gc.auto") == b"0\n"
    objects = root / ".git" / "objects"
    assert not list((objects / "pack").glob("*.pack"))
    assert not (objects / "maintenance.lock").exists()
    assert len([p for p in objects.iterdir() if len(p.name) == 2]) >= 5
