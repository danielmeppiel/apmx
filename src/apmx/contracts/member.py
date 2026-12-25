"""A main agent that belongs to a team outside APMX (`--member FILE`, docs/member.md).

The team owns the page, the brief and what the mail says. APMX hands them over, reports what
it saw itself, and records both. None of it reaches the contract, the checks or the policy.
"""

import hashlib
import heapq
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path

from ..runtime import mailbox, member_agent, member_hook
from ..utils.atomic_io import atomic_write_text
from ..utils.file_capture import open_readonly_nofollow
from ..utils.yaml_io import FrontmatterSourceError, load_frontmatter_document
from .models import (
    BaselineSnapshot,
    ContractError,
    LeafPlan,
    Outcome,
    ProcessObservation,
    RunResult,
)
from .subagents import DIRECTORY, EVENTS

FOLDER = member_agent.FOLDER
LAST_RUN = "last-run.json"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PAGE_BYTES = 64 * 1024
# Linux takes at most this much in one program argument, and the prompt is one.
ARGUMENT_BYTES = 128 * 1024 - 1
MAIL_ROOM = 24 * 1024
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


def stop_leftover(record: Path) -> int | None:
    """Stop the agent of a run that died, if it still works. Never stop anything else."""
    from . import process

    if not record.exists() and not record.is_symlink():
        return None
    try:
        with os.fdopen(open_readonly_nofollow(record), "rb") as source:
            agent = json.loads(source.read())["agent"]
        if agent is None:
            return None
        pid, started = agent["pid"], agent["started"]
        if type(pid) is not int or pid <= 1 or pid == os.getpgrp() or not isinstance(started, str):
            raise ValueError("no such agent")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _refuse(
            f"{record} is not readable. Make sure that no agent of the last run is still working, "
            "then remove this file."
        ) from exc
    now = _born(pid)
    if now is not None and started == UNKNOWN:
        raise _refuse(
            f"Process {pid} may be the agent of this member's last run, but that can't be proved. "
            f"If it is, stop it. Then remove {record}."
        )
    if now is not None and now != started:
        return None  # The number belongs to a new process, so the old group is gone.
    if now is None:
        # The agent has ended. What it had started should end by itself.
        if left := _wait_gone(pid, 3):
            raise _refuse(
                f"Processes {', '.join(map(str, left))} seem to be left from the last run of this "
                "member, but that can't be proved. Stop them, then start again."
            )
        return None
    for selected, seconds in ((signal.SIGTERM, STOP_SECONDS), (signal.SIGKILL, 3)):
        if not _living(pid):
            return pid
        process._signal_group(pid, selected)
        if not _wait_gone(pid, seconds):
            return pid
    raise _refuse(f"The agent of the last run (process {pid}) could not be stopped.")


# The member


class Member:
    """One `apmx` run as a member: the page, the lock and the reports to the manager."""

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
        self.unheard, self.unconfirmed = 0, 0
        self._lock = self._take_lock()
        try:
            for place in {page.inbox, *page.inboxes.values()}:
                mailbox.connect(place).close()
            self.stopped = stop_leftover(self.folder / LAST_RUN)
        except UNUSABLE as exc:
            os.close(self._lock)
            raise _refuse(f"An inbox of the member's page cannot be used: {exc}") from exc
        except BaseException:
            os.close(self._lock)
            raise

    @property
    def folder(self) -> Path:
        return self.page.path.parent

    def _take_lock(self) -> int:
        """The system frees this lock when APMX ends, however it ends. No file can go stale."""
        import fcntl

        handle = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(handle)
            raise _refuse(
                f"Another apmx run is working as this member. Each member needs its own folder: "
                f"{self.folder}",
                code="member_running",
            ) from exc
        except OSError as exc:
            os.close(handle)
            raise _refuse(f"The member's folder cannot be locked: {exc}") from exc
        return handle

    def report(self, kind: str, text: str, *, seconds: float = 10) -> None:
        """Tell the manager a fact that APMX saw. A failure is shown and never stops the run."""
        manager = self.page.manager
        try:
            with closing(mailbox.connect(self.page.inboxes[manager], seconds=seconds)) as db:
                mailbox.send(db, self.sender, manager, kind, text, ref=self.page.name)
        except UNUSABLE as exc:
            self.warn(f"APMX could not report to {manager}: {exc}")

    def rejected(self, result: RunResult, *, again: bool) -> None:
        failed = [check.name for check in result.checks if check.normalized != 0]
        lines = [f"attempt rejected. failed checks: {', '.join(failed)}"]
        for name in failed:
            lines.append(f"end of the output of {name}: {_tail(result.run_directory, name)}")
        if again:
            lines.append("another attempt follows, with the same page and all mail")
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
        if self.unconfirmed:
            lines.append(f"messages handed over without a sign of arrival: {self.unconfirmed}")
        if self.unheard:
            lines.append(
                f"in {self.unheard} attempt(s) Copilot was not seen to run all of APMX's hooks, "
                "so mail may have come late or not at all"
            )
        return lines

    def leave(self, error: BaseException | None, result: object) -> None:
        """The last report. Called once, however the run ended."""
        try:
            code = getattr(error, "exit_code", 1 if error else 0)
            if code == 0 and self.receipt is not None:
                outputs = self.receipt.parent / "outputs"
                files = sum(1 for path in outputs.rglob("*") if path.is_file())
                lines = [f"done. receipt: {self.receipt}", f"files: {files}"]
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
            os.close(self._lock)


def _exits() -> tuple[type[BaseException], ...]:
    from click.exceptions import Exit

    return (Exit, SystemExit)


def _tail(run_directory: Path, check: str) -> str:
    """The last lines of one check, from the end of the transcript."""
    with suppress(OSError), (run_directory / "transcript.log").open("rb") as source:
        source.seek(max(0, source.seek(0, os.SEEK_END) - 256 * 1024))
        prefix = f"  Check {check} "
        lines = source.read().decode("utf-8", "replace").splitlines()
        return "\n".join(line for line in lines if line.startswith(prefix))[-2000:]
    return "not available"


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

    server = member_agent.SERVER
    tool = f"{server}-{member_agent.TOOL}"
    permission = f"{server}({member_agent.TOOL})"

    def __init__(
        self, member: Member, plan: LeafPlan, snapshot: BaselineSnapshot, directory: Path
    ) -> None:
        self.member, self.page, self.plan, self.snapshot = member, member.page, plan, snapshot
        self.run, self.state = directory, directory / "member"
        self.files = snapshot.producer / FOLDER
        self.attempt = snapshot.repair.attempt if snapshot.repair else 1
        self.last, self.count, self.at_start = 0, 0, {"in": 0, "out": 0}
        self.state.mkdir(mode=0o700)
        for name in ("open", "unshown"):
            (self.state / name).mkdir()
        (self.files / "mail").mkdir(parents=True)
        self.config = {
            "name": self.page.name,
            "inbox": self.page.inbox,
            "inboxes": self.page.inboxes,
            "workspace": str(snapshot.producer),
            "state": str(self.state),
            "copy": str(self.state / "mail.jsonl"),
            "session": str(uuid.uuid4()),
            "subagents": str(directory / DIRECTORY / EVENTS),
        }
        try:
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
        """All mail so far, both ways and in any state: a run that died may have claimed it."""
        name, places = self.page.name, set(self.page.inboxes.values())
        kept, newest, used = self.state / "mail.jsonl", deque(), 0
        inboxes = [mailbox.connect(place) for place in (self.page.inbox, *places)]
        try:
            history = heapq.merge(
                mailbox.past(inboxes[0], "to", name),
                *(mailbox.past(other, "from", name) for other in inboxes[1:]),
                key=lambda item: item[0],
            )
            with kept.open("x", encoding="ascii") as target:
                for _, message in history:
                    way = "out" if message["from"] == name else "in"
                    if way == "in":
                        self.last = max(self.last, message["id"])
                    self.at_start[way] += 1
                    target.write(json.dumps({"way": way, "via": "start", **message}) + "\n")
                    size = min(len(message["text"]), member_agent.EXCERPT) + 300
                    newest.append((size, message))
                    used += size
                    while used > MAIL_ROOM:
                        used -= newest.popleft()[0]
        finally:
            for inbox in inboxes:
                inbox.close()
        _copy(kept, self.files / "mail.jsonl")
        self.count = sum(self.at_start.values())
        self.newest = [member_agent.one_line(self.snapshot.producer, item) for _, item in newest]

    def prompt(self, contract: str) -> str:
        """The contract, then the page, the brief, APMX's rules and the mail so far."""
        for lines, whole in ((self.newest, True), ([], True), ([], False)):
            text = "\n".join([contract, *self._sections(lines, whole)])
            if len(text.encode("utf-8", "surrogateescape")) <= ARGUMENT_BYTES:
                break
        return text  # If even the last one is too long, the contract itself is.

    def _sections(self, lines: list[str], whole: bool) -> Iterator[str]:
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
            f"Your page, your brief and all mail are also files under {FOLDER}/. Read them again "
            "if you no longer have them in mind. If mail makes you change files after "
            "export_changes, export again; for you, a second export replaces the first."
        )
        if self.count:
            missing = self.count - len(lines)
            head = f"\nMail so far, both ways, oldest first; all of it is in {FOLDER}/mail.jsonl."
            if missing:
                head += f" {missing} older messages are only in that file."
            yield "\n".join([head, *lines, "End of mail."])

    def extend(self, plugin: Path, seconds: float) -> None:
        """Add the hooks and `post` to APMX's private plug-in for this attempt."""
        path, checks = self.state / "config.json", len(self.plan.contract.checks)
        # Waiting for an answer must leave time for the checks: they share the attempt's end.
        kept = min(seconds / 2, 60 + checks * self.plan.limits.check_seconds)
        self.config["leave_at"] = time.monotonic() + seconds - kept
        _save(path, self.config)
        manifest = plugin / ".github" / "plugin" / "plugin.json"
        data = json.loads(manifest.read_bytes())
        command = _command("serve", path)
        data["mcpServers"][self.server] = {
            "type": "local",
            "command": command[0],
            "args": list(command[1:]),
            "env": {},
            "tools": [member_agent.TOOL],
        }
        _save(manifest, data)

        def hook(mode: str, limit: int) -> dict:
            command = shlex.join(_command(mode, path))
            return {"type": "command", "bash": command, "timeoutSec": limit}

        # A timer in Copilot's own runtime can't hold more than about 24 days.
        whole = min(int(seconds) + 60, 2_000_000)
        hooks = {"postToolUse": [hook("tool", 60)], "agentStop": [hook("end", whole)]}
        _save(plugin / "hooks.json", {"version": 1, "hooks": hooks})

    def started(self, pid: int) -> None:
        """The agent runs: remember it for the case that APMX dies, claim its mail, report."""
        member, snapshot, source = self.member, self.snapshot, self.plan.contract
        try:
            born = _born(pid)
        except (ContractError, OSError):
            born = None
        self._remember({"pid": pid, "started": born or UNKNOWN})
        try:
            # The agent's output waits meanwhile, so never wait long for a locked inbox.
            with closing(mailbox.connect(self.page.inbox, seconds=2)) as db:
                mailbox.claim(db, self.page.name, self.last)
        except UNUSABLE as exc:
            member.warn(f"The mail in the prompt could not be marked as handed over: {exc}")
        lines = [
            f"started attempt {self.attempt}. run folder: {self.run}",
            f"working copy: {snapshot.producer}",
            f"factory: {member.factory}",
            f"contract: {source.path.name} sha256:{source.source_digest}",
            f"processes: apmx {os.getpid()} (kill -INT stops the run), agent {pid}",
        ]
        if member.stopped is not None:
            lines.append(f"an agent left from an earlier run was stopped: process {member.stopped}")
            member.stopped = None
        member.report("status", "\n".join(lines), seconds=2)

    def _remember(self, agent: dict | None) -> None:
        try:
            _save(
                self.member.folder / LAST_RUN,
                {
                    "schema": "apmx-member-run/1",
                    "run": str(self.run),
                    "working_copy": str(self.snapshot.producer),
                    "base_commit": self.snapshot.original_head,
                    "agent": agent,
                },
            )
        except OSError as exc:
            self.member.warn(f"The member's folder could not note this run: {exc}")

    def facts(self) -> dict:
        """Who the member is and what it was given; recorded before the agent starts."""
        return {
            "name": self.page.name,
            "manager": self.page.manager,
            "page_sha256": hashlib.sha256(self.page.raw).hexdigest(),
            "brief": self.member.brief,
        }

    def finish(self, producer: ProcessObservation | None, completed: bool) -> tuple[dict, str]:
        """What happened to the mail, and a warning if Copilot was not seen to run the hooks."""
        if producer is not None and producer.cleanup_confirmed:
            self._remember(None)
        ran = {name: (self.state / f"ran-{name}").exists() for name in ("tool", "end")}
        ways, digest, undelivered = {"in": 0, "out": -self.at_start["out"]}, hashlib.sha256(), None
        # Copilot may have died before it read its prompt, or a hook before its mail was out.
        unconfirmed = 0 if completed or any(ran.values()) else self.at_start["in"]
        try:
            with (self.state / "mail.jsonl").open("rb") as source:
                for line in source:
                    digest.update(line)
                    way = json.loads(line)["way"]
                    if way in ways:
                        ways[way] += 1
            for path in (self.state / "unshown").iterdir():
                unconfirmed += len(path.read_text("utf-8").split("\n"))
            with closing(mailbox.connect(self.page.inbox)) as db:
                undelivered = sum(1 for _ in mailbox.waiting(db, self.page.name))
        except (*UNUSABLE, ValueError) as exc:
            self.member.warn(f"The mail of this attempt could not be counted: {exc}")
        self.member.unconfirmed = unconfirmed
        mail = {
            "received": ways["in"] - unconfirmed,
            "sent": ways["out"],
            "undelivered": undelivered,
            "unconfirmed": unconfirmed,
            "sha256": digest.hexdigest(),
        }
        hooks = {"after_tool": ran["tool"], "at_end": ran["end"]}
        problems = []
        if completed and not all(hooks.values()):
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
        if (self.state / "locked").exists():
            problems.append("The member's inbox could not be read at times, so mail may be late.")
        return {**self.facts(), "mail": mail, "hooks": hooks}, " ".join(problems)


def _save(path: Path, value: dict) -> None:
    text = json.dumps(value, ensure_ascii=True, indent=2) + "\n"
    atomic_write_text(path, text, new_file_mode=0o600, durable=True)


def _command(mode: str, config: Path) -> tuple[str, ...]:
    if getattr(sys, "frozen", False):
        return sys.executable, "--member-hook", mode, str(config)
    # -I and -S: nothing from the caller's environment, and a quick start for every tool call.
    return sys.executable, "-I", "-S", "-B", str(Path(member_hook.__file__)), mode, str(config)
