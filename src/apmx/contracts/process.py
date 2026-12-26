"""Bounded POSIX process-group observation for native contract attempts."""

import contextlib
import math
import os
import selectors
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from pathlib import Path

from apmx.utils.git_env import get_git_executable, git_long_paths_args
from apmx.utils.subprocess_env import external_process_env

from .events import HEARTBEAT_SECONDS, EventEmitter
from .models import (
    ByteSink,
    ContractError,
    ContractLimits,
    ProcessObservation,
    ProcessRequest,
    StartedSink,
)

OUTPUT_HELD = "an unnamed program has the output"
# After the wait, a pipe that was read this often without an end isn't just a full buffer.
DRAIN_READS = 32


def post_exit_grace(cleanup_seconds: float) -> float:
    """Reserve the final third of the existing budget for forced descendant cleanup."""
    return cleanup_seconds * 2 / 3


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # POSIX EPERM proves existence, not termination or signal authority.
        return True
    return True


def _outlives_leader(pgid: int) -> bool:
    """Is the group of a leader that was already reaped still there?

    The system gives a group's number to a new process only when the group is empty. So a
    process with this number means that the group is gone and the number is someone else's.
    """
    try:
        os.kill(pgid, 0)
    except ProcessLookupError:
        return _group_exists(pgid)
    except PermissionError:
        pass
    return False


def _signal_group(pgid: int, selected: signal.Signals) -> None:
    # macOS reports EPERM for a group whose members are exiting or orphaned
    # zombies. Signalling is best effort; only _group_exists confirms cleanup.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, selected)


@contextlib.contextmanager
def _deferred_interrupts() -> Iterator[list[int]]:
    """Turn Ctrl+C into a cancellation request observed between safe points.

    An asynchronous KeyboardInterrupt can land inside ``Popen.poll()`` after it
    takes its private waitpid lock, leaving every later poll blind to the exit,
    or on the supervision loop's back-edge, outside the cancellation handler.
    """
    requests: list[int] = []
    if (
        threading.current_thread() is not threading.main_thread()
        or signal.getsignal(signal.SIGINT) is not signal.default_int_handler
    ):
        yield requests
        return
    previous = signal.signal(signal.SIGINT, lambda signum, frame: requests.append(signum))
    try:
        yield requests
    finally:
        signal.signal(signal.SIGINT, previous)


def _observe_group(pgid: int, timeout_seconds: float) -> tuple[dict[str, object], ...]:
    """Retain only owned-group identity/state/name, never argv or environment."""
    executable = shutil.which("ps")
    if executable is None:
        return ({"inspection": "ps unavailable"},)
    try:
        result = subprocess.run(
            (executable, "-g", str(pgid), "-o", "pid=,ppid=,pgid=,stat=,comm="),
            capture_output=True,
            check=False,
            timeout=timeout_seconds,
            env=external_process_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ({"inspection": "group inspection unavailable"},)
    if result.returncode not in (0, 1):
        return ({"inspection": "group inspection failed"},)
    identities: list[dict[str, object]] = []
    for line in result.stdout.decode("utf-8", errors="replace").splitlines()[:128]:
        columns = line.split(None, 4)
        if len(columns) == 5 and all(value.isdecimal() for value in columns[:3]):
            pid, ppid, group = (int(value) for value in columns[:3])
            if group == pgid:
                identities.append(
                    {
                        "pid": pid,
                        "ppid": ppid,
                        "pgid": group,
                        "state": columns[3],
                        "name": Path(columns[4]).name[:128],
                    }
                )
    return tuple(identities)


def _output_holders(descriptors: Iterable[int]) -> list[dict[str, object]]:
    """Name the programs at the other end of these pipes, as far as the system tells."""
    found: list[dict[str, object]] = []
    if sys.platform == "linux":
        wanted = {f"pipe:[{os.fstat(descriptor).st_ino}]" for descriptor in descriptors}
        for entry in Path("/proc").glob("[0-9]*"):
            if int(entry.name) == os.getpid():
                continue
            # Processes and their files may go away while they are looked at.
            with contextlib.suppress(OSError):
                for link in list((entry / "fd").iterdir()):
                    target = None
                    with contextlib.suppress(OSError):
                        target = os.readlink(link)
                    if target in wanted:
                        name = (entry / "comm").read_text(encoding="utf-8", errors="replace")
                        pid = int(entry.name)
                        found.append({"pid": pid, "pgid": os.getpgid(pid), "name": name.strip()})
                        break
    elif sys.platform == "darwin":
        try:
            listed = subprocess.run(
                (shutil.which("lsof") or "/usr/sbin/lsof", "-nPw", "+c0", "-F", "pgcfdn"),
                capture_output=True,
                check=False,
                timeout=5,
                env=external_process_env(),
            ).stdout.decode("utf-8", errors="replace")
        except (OSError, subprocess.TimeoutExpired):
            listed = ""
        numbers = {str(descriptor) for descriptor in descriptors}
        others: list[tuple[str, dict[str, object]]] = []
        ends: set[str] = set()
        process: dict[str, object] = {}
        descriptor = ""
        for line in listed.splitlines():
            kind, value = line[:1], line[1:]
            if kind == "p":
                process = {"pid": int(value)}
            elif kind == "g":
                process["pgid"] = int(value)
            elif kind == "c":
                process["name"] = value[:128]
            elif kind == "f":
                descriptor = value
            elif kind == "d" and process["pid"] != os.getpid():
                others.append((value, process))
            elif kind == "n" and process["pid"] == os.getpid() and descriptor in numbers:
                ends.add(value.removeprefix("->"))
        for device, process in others:
            if device in ends and process not in found:
                found.append(process)
    return found[:128] or [{"inspection": OUTPUT_HELD}]


def describe_leftovers(observation: ProcessObservation, starter: str) -> tuple[str, bool]:
    """Say what the starter left running, and whether it still runs."""
    inside, outside = [], []
    for item in observation.residual_group:
        left = item.get("pgid", observation.pgid) != observation.pgid
        (outside if left or item.get("inspection") == OUTPUT_HELD else inside).append(item)
    items = outside or inside
    names = [f"{item['name']} (process {item['pid']})" for item in items if "pid" in item]
    # A program chooses its own name.
    names = ["".join(c if c.isprintable() else "?" for c in name) for name in names]
    many = len(names) > 1
    text = f"The {starter} ended but left {'programs' if many else 'a program'} running"
    text += f": {', '.join(names)}. " if names else ". "
    if outside:
        return text + f"{'They' if many else 'It'} still had the {starter}'s output open.", True
    if observation.cleanup_confirmed:
        return text + f"APMX stopped {'them' if many else 'it'}.", False
    return text + f"{'They' if many else 'It'} may still run.", True


def left_running(observation: ProcessObservation, starter: str) -> str:
    """What an error message has to add when a leftover is the reason."""
    if observation.stop_reason != "lingering_children":
        return ""
    return f" {describe_leftovers(observation, starter)[0]}"


def supervise_process(
    request: ProcessRequest,
    *,
    on_bytes: ByteSink,
    on_started: StartedSink | None = None,
    events: EventEmitter | None = None,
    limits: ContractLimits | None = None,
) -> ProcessObservation:
    """Drain both pipes while bounding deadlines and original-group cleanup.

    This cannot contain descendants that leave the original process group. If one keeps
    the output open, it counts as a leftover too, but it is only named, never signalled.
    Callback failures propagate only after bounded cleanup has been attempted.
    """
    limits = limits or ContractLimits()
    started = time.monotonic()
    if os.name == "nt":
        from .process_windows import supervise_process as supervise_windows

        return supervise_windows(
            request, on_bytes=on_bytes, on_started=on_started, events=events, limits=limits
        )
    if os.name != "posix":
        return ProcessObservation(None, error="Unsupported process execution platform.")
    with _deferred_interrupts() as interrupts:
        observation = _supervise_posix(
            request,
            on_bytes=on_bytes,
            on_started=on_started,
            events=events,
            limits=limits,
            started=started,
            interrupts=interrupts,
        )
    if interrupts and observation.stop_reason != "cancelled":
        # No managed process consumed the request; keep Ctrl+C's usual propagation.
        raise KeyboardInterrupt
    return observation


def _supervise_posix(
    request: ProcessRequest,
    *,
    on_bytes: ByteSink,
    on_started: StartedSink | None,
    events: EventEmitter | None,
    limits: ContractLimits,
    started: float,
    interrupts: list[int],
) -> ProcessObservation:
    from .native_logs import NativeLogStream

    native_logs = NativeLogStream(request.log_directory, events)
    if request.timeout_seconds <= 0:
        return ProcessObservation(None, stop_reason="timeout")
    try:
        child = subprocess.Popen(
            request.argv,
            cwd=request.cwd,
            env=external_process_env(request.env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return ProcessObservation(None, error=f"Could not start the selected process: {exc}")
    pgid = child.pid
    stop_reason = None
    stop_started: float | None = None
    sent: list[str] = []
    cleanup_confirmed = False
    next_heartbeat = started + HEARTBEAT_SECONDS
    leader_exited_at: float | None = None
    residual_group: tuple[dict[str, object], ...] = ()
    selector = selectors.DefaultSelector()
    group_gone = False
    late_reads = 0

    def group_left() -> bool:
        """Once the group is gone, its number may be someone else's: never use it again."""
        nonlocal group_gone
        if child.returncode is not None and not group_gone:
            group_gone = not _outlives_leader(pgid)
        return not group_gone

    def send(selected: signal.Signals) -> None:
        if group_left():
            _signal_group(pgid, selected)
            sent.append(selected.name)

    def output_held() -> bool:
        """With the group gone, does someone still have the output?

        Then a pipe is open and either empty or endless.
        """
        nonlocal late_reads
        if not selector.get_map():
            return False
        late_reads += 1
        return late_reads > DRAIN_READS or not selector.select(timeout=0)

    def cancel() -> None:
        nonlocal stop_reason, stop_started
        stop_reason = "cancelled"
        if stop_started is None:
            stop_started = time.monotonic()
            if events is not None:
                events.emit("stop_requested", reason=stop_reason)
            send(signal.SIGTERM)

    try:
        for stream, pipe in (("stdout", child.stdout), ("stderr", child.stderr)):
            if pipe is None:
                raise ContractError(
                    "Managed child pipe was not created.", code="process_pipe_failed"
                )
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_READ, stream)
        if on_started is not None:
            on_started(child.pid, pgid)
        if events is not None:
            events.emit("process_started", pid=child.pid, pgid=pgid)
        while True:
            try:
                if interrupts and stop_reason != "cancelled":
                    cancel()
                now = time.monotonic()
                native_logs.poll()
                returncode = child.poll()
                group_alive = group_left()
                if returncode is not None and leader_exited_at is None:
                    leader_exited_at = now
                waited = leader_exited_at is not None and (
                    now - leader_exited_at >= post_exit_grace(limits.cleanup_seconds)
                )
                held = waited and not group_alive and output_held()
                if now >= next_heartbeat and returncode is None and stop_started is None:
                    if events is not None:
                        events.emit("heartbeat", pid=child.pid)
                    next_heartbeat = now + HEARTBEAT_SECONDS
                if returncode is not None and not group_alive and not selector.get_map():
                    cleanup_confirmed = True
                    break
                if held:
                    # Nothing of ours is left to stop.
                    stop_reason = stop_reason or "lingering_children"
                    residual_group += tuple(_output_holders(list(selector.get_map())))
                    cleanup_confirmed = True
                    break
                if stop_started is None:
                    if now - started >= request.timeout_seconds:
                        stop_reason = "timeout"
                    elif waited and group_alive:
                        stop_reason = "lingering_children"
                    if stop_reason is not None:
                        stop_started = (
                            leader_exited_at if stop_reason == "lingering_children" else now
                        )
                        if stop_reason == "lingering_children":
                            residual_group = _observe_group(
                                pgid, min(0.5, limits.cleanup_seconds / 4)
                            )
                        if events is not None:
                            events.emit("stop_requested", reason=stop_reason)
                        send(signal.SIGTERM)
                if stop_started is not None:
                    elapsed = now - stop_started
                    grace = (
                        post_exit_grace(limits.cleanup_seconds)
                        if stop_reason == "lingering_children"
                        else 0
                    )
                    kill_after = grace + (limits.cleanup_seconds - grace) / 2
                    if elapsed >= kill_after and "SIGKILL" not in sent:
                        send(signal.SIGKILL)
                    if elapsed >= limits.cleanup_seconds:
                        child.poll()
                        cleanup_confirmed = child.returncode is not None and not group_left()
                        break
                for key, _ in selector.select(timeout=0.05):
                    try:
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        continue
                    if chunk:
                        on_bytes(key.data, chunk)
                    else:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
            except KeyboardInterrupt:
                # Raised by a callback, or by Ctrl+C when it could not be deferred.
                cancel()
    finally:
        # An exception in a drain/record callback must not strand a child.
        if not cleanup_confirmed:
            if group_left():
                _signal_group(pgid, signal.SIGKILL)
            remainder = (
                limits.cleanup_seconds
                if stop_started is None
                else max(0, limits.cleanup_seconds - (time.monotonic() - stop_started))
            )
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=remainder)
        selector.close()
        for pipe in (child.stdout, child.stderr):
            if pipe is not None:
                pipe.close()
    if interrupts and stop_reason != "cancelled":
        # Ctrl+C arrived after the last loop check; the observed cleanup still stands.
        stop_reason = "cancelled"
        stop_started = time.monotonic()
        if events is not None:
            events.emit("stop_requested", reason=stop_reason)
    native_logs.finish()
    if events is not None and stop_started is not None:
        events.emit("stop_observed", confirmed=cleanup_confirmed, reason=stop_reason)
    return ProcessObservation(
        child.returncode,
        pid=child.pid,
        pgid=pgid,
        elapsed_seconds=time.monotonic() - started,
        stop_reason=stop_reason,
        cleanup_confirmed=cleanup_confirmed,
        signals=tuple(sent),
        residual_group=residual_group,
    )


def local_git(
    root: Path,
    *arguments: str,
    accepted_codes: tuple[int, ...] = (0,),
    timeout_seconds: float = math.inf,
) -> bytes:
    """Run a local Git operation without inherited hooks or Git overrides."""
    try:
        executable = get_git_executable()
    except FileNotFoundError as exc:
        raise ContractError(
            "Git is required for captured assessment workspaces.", code="git_missing"
        ) from exc
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
    )
    output = bytearray()
    errors = bytearray()

    def receive(stream: str, chunk: bytes) -> None:
        (output if stream == "stdout" else errors).extend(chunk)

    observation = supervise_process(
        ProcessRequest(
            (
                executable,
                *git_long_paths_args(),
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.fsmonitor=false",
                # Commits would otherwise start detached auto-maintenance/gc that
                # mutates .git (e.g. objects/maintenance.lock) while it is copied,
                # and that outlives this supervised process group.
                "-c",
                "maintenance.auto=false",
                "-c",
                "gc.auto=0",
                "-c",
                "user.name=APM captured baseline",
                "-c",
                "user.email=apm-local@invalid",
                *arguments,
            ),
            root,
            timeout_seconds,
            env,
        ),
        on_bytes=receive,
    )
    if (
        observation.returncode not in accepted_codes
        or observation.stop_reason
        or not observation.cleanup_confirmed
    ):
        raise ContractError(
            "Local Git baseline operation failed. Check Git and the project files."
            + left_running(observation, "Git command"),
            code="baseline_git_failed",
        )
    return bytes(output)
