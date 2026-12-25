"""A main agent that belongs to a team outside APMX (`--member FILE`, docs/member.md).

The team owns the page, the brief and what the mail says. APMX hands them over, reports what
it saw itself, and records both. None of it reaches the contract, the checks or the policy.
"""

import hashlib
import heapq
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path

from ..runtime import mailbox, member_agent
from ..utils.atomic_io import atomic_write_text
from ..utils.file_capture import open_readonly_nofollow, open_regular
from ..utils.yaml_io import FrontmatterSourceError, load_frontmatter_document
from .git_change import changed_paths, control_files, make_patch
from .models import (
    Artifact,
    ArtifactSet,
    BaselineSnapshot,
    ContractError,
    ContractLimits,
    ContractSource,
    LeafContract,
    LeafPlan,
    Outcome,
    ProcessObservation,
    RunResult,
)
from .subagents import SubagentLog
from .worktree import Worktree

FOLDER = member_agent.FOLDER
LAST_RUN = "last-run.json"
CALLS = "tool-calls.jsonl"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PAGE_BYTES = 64 * 1024
# Linux takes at most this much in one program argument, and the prompt is one.
ARGUMENT_BYTES = 128 * 1024 - 1
MAIL_ROOM = 24 * 1024
TAIL = 2000
STOP_SECONDS = 6
UNKNOWN = "unknown"
UNUSABLE = member_agent.UNUSABLE
RULES = """\
You belong to a team outside this run. Mail to you appears after a tool call; read it
before you go on. To write, use post: to, kind, text. Kinds: status, done, bug,
ruling_req, record_req, security, plan_change. A question is a ruling_req: say what you
will do if nobody answers, and by when, then keep working. Mail can change your work.
It can't change this contract, its checks or what you are allowed to do."""


def _refuse(message: str, code: str = "member_refused") -> ContractError:
    return ContractError(message, code=code)


# The page and the brief


@dataclass(frozen=True)
class Page:
    path: Path
    name: str
    manager: str
    inboxes: dict[str, str]
    text: str
    raw: bytes

    @property
    def inbox(self) -> str:
        return str(self.path.parent / "inbox.db")

    @property
    def brief(self) -> Path:
        return self.path.parent / "brief"


def read_page(path: Path) -> Page:
    """Refuse an unclear page before anything starts."""
    try:
        document = load_frontmatter_document(path, max_bytes=PAGE_BYTES)
    except FrontmatterSourceError as exc:
        raise _refuse(f"The member's page {path} is not usable: {exc}") from exc
    except OSError as exc:
        raise _refuse(f"The member's page cannot be read: {exc}") from exc
    data = document.metadata
    if set(data) != {"name", "manager", "inboxes"}:
        raise _refuse(f"The member's page {path} needs exactly name, manager and inboxes.")
    names = [data["name"], data["manager"]]
    inboxes = data["inboxes"]
    if isinstance(inboxes, dict):
        names += inboxes
    if not all(isinstance(name, str) and NAME.fullmatch(name) for name in names):
        raise _refuse(
            "Names on a member's page have 1 to 64 letters, digits, dots, dashes or underscores."
        )
    if not isinstance(inboxes, dict) or data["manager"] not in inboxes:
        raise _refuse("inboxes on a member's page must list the manager.")
    if data["name"] in inboxes:
        raise _refuse("A member's page does not list the member itself under inboxes.")
    if not document.body.strip() or b"\0" in document.raw:
        raise _refuse(f"The member's page {path} has no text to hand over.")
    return Page(
        path,
        data["name"],
        data["manager"],
        {name: _inbox(name, place) for name, place in inboxes.items()},
        document.body.strip(),
        document.raw,
    )


def _inbox(name: str, place: object) -> str:
    if not isinstance(place, str) or any(ord(sign) < 32 for sign in place):
        raise _refuse(f"The inbox of {name} is not a path.")
    path = Path(place).expanduser() if place.startswith("~/") else Path(place)
    if not path.is_absolute() or not path.parent.is_dir():
        raise _refuse(f"The inbox of {name} needs a full path in a folder that exists: {place}")
    return str(path)


def _files(root: Path, inside: str = "") -> Iterator[tuple[str, Path]]:
    """Every file of the brief in a fixed order. Links could lead anywhere, so they are refused."""
    if not inside and not root.is_symlink() and not root.exists():
        return
    if root.is_symlink() or not root.is_dir():
        raise _refuse(f"The brief must be a real folder: {root}")
    with os.scandir(root) as found:
        entries = sorted(found, key=lambda entry: entry.name)
    for entry in entries:
        name = f"{inside}{entry.name}"
        if entry.is_dir(follow_symlinks=False):
            yield from _files(Path(entry.path), f"{name}/")
        elif entry.is_file(follow_symlinks=False):
            yield name, Path(entry.path)
        else:
            raise _refuse(f"The brief may hold only files and folders, not {name}")


def _in_prompt(name: str) -> bool:
    return "/" not in name and name.endswith(".md")


def _brief_text(name: str, path: Path) -> str:
    try:
        with os.fdopen(open_readonly_nofollow(path), "rb") as source:
            text = source.read().decode("utf-8")
        if "\0" in text:
            raise ValueError("it holds a zero byte")
    except (OSError, ValueError) as exc:
        raise _refuse(f"The brief's {name} is not readable text: {exc}") from exc
    return text


def _copy(source: Path, target: Path) -> str:
    """Copy one file as it is and return the SHA-256 of what was copied."""
    digest = hashlib.sha256()
    target.parent.mkdir(parents=True, exist_ok=True)
    with (
        os.fdopen(open_readonly_nofollow(source), "rb") as reading,
        target.open("xb") as writing,
    ):
        while chunk := reading.read(1024 * 1024):
            digest.update(chunk)
            writing.write(chunk)
    return digest.hexdigest()


# Processes of an earlier run


def _born(pid: int) -> str | None:
    """When this process started, as the system tells it: a number alone may be reused."""
    if Path("/proc/self/stat").exists():
        try:
            fields = Path(f"/proc/{pid}/stat").read_text("utf-8", "replace").rpartition(")")[2]
            boot = Path("/proc/sys/kernel/random/boot_id").read_text("ascii").strip()
        except (FileNotFoundError, ProcessLookupError):
            return None
        return f"{boot} {fields.split()[19]}"
    try:
        found = subprocess.run(
            ("ps", "-o", "lstart=", "-p", str(pid)),
            capture_output=True,
            env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C", "TZ": "UTC0"},
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _refuse(f"The agent's process could not be looked up: {exc}") from exc
    return " ".join(found.stdout.decode("ascii", "replace").split()) or None


def _living(pgid: int) -> list[int]:
    from . import process

    found = process._observe_group(pgid, 5)
    if any("pid" not in item for item in found):
        raise _refuse("The processes of the last run could not be looked up. Is ps installed?")
    return [item["pid"] for item in found if not str(item["state"]).startswith("Z")]


def _wait_gone(pgid: int, seconds: float) -> list[int]:
    end = time.monotonic() + seconds
    while (left := _living(pgid)) and time.monotonic() < end:
        time.sleep(0.1)
    return left


def _in_session(pids: list[int], session: object) -> bool:
    """Copilot's launcher may die before Copilot itself, whose arguments name the session.

    One such process proves the whole group: its number stays taken while anyone is in it.
    """
    if not session or not pids:
        return False
    found = subprocess.run(
        ("ps", "-ww", "-o", "args=", "-p", ",".join(map(str, pids))),
        capture_output=True,
        timeout=5,
        check=False,
    )
    return str(session).encode() in found.stdout


def stop_leftover(record: Path) -> int | None:
    """Stop the agent of a run that died, if it still works. Never stop anything else."""
    from . import process

    if not record.exists() and not record.is_symlink():
        return None
    try:
        with os.fdopen(open_readonly_nofollow(record), "rb") as source:
            last = json.loads(source.read())
            agent = last["agent"]
        if agent is None:
            return None
        pid, started = agent["pid"], agent["started"]
        if type(pid) is not int or pid <= 1 or pid == os.getpgrp() or not isinstance(started, str):
            raise ValueError("no such agent")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _refuse(
            f"{record} is not readable. It says where this member's work began. Restore it, or "
            "start new work with a new member's folder and a new worktree."
        ) from exc
    now = _born(pid)
    if now is not None and started == UNKNOWN:
        raise _refuse(
            f"Process {pid} may be the agent of this member's last run, but that can't be proved. "
            f'If it is, stop it. If not, write null for "agent" in {record}.'
        )
    if now is not None and now != started:
        return None  # The number belongs to a new process, so the old group is gone.
    if now is None:
        # The agent has ended. What it had started should end by itself.
        if not (left := _wait_gone(pid, 3)):
            return None
        if not _in_session(left, last.get("session")):
            raise _refuse(
                f"Processes {', '.join(map(str, left))} seem to be left from the last run of this "
                "member, but that can't be proved. Stop them, then start again."
            )
    for selected, seconds in ((signal.SIGTERM, STOP_SECONDS), (signal.SIGKILL, 3)):
        if not _living(pid):
            return pid
        process._signal_group(pid, selected)
        if not _wait_gone(pid, seconds):
            return pid
    raise _refuse(f"The agent of the last run (process {pid}) could not be stopped.")


# The member


class Member:
    """One `apmx` run as a member: the page, the worktree, the locks and the reports.

    The agent's shell can write its worktree, Copilot's folder and the shared temporary folder.
    So everything APMX relies on lies in the member's folder: `base`, with the run folders in
    it, and `tmp`, where packages are unpacked.
    """

    def __init__(self, page: Page, factory: str, warn: Callable[[str], None]) -> None:
        self.page, self.factory, self.warn = page, factory, warn
        self.sender = f"apmx:{page.name}"
        self.briefs = {
            name: _brief_text(name, path) if _in_prompt(name) else None
            for name, path in _files(page.brief)
        }
        self.brief: dict | None = None
        self.kept_brief = page.brief
        self.stopped: int | None = None
        self.receipt: Path | None = None
        self.rejected_last = False
        self.reason: str | None = None
        self.unheard = self.attempts = 0
        self.findings: dict[str, str] = {}
        self.commit = self.left = ""
        self.again = self.base_moved = False
        self.folder = page.path.parent.resolve()
        self.base, self.temporary = self.folder / "base", self.folder / "tmp"
        self.environment = dict(os.environ)
        self.root = root = Path.cwd().resolve()
        if self.folder.is_relative_to(root):
            raise _refuse(f"The member's folder must lie outside the worktree: {self.folder}")
        self._locks: list[int] = []
        try:
            self._lock(self.folder, "as this member. Each member needs its own folder")
            self._lock(root, "in this worktree. Each member needs its own")
            for place in {page.inbox, *page.inboxes.values()}:
                mailbox.connect(place).close()
            self.stopped = stop_leftover(self.folder / LAST_RUN)
            self.last = self._last_run()
            shutil.rmtree(self.temporary, ignore_errors=True)
            self.temporary.mkdir(mode=0o700)
            last = self.last.get("work")
            self.work, self.returned = Worktree.enter(root, page.name, last, self.scratch)
            self.base_moved = self.returned and last["base"] != self.work.base
            self._prepare()
        except UNUSABLE as exc:
            self._unlock()
            raise _refuse(f"The member's folder or an inbox cannot be used: {exc}") from exc
        except BaseException:
            self._unlock()
            raise

    @property
    def scratch(self) -> Path:
        """APMX's own Git folder for the worktree's files."""
        return self.temporary / "git"

    def _last_run(self) -> dict:
        path = self.folder / LAST_RUN
        return json.loads(path.read_bytes()) if path.exists() else {}

    def _prepare(self) -> None:
        """From here on APMX works in its copy of the base and with its own temporary folder."""
        self.work.place_base(self.base)
        (self.base / ".apm/runs").mkdir(parents=True, exist_ok=True)
        os.environ["TMPDIR"] = tempfile.tempdir = str(self.temporary)
        os.chdir(self.base)

    def _unlock(self) -> None:
        while self._locks:
            os.close(self._locks.pop())

    def release(self) -> None:
        """Leave everything as this run found it, so that another one can start in this process."""
        os.chdir(self.root)
        os.environ.clear()
        os.environ.update(self.environment)
        tempfile.tempdir = None
        shutil.rmtree(self.temporary, ignore_errors=True)
        self._unlock()

    def _lock(self, folder: Path, what: str) -> None:
        """The system frees this lock when APMX ends, however it ends. No file can go stale."""
        import fcntl

        handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        self._locks.append(handle)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise _refuse(
                f"Another apmx run is working {what}: {folder}", code="member_running"
            ) from exc

    def inside(self, selection: str | None) -> str | None:
        """A full path into the worktree would read what the agent can write."""
        path = Path(selection or "").expanduser()
        if path.is_absolute() and path.resolve().is_relative_to(self.root):
            raise _refuse(
                "Give the factory's path relative to the worktree. APMX reads it from the base commit."
            )
        return selection

    def local_factory(self, root: Path, limits: ContractLimits) -> ContractSource | None:
        """A factory in a folder of the repository works on the whole repository."""
        from ..install.contract_source_validation import source_hash

        if root == self.base:
            return None
        if not root.is_relative_to(self.base):
            raise _refuse("A member's factory lies in its repository, or comes with --from.")
        return ContractSource(root, ".", package_hash=source_hash(root, limits), imports_root=root)

    def admit(self, contracts: tuple[LeafContract, ...]) -> None:
        if len(contracts) != 1 or len(contracts[0].outputs) != 1:
            raise _refuse("A member works on one contract, which produces one patch.")
        if not contracts[0].output_label.endswith((".diff", ".patch")):
            raise _refuse(
                "A member's contract produces one patch, such as `produces: changes.diff`, not "
                f"{contracts[0].output_label}."
            )

    def conversation(self, contract: str) -> tuple[str, bool]:
        """The agent's session about this contract, if Copilot still has it. Else a new one.

        Copilot gives a resumed session the rights its record lists. Our launches ask nobody, so
        a record that grants anything is not genuine.
        """
        session = self.last.get("session")
        if session and self.returned and self.last.get("contract") == contract:
            place = self.folder / "copilot/session-state" / session
            if not (place.is_symlink() or place.parent.is_symlink()):
                with suppress(OSError), open_regular(place / "events.jsonl") as source:
                    if _usable(source):
                        return session, True
        return str(uuid.uuid4()), False

    def signature(self, result: RunResult) -> tuple[str, str]:
        """The files and why they were not accepted. The same pair again means no progress."""
        reasons = "\n".join(check.reason for check in result.checks if check.normalized != 0)
        return self.left, re.sub(r"[0-9a-f]{12,}", "", reasons)  # commits differ, files don't

    def report(self, kind: str, text: str, *, seconds: float = 10) -> None:
        """Tell the manager a fact that APMX saw. A failure is shown and never stops the run."""
        manager = self.page.manager
        try:
            with closing(mailbox.connect(self.page.inboxes[manager], seconds=seconds)) as db:
                mailbox.send(db, self.sender, manager, kind, text, ref=self.page.name)
        except UNUSABLE as exc:
            self.warn(f"APMX could not report to {manager}: {exc}")

    def rejected(self, result: RunResult, *, again: bool) -> None:
        self.findings = {
            check.name: _output(result.run_directory, check.name) or check.reason
            for check in result.checks
            if check.normalized != 0
        }
        lines = [f"attempt rejected. failed checks: {', '.join(self.findings)}"]
        for name, text in self.findings.items():
            lines.append(f"end of the output of {name}: {text[-TAIL:]}")
        if again:
            lines.append("the same agent goes on in the same worktree")
        else:
            code = int(Outcome.REJECTED)
            lines.append(f"no other attempt follows; the run ends with exit code {code}")
            lines += self._never_heard()
        lines.append(f"run folder: {result.run_directory}")
        self.report("status", "\n".join(lines))
        self.rejected_last = not again

    def _never_heard(self) -> list[str]:
        try:
            with closing(mailbox.connect(self.page.inbox)) as db:
                count = sum(1 for _ in mailbox.waiting(db, self.page.name))
        except UNUSABLE as exc:
            count = f"unknown ({exc})"
        lines = [f"messages that never reached the member: {count}"]
        if self.unheard:
            lines.append(
                f"in {self.unheard} attempt(s) Copilot was not seen to run all of APMX's hooks, "
                "so mail may have come late or not at all"
            )
        return lines

    def leave(self, error: BaseException | None, result: object) -> None:
        """The last report. Called once, however the run ended."""
        if self.again:
            return
        try:
            code = getattr(error, "exit_code", 1 if error else 0)
            if code == 0 and self.receipt is not None:
                outputs = self.receipt.parent / "outputs"
                files = sum(1 for path in outputs.rglob("*") if path.is_file())
                lines = [f"done. receipt: {self.receipt}", f"files: {files}"]
                lines.append(
                    f"commit: {self.commit} on branch {self.work.branch}, base {self.work.base}"
                )
                self.report("done", "\n".join([*lines, *self._never_heard()]))
            elif code != int(Outcome.REJECTED) or not self.rejected_last:
                # A refusal is handled before the exit, which then carries it as its context.
                cause = error.__context__ if isinstance(error, _exits()) else error
                reason = self.reason or getattr(result, "stop_reason", None)
                if not reason:
                    reason = str(cause or "") or (type(cause).__name__ if cause else UNKNOWN)
                lines = [f"stopped. reason: {reason}", f"exit code: {code}"]
                self.report("bug", "\n".join([*lines, *self._never_heard()]))
        finally:
            self.release()


def _exits() -> tuple[type[BaseException], ...]:
    from click.exceptions import Exit

    return (Exit, SystemExit)


def _usable(record: Iterable[bytes]) -> bool:
    """Has the session its task, and no rights beyond those of its launch?"""
    asked, harmless = False, {"reset", "urlsRevoked", "removedApprovals", "denials"}
    for line in record:
        try:
            event = json.loads(line)
        except ValueError:
            continue  # cut off by a crash
        except RecursionError:
            return False
        kind = event.get("type") if isinstance(event, dict) else None
        asked |= kind == "user.message"
        if kind == "session.permission_grants_recorded":
            data = event.get("data")
            if not isinstance(data, dict) or not data.keys() <= harmless:
                return False
    return asked


def _output(run_directory: Path, check: str) -> str:
    """What one check printed, from APMX's transcript."""
    with suppress(OSError):
        lines = (run_directory / "transcript.log").read_text("utf-8", "replace").splitlines()
        return "\n".join(line for line in lines if line.startswith(f"  Check {check} "))
    return ""


def _empty_folder(workspace: Path) -> Path:
    """The agent may have put anything in this place, even a link to somewhere else."""
    for path in (workspace / ".apm", workspace / FOLDER):
        if path.is_symlink() or path.is_file():
            path.unlink()
    if (workspace / FOLDER).exists():
        shutil.rmtree(workspace / FOLDER)
    (workspace / FOLDER).mkdir(parents=True)
    (workspace / FOLDER / ".gitignore").write_text("*\n", "ascii")
    return workspace / FOLDER


def join(location: str, *, harness: str, factory: str, warn: Callable[[str], None]) -> Member:
    """Read the page and take the member's place, or say why not before an agent starts."""
    if os.name == "nt":
        raise _refuse("--member works on macOS and Linux only, not on Windows yet.")
    if harness != "copilot":
        raise _refuse(f"--member works with Copilot only: {harness} gets no mail while it works.")
    path = Path(location).expanduser().absolute()
    return Member(read_page(path), factory, warn)


# One attempt


class Seat:
    """The member in one attempt: its files, prompt and tools, and what APMX saw of its mail."""

    def __init__(
        self, member: Member, plan: LeafPlan, snapshot: BaselineSnapshot, directory: Path
    ) -> None:
        self.member, self.page, self.plan, self.snapshot = member, member.page, plan, snapshot
        self.run, self.state = directory, directory / "member"
        member.attempts += 1
        self.session, self.goes_on = member.conversation(plan.contract.source_digest)
        self.follows = self.goes_on and member.attempts > 1
        self.at_start = {"in": 0, "out": 0}
        self.state.mkdir(mode=0o700)
        self.files = _empty_folder(snapshot.producer)
        page = self.page
        self.mail = member_agent.Mail(
            page.name,
            self.session,
            page.inbox,
            page.inboxes,
            snapshot.producer,
            self.state / "mail.jsonl",
            self.state / CALLS,
        )
        (self.state / CALLS).touch(0o600)

        def hook(name: str, seconds: int) -> list[dict]:
            return [{"type": "http", "url": self.mail.url(name), "timeoutSec": seconds}]

        # The end hook answers in time by itself. Copilot's timers can't hold more than 24 days.
        self.hooks = {
            "postToolUse": hook("tool", 60),
            "postToolUseFailure": hook("failed", 60),
            "agentStop": hook("end", 2_000_000),
        }
        self.servers = {
            member_agent.SERVER: {
                "type": "http",
                "url": self.mail.url("mcp"),
                "tools": [member_agent.TOOL],
            }
        }
        try:
            for name, text in member.findings.items():
                (self.files / "checks").mkdir(exist_ok=True)
                (self.files / f"checks/{name}.txt").write_text(text + "\n", "utf-8")
            for entry in snapshot.files:
                if entry.relative_path.startswith("_apmx_context/"):
                    _copy(snapshot.root / entry.relative_path, self.files / entry.relative_path)
            for folder in (self.state, self.files):
                (folder / "member.md").write_bytes(self.page.raw)
            if member.brief is None:
                self._keep_brief()
            if member.brief["files"]:
                shutil.copytree(member.kept_brief, self.files / "brief")
            self._place_mail()
        except UNUSABLE as exc:
            raise _refuse(f"The member's files could not be prepared: {exc}") from exc

    def _keep_brief(self) -> None:
        """Copy the brief once: later attempts get the same, whatever the team changes."""
        member, prompt, count = self.member, {}, 0
        kept, listing = self.state / "brief", self.state / "brief.sha256"
        with listing.open("w", encoding="utf-8", errors="backslashreplace") as target:
            for name, path in _files(member.page.brief):
                digest = _copy(path, kept / name)
                target.write(f"{digest}  {name}\n")
                count += 1
                if _in_prompt(name):
                    member.briefs[name] = _brief_text(name, kept / name)
                    prompt[name] = digest
        digest = hashlib.sha256(listing.read_bytes()).hexdigest()
        member.brief = {"files": count, "sha256": digest, "in_prompt": prompt}
        member.kept_brief = kept

    def _place_mail(self) -> None:
        """All mail so far, both ways and in any state: a run that died may have claimed it.

        Only a later attempt of this process skips old mail: after a crash, Copilot's own record
        may lack what it got last. All of it is in the file again.
        """
        name, places = self.page.name, set(self.page.inboxes.values())
        kept, newest, used = self.state / "mail.jsonl", deque(), 0
        inboxes = [mailbox.connect(place) for place in (self.page.inbox, *places)]
        self.count = 0
        try:
            new = {message["id"] for message in mailbox.waiting(inboxes[0], name)}
            history = heapq.merge(
                mailbox.past(inboxes[0], "to", name),
                *(mailbox.past(other, "from", name) for other in inboxes[1:]),
                key=lambda item: item[0],
            )
            with kept.open("x", encoding="ascii") as target:
                for _, message in history:
                    way = "out" if message["from"] == name else "in"
                    if way == "in":
                        self.mail.owed = max(self.mail.owed, message["id"])
                    self.at_start[way] += 1
                    target.write(json.dumps({"way": way, "via": "start", **message}) + "\n")
                    if self.follows and (way == "out" or message["id"] not in new):
                        continue
                    self.count += 1
                    size = min(len(message["text"]), member_agent.EXCERPT) + 300
                    newest.append((size, message))
                    used += size
                    while used > MAIL_ROOM:
                        used -= newest.popleft()[0]
        finally:
            for inbox in inboxes:
                inbox.close()
        _copy(kept, self.files / "mail.jsonl")
        self.newest = [self.mail.one_line(item) for _, item in newest]

    def prompt(self, contract: str) -> str:
        """The contract, then the page, the brief, APMX's rules and the mail so far.

        A session that goes on knows all this. It gets what failed, and new mail.
        """
        for lines, whole in ((self.newest, True), ([], True), ([], False)):
            start = [] if self.goes_on else [contract, *self._introduction(whole)]
            text = "\n".join([*start, *self._news(lines)])
            if len(text.encode("utf-8", "surrogateescape")) <= ARGUMENT_BYTES:
                break
        return text  # If even the last one is too long, the contract itself is.

    def _introduction(self, whole: bool) -> Iterator[str]:
        yield f"\nYour page in the team (member.md):\n{self.page.text}\nEnd of member.md."
        texts = {name: text for name, text in self.member.briefs.items() if text is not None}
        if whole:
            for name, text in texts.items():
                yield f"\nYour brief, {json.dumps(name)}:\n{text.strip()}\nEnd of this file."
        elif texts:
            names = [f"{FOLDER}/brief/{name}" for name in texts]
            yield f"\nRead your brief before you start: {json.dumps(names)}."
        if len(texts) < len(self.member.briefs):
            yield f"\nMore files of your brief are under {FOLDER}/brief/. View them when needed."
        yield (
            f"\n{RULES}\nYou can write to: {json.dumps(sorted(self.page.inboxes))}. "
            f"Your page, your brief and the mail so far are also files under {FOLDER}/. Read them "
            "again if you no longer have them in mind."
        )

    def _news(self, lines: list[str]) -> Iterator[str]:
        findings = self.member.findings
        if findings:
            yield (
                "\nAPMX checked the work in this worktree and did not accept it. Correct it here, "
                "then end your turn. The checks run again."
            )
        elif self.member.base_moved:
            yield (
                f"\nYour branch now contains newer work from {self.member.work.target}. APMX took it "
                "as the new base and read contract and checks from it again. If your work is "
                "complete, just end your turn; the checks run then."
            )
        elif self.member.returned:
            yield (
                "\nAn earlier run in this worktree ended before its work was accepted. Its files "
                "and commits are still here: look at `git status` and `git log`, then go on."
            )
        for name, text in findings.items():
            yield f"\nFailed: {name}\n{text[-TAIL:]}\nAll of it is in {FOLDER}/checks/{name}.txt."
        if self.count:
            missing = self.count - len(lines)
            head = "\nNew mail" if self.follows else "\nMail so far, both ways"
            head += f", oldest first; all mail is in {FOLDER}/mail.jsonl."
            if missing:
                head += f" {missing} older messages are only in that file."
            yield "\n".join([head, *lines, "End of mail."])

    @contextmanager
    def serve(self, seconds: float, subagents: SubagentLog) -> Iterator[None]:
        """Answer the hooks and `post` while the agent's process runs, at most this long."""
        checks = len(self.plan.contract.checks)
        # Waiting for an answer must leave time for the checks: they share the attempt's end.
        kept = min(seconds / 2, 60 + checks * self.plan.limits.check_seconds)
        self.mail.leave_at = time.monotonic() + seconds - kept
        self.mail.working = subagents.working
        with self.mail.serve():
            yield

    def started(self, pid: int) -> None:
        """The agent runs: remember it for the case that APMX dies, and report."""
        member, source = self.member, self.plan.contract
        try:
            born = _born(pid)
        except (ContractError, OSError):
            born = None
        self._remember({"pid": pid, "started": born or UNKNOWN})
        lines = [
            f"started attempt {member.attempts}. run folder: {self.run}",
            f"worktree: {member.root}, branch {member.work.branch}, base {member.work.base}",
            f"factory: {member.factory}",
            f"contract: {source.path.name} sha256:{source.source_digest}",
            f"processes: apmx {os.getpid()} (kill -INT stops the run), agent {pid}",
        ]
        if member.stopped is not None:
            lines.append(f"an agent left from an earlier run was stopped: process {member.stopped}")
            member.stopped = None
        # The agent's output waits meanwhile, so never wait long for a locked inbox.
        member.report("status", "\n".join(lines), seconds=2)

    def _remember(self, agent: dict | None) -> None:
        work, self.member.returned = self.member.work, True
        self.member.last = {
            "work": work.facts(),
            "contract": self.plan.contract.source_digest,
            "session": self.session,
            "agent": agent,
        }
        try:
            save(self.member.folder / LAST_RUN, self.member.last)
        except OSError as exc:
            self.member.warn(f"The member's folder could not note this run: {exc}")

    def facts(self) -> dict:
        """Who the member is and what it was given; recorded before the agent starts."""
        return {
            "name": self.page.name,
            "manager": self.page.manager,
            "page_sha256": hashlib.sha256(self.page.raw).hexdigest(),
            "brief": self.member.brief,
            "checked": "on the member's machine, which is no proof",
        }

    def deliver(self) -> tuple[Artifact | ArtifactSet | None, str]:
        """Commit what is left and make the patch from that commit, or say why it is refused."""
        from .workspace import capture_output

        member, work, source = self.member, self.member.work, self.plan.source
        own = ["checks", "_apmx_source", "_apmx_context"]
        if source and source.root.is_relative_to(member.base):
            own.append((source.root / "checks").relative_to(member.base).as_posix())
        place = self.run / "change"
        target = place / self.plan.contract.output_label
        target.parent.mkdir(parents=True)
        member.left = ""
        try:
            member.left = work.head()  # for a refusal before the files can be read
            member.left = work.content(member.scratch)
            member.commit = work.commit_rest(member.scratch, member.left)
            if work.moved(member.commit):
                member.again = True
                raise ContractError(
                    f"The branch contains newer work from {work.target}. APMX starts again from it.",
                    code="base_moved",
                )
            # Read in APMX's own copy: it has all objects, and none of the repository's settings.
            paths = changed_paths(member.base, work.base, member.commit)
            if named := control_files(paths, own):
                return None, (
                    "The change touches files that decide what is checked or allowed. Take these "
                    f"back: {', '.join(named)}"
                )
            make_patch(member.base, work.base, member.commit, target)
        except ContractError as exc:
            if exc.code != "unsupported_change":
                raise
            return None, str(exc)
        snapshot, produces = replace(self.snapshot, producer=place), self.plan.contract.produces
        return capture_output(snapshot, produces, self.run, self.plan.limits), ""

    def finish(self, producer: ProcessObservation | None, completed: bool) -> tuple[dict, str]:
        """What happened to the mail, and a warning if Copilot was not seen to run the hooks."""
        self.mail.close()
        if producer is not None and producer.cleanup_confirmed:
            self._remember(None)
        ran, count, undelivered = self.mail.ran, self.mail.count, None
        digests = dict.fromkeys(("mail.jsonl", CALLS))
        # Copilot may have died before it read its prompt. Then the mail in it stays new.
        heard = completed or any(ran.values()) or count["out"] or self.mail.called
        try:
            for name in digests:
                with (self.state / name).open("rb") as source:
                    digests[name] = hashlib.file_digest(source, "sha256").hexdigest()
            with closing(mailbox.connect(self.page.inbox)) as db:
                if heard:
                    mailbox.claim(db, self.page.name, self.mail.owed)
                undelivered = sum(1 for _ in mailbox.waiting(db, self.page.name))
        except UNUSABLE as exc:
            self.member.warn(f"The mail of this attempt could not be counted: {exc}")
        mail = {
            "received": self.at_start["in"] + count["in"] if heard else 0,
            "sent": count["out"],
            "undelivered": undelivered,
            "sha256": digests["mail.jsonl"],
        }
        calls = {
            "count": self.mail.called,
            "sha256": digests[CALLS],
            "source": "reported by Copilot through hooks; no proof of what a command did",
        }
        hooks = {"after_tool": ran["tool"], "at_end": ran["end"]}
        problems = []
        # With a new base the agent may have nothing to do, so no tool and no hook after it.
        if completed and not all(hooks.values()) and not self.member.base_moved:
            self.member.unheard += 1
            missing = [
                text
                for seen, text in (
                    (
                        ran["tool"],
                        "after tool calls, so mail may not have reached the working agent",
                    ),
                    (ran["end"], "at the end, so nothing waited for open questions"),
                )
                if not seen
            ]
            problems.append(f"Copilot was not seen to run APMX's hook {'; nor '.join(missing)}.")
        if self.mail.trouble:
            problems.append(
                "The member's inbox or APMX's records of mail and tool calls could not be used at "
                "times, so mail may be late, and the records may miss something."
            )
        facts = {**self.facts(), "mail": mail, "tool_calls": calls, "hooks": hooks}
        return facts, " ".join(problems)


def save(path: Path, value: dict) -> None:
    text = json.dumps(value, ensure_ascii=True, indent=2) + "\n"
    atomic_write_text(path, text, new_file_mode=0o600, durable=True)
