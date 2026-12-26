"""Which receipt, and which change: ``apmx audit`` defaults.

Locally, the receipt is the newest COMPLETE run's ``receipt.intoto.jsonl``
under ``./.apm/``. In a GitHub pull request the PR carries code only: the list
of its changes (merge-base..head), written from Git's objects, is looked up by its
digest. If nothing is signed about it, the PR's earlier commits are tried: one of
them may be what was signed. Either way one thing counts: merging the PR must leave
every signed file exactly as it was checked, and change no other. So a signed file
may be on the PR base already, with the same bytes; but if the base changed it
otherwise, or the PR did, the checks have to run again. A recorded base
commit must be in the PR base's history. What the gate compares must be what a merge
brings: one common ancestor, and no signed file that both sides changed since. Nothing
is guessed: ambiguity is exit 2, a mismatch is exit 1.

A PR can be hostile. The two trees are read side by side and the list is hashed line
by line; only the file being hashed and some digests are in memory, and nothing on disk, until
a factory attestation for its digest exists. So a PR can cost only time.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path, PurePosixPath

from ..contracts.git_change import control_files
from . import verifier

KINDS = ("runs", "chains", "controllers")
_RECEIPT = re.compile(
    r"^(?P<root>(?:.+/)?)\.apm/(?:runs|chains|controllers)/[^/]+/receipt\.intoto\.jsonl$"
)
_EVENTS = ("pull_request", "pull_request_target")
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


Side = verifier.File | None
Entry = tuple[str, str] | None  # Git's mode and object id
NAMES = 10  # how many files of a kind a refusal names
EARLIER = 20  # commits of a PR that are tried after a refusal
KNOWN = 200_000  # digests kept, so that trying an earlier commit is cheap


class ChangeUnavailable(ValueError):
    """The PR change could not be established (missing commits, no git): exit 2."""


@dataclass(frozen=True)
class PullRequest:
    base: str
    head: str
    number: int | None = None
    remote: str | None = None  # the base repository's clone URL
    base_ref: str | None = None
    name: str = "PR"

    @property
    def label(self) -> str:
        return f"{self.name} #{self.number}" if self.number else self.name

    @property
    def remedy(self) -> str:
        base = self.base_ref.removeprefix("refs/heads/") if self.base_ref else "base branch"
        return f"merge the newest {base} into the branch and push it"


def pull_request(env: dict[str, str] | None = None) -> PullRequest | None:
    """The GitHub Actions pull request this audit runs for, if any."""
    env = os.environ if env is None else env
    if env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_EVENT_NAME") not in _EVENTS:
        return None
    try:
        event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_bytes())
        pr = event["pull_request"]
        base, head = pr["base"]["sha"], pr["head"]["sha"]
        branch = pr["base"].get("ref")
        remote = (pr["base"].get("repo") or {}).get("clone_url")
    except (AttributeError, KeyError, OSError, ValueError, TypeError):
        return None
    if not (
        isinstance(base, str)
        and _SHA.fullmatch(base)
        and isinstance(head, str)
        and _SHA.fullmatch(head)
    ):
        return None
    number = pr.get("number") if isinstance(pr.get("number"), int) else None
    ref = f"refs/heads/{branch}" if isinstance(branch, str) and branch else None
    return PullRequest(
        base, head, number, remote if isinstance(remote, str) and remote else None, ref
    )


def latest_local(cwd: Path) -> tuple[Path, int] | None:
    """Newest receipt under ``cwd/.apm`` by run id (ids start with a UTC timestamp)."""
    found = []
    for kind in KINDS:
        directory = cwd / ".apm" / kind
        if directory.is_dir() and not directory.is_symlink():
            found += [
                path
                for path in directory.glob(f"*/{verifier.BUNDLE}")
                if path.is_file() and not path.is_symlink() and not path.parent.is_symlink()
            ]
    if not found:
        return None
    found.sort(key=lambda path: (path.parent.name, path.stat().st_mtime))
    return found[-1], len(found)


def _git(root: Path, *args: str, codes: tuple[int, ...] = (0,)) -> bytes:
    try:
        completed = subprocess.run(["git", *args], cwd=root, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ChangeUnavailable(f"git is unavailable ({type(exc).__name__})") from exc
    if completed.returncode not in codes:
        message = completed.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise ChangeUnavailable(f"git {args[0]} failed: {message[-1] if message else 'no output'}")
    return completed.stdout


def _ancestors(root: Path, base: str, head: str) -> list[str]:
    """The last commits that both have in common: none if their histories are separate."""
    return _git(root, "merge-base", "--all", base, head, codes=(0, 1)).decode().split()


def _shallow(root: Path) -> bool:
    return _git(root, "rev-parse", "--is-shallow-repository").strip() != b"false"


@contextmanager
def _running(root: Path, *args: str) -> Iterator[subprocess.Popen]:
    """A Git command whose output is read while it runs; it must end well."""
    try:
        child = subprocess.Popen(
            ["git", *args],
            cwd=root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise ChangeUnavailable(f"git is unavailable ({type(exc).__name__})") from exc
    with child:
        try:
            yield child
        except BaseException:
            child.kill()
            raise
    if child.returncode:
        raise ChangeUnavailable(f"git {args[0]} failed")


def _fields(stream) -> Iterator[bytes]:
    rest = b""
    while chunk := stream.read(64 * 1024):
        *whole, rest = (rest + chunk).split(b"\0")
        yield from whole


@dataclass
class Fit:
    """How a PR fits a list of changes: its files that do, and the first that don't."""

    touched: int = 0
    same: int = 0
    removed: int = 0
    there: int = 0
    wrong: dict[str, int] = field(default_factory=dict)
    names: dict[str, list[str]] = field(default_factory=dict)
    reasons: dict[str, list[str]] = field(default_factory=dict)

    def add(self, kind: str, path: str, reason: str) -> None:
        self.wrong[kind] = self.wrong.get(kind, 0) + 1
        if self.wrong[kind] <= NAMES:
            self.names.setdefault(kind, []).append(path)
            self.reasons.setdefault(kind, []).append(_ascii(reason.replace("{}", path)))

    def notes(self, *kinds: str) -> list[str]:
        found = []
        for kind in kinds:
            found += self.reasons.get(kind, [])
            if (more := self.wrong.get(kind, 0) - NAMES) > 0:
                found.append(f"... and {more} more {kind}")
        return found


@dataclass
class Change:
    """The PR's files: what changed since the merge-base, and their bytes at head."""

    pull: PullRequest
    root: Path
    merge_base: str
    known: dict[str, str] = field(default_factory=dict, repr=False)

    @classmethod
    def load(cls, root: Path, pull: PullRequest) -> Change:
        for name, sha in (("base", pull.base), ("head", pull.head)):
            try:
                _git(root, "cat-file", "-e", f"{sha}^{{commit}}")
            except ChangeUnavailable as exc:
                raise ChangeUnavailable(
                    f"the PR {name} commit {sha[:12]} is not in this checkout; "
                    "use actions/checkout with fetch-depth: 0"
                ) from exc
        ancestors = _ancestors(root, pull.base, pull.head)
        if _shallow(root) and ancestors[:1] != [pull.base]:
            raise ChangeUnavailable(
                "this checkout is shallow, so common ancestors can be missing; "
                "use actions/checkout with fetch-depth: 0"
            )
        if not ancestors:
            raise ChangeUnavailable(
                "the branch and its base have no common ancestor, so there is nothing to compare; "
                "start the branch from its base"
            )
        if len(ancestors) > 1:
            raise ChangeUnavailable(
                "the branch and its base have several common ancestors, so what a merge would "
                f"change isn't clear; {pull.remedy}"
            )
        return cls(pull, root, ancestors[0])

    def _tree(self, revision: str) -> Iterator[tuple[bytes, tuple[str, str]]]:
        """Each file's path and (mode, object id), in Git's order: by the bytes of the path."""
        last = b""
        with _running(self.root, "ls-tree", "-r", "-z", "--full-tree", revision) as listing:
            for entry in _fields(listing.stdout):
                about, _, path = entry.partition(b"\t")
                if path <= last:
                    name = path.decode("utf-8", errors="replace")
                    raise ChangeUnavailable(f"{name} is listed twice, or in the wrong place")
                last = path
                mode, _, name = about.decode().split(" ")
                yield path, (mode, name)

    def _walk(self, *revisions: str) -> Iterator[tuple[str, list[Entry]]]:
        """Every path in any of these trees, with what each has there. Nothing is kept."""
        trees = [self._tree(revision) for revision in revisions]
        heads = [next(tree, None) for tree in trees]
        while any(heads):
            path = min(head[0] for head in heads if head)
            here = [head is not None and head[0] == path for head in heads]
            yield (
                path.decode("utf-8", errors="surrogateescape"),
                [head[1] if found else None for head, found in zip(heads, here, strict=True)],
            )
            heads = [
                next(tree, None) if found else head
                for tree, head, found in zip(trees, heads, here, strict=True)
            ]

    @contextmanager
    def _hasher(self) -> Iterator[Callable[[Entry], Side]]:
        """An entry's mode with the SHA-256 of its bytes, which Git doesn't know."""
        with _running(self.root, "cat-file", "--batch") as blobs:

            def side(entry: Entry) -> Side:
                if entry is None or entry[0] not in verifier.REGULAR:
                    return entry  # A link or submodule: like no file of any receipt.
                mode, name = entry
                if name in self.known:
                    return mode, self.known[name]
                blobs.stdin.write(name.encode() + b"\n")
                blobs.stdin.flush()
                kind, _, size = blobs.stdout.readline().decode().partition(" ")[2].partition(" ")
                if kind != "blob":
                    raise ChangeUnavailable(f"object {name[:12]} is not a file in this checkout")
                digest, left = hashlib.sha256(), int(size)
                while left and (chunk := blobs.stdout.read(min(left, 1024 * 1024))):
                    digest.update(chunk)
                    left -= len(chunk)
                if left or blobs.stdout.read(1) != b"\n":
                    raise ChangeUnavailable(f"object {name[:12]} could not be read")
                if len(self.known) < KNOWN:
                    self.known[name] = digest.hexdigest()
                return mode, digest.hexdigest()

            yield side

    def _lines(self) -> Iterator[tuple[str, Side, Side]]:
        with self._hasher() as side:
            for path, (before, after) in self._walk(self.merge_base, self.pull.head):
                if before != after:
                    yield path, side(before), side(after)

    def digest(self) -> tuple[str, int]:
        """The SHA-256 of the PR's list of changes, and its number of files."""
        digest, count = hashlib.sha256(), 0
        for line in self._lines():
            digest.update(verifier.change_line(*line))
            count += 1
        return digest.hexdigest(), count

    @cached_property
    def files(self) -> verifier.Files:
        return {path: (before, after) for path, before, after in self._lines()}

    def earlier(self) -> list[Change]:
        """The PR as it was at its commits before the last one, the newest first.

        One whose common ancestor with the base isn't clear is left out, as in ``load``.
        """
        span = (f"--max-count={EARLIER + 1}", self.pull.head, f"^{self.pull.base}")
        found, shallow = [], _shallow(self.root)
        for commit in _git(self.root, "rev-list", *span).decode().split()[1:]:
            ancestors = _ancestors(self.root, self.pull.base, commit)
            if len(ancestors) == 1 and (ancestors[0] == self.pull.base or not shallow):
                then = replace(self.pull, head=commit)
                found.append(Change(then, self.root, ancestors[0], self.known))
        return found

    def compare(self, files: verifier.Files) -> Fit:
        """What merging the PR would leave of these files, against what was checked."""
        fit, left, base = Fit(), dict(files), self.pull.base[:12]
        with self._hasher() as side:

            def judge(path: str, forked: Entry, head: Entry, tip: Entry) -> None:
                wanted = left.pop(path, None)
                touched = head != forked
                fit.touched += touched
                if wanted is None:
                    if touched:
                        fit.add("too many", path, _reason(head, None))
                    return
                before, after = wanted
                has = side(head)
                was = side(forked) if touched else has
                now = side(tip) if tip != forked else was
                fit.same += touched and has == after
                fit.removed += touched and has is None and after is None
                if now == after and (has == after or not touched):
                    fit.there += not touched
                elif has == after and now == was == before:
                    pass
                elif has == after and touched and now == before:
                    # A merge would mix the two, or take the base's.
                    fit.add("changed on both sides", path, "changes {}, which its base changed too")
                elif has == after:
                    state = "is absent" if now is None else "is different"
                    if before is None:
                        state = "already exists"
                    fit.add("changed on the base", path, f"{path} {state} at base {base}")
                elif touched:
                    fit.add("different", path, _reason(has, after))
                else:
                    fit.add("missing", path, "leaves out {}, which the delivery changes")

            for path, entries in self._walk(self.merge_base, self.pull.head, self.pull.base):
                if path in left or entries[0] != entries[1]:
                    judge(path, *entries)
            for path in list(left):
                judge(path, None, None, None)
        return fit

    def others(self, commit: str, files: verifier.Files) -> int:
        """How many other files changed on the PR base since this commit."""
        trees = self._walk(commit, self.pull.base)
        return sum(old != new and path not in files for path, (old, new) in trees)

    def is_ancestor(self, commit: str) -> bool | None:
        """Is ``commit`` in the PR base's history? None when it is not in this checkout."""
        try:
            _git(self.root, "cat-file", "-e", f"{commit}^{{commit}}")
        except ChangeUnavailable:
            return None
        try:
            _git(self.root, "merge-base", "--is-ancestor", commit, self.pull.base)
        except ChangeUnavailable:
            return False
        return True


def workspace_prefix(receipt: Path, root: Path) -> str | None:
    """Repository-relative directory a receipt's outputs are relative to (``X/`` for ``X/.apm/...``)."""
    try:
        relative = receipt.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return None
    match = _RECEIPT.match(relative)
    return match.group("root") if match else None


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'s' if count != 1 else ''}"


def _reason(has: Side, wanted: Side) -> str:
    """Why a file the PR changes isn't as it was checked; ``{}`` stands for its path."""
    if has is None:
        return "deletes {}, which the delivery does not delete"
    if has[0] not in verifier.REGULAR:
        return "changes {} into a symlink, directory or submodule"
    if wanted is None:
        return "changes {}, which is not a delivered file"
    if has[1] != wanted[1]:
        return "changes {}, whose bytes differ from the delivered file (SHA-256)"
    return f"changes {{}}, whose file mode {has[0]} was not checked"


def _again(change: Change, receipt: verifier.Receipt) -> str:
    """What to do about a delivery that no longer fits: the agent is rarely needed for it."""
    outputs = [item["name"] for stage in receipt.stages for item in stage["outputs"]]
    if len(outputs) == 1 and outputs[0] not in receipt.files:
        return (
            f"{change.pull.remedy}, then start the check again (run.yml with `branch`); the agent "
            "needn't work again"
        )
    return f"{change.pull.remedy}, then rerun the factory"


def bind(
    change: Change, prefix: str, receipt: verifier.Receipt
) -> tuple[bool, str, list[str], dict[str, object]]:
    """Merging the PR must leave exactly what was checked, on a base that is still the same there.

    ``prefix`` is the repository directory the delivered files sit under.
    """
    delivered = {prefix + path: sides for path, sides in receipt.files.items()}
    label, base = change.pull.label, change.pull.base[:12]
    fit = change.compare(delivered)
    facts: dict[str, object] = {
        "pullRequest": change.pull.number,
        "base": change.pull.base,
        "head": change.pull.head,
        "mergeBase": change.merge_base,
        "changedFiles": fit.touched,
        "alreadyOnBase": fit.there,
        "subjectPrefix": prefix,
        "asDelivered": fit.same,
        "differences": {
            kind: {"count": count, "first": fit.names[kind]} for kind, count in fit.wrong.items()
        },
    }
    if not fit.touched:
        return False, f"{label} changes no files", [], facts
    unfit = [kind for kind in ("too many", "missing", "different") if kind in fit.wrong]
    if unfit:
        counts = [f"{_plural(fit.wrong[kind], 'file')} {kind}" for kind in unfit]
        first, *others = fit.notes(*unfit)
        advice = f"if the pull request is right as it is: {_again(change, receipt)}"
        return False, f"{label} {first} ({', '.join(counts)})", [*others, advice], facts
    stale = fit.notes("changed on the base")
    notes: list[str] = []
    commit = receipt.base.get("gitCommit")
    if commit:
        ancestor = change.is_ancestor(commit)
        facts["builtOn"] = commit
        if ancestor is None:
            raise ChangeUnavailable(
                f"the recorded base commit {commit[:12]} is not in this checkout; "
                "use actions/checkout with fetch-depth: 0"
            )
        if not ancestor:
            stale.insert(0, f"it was built on {commit[:12]}, which is not in the PR base's history")
    if stale:
        count = fit.wrong.get("changed on the base", 0)
        more = f" (+{count - 1} more)" if count > 1 else ""
        detail = f"built on a stale base: {stale[0]}{more}; {_again(change, receipt)}"
        return False, detail, stale[1:], facts
    if both := fit.reasons.get("changed on both sides"):
        count = fit.wrong["changed on both sides"]
        more = f" (+{count - 1} more)" if count > 1 else ""
        return False, f"{label} {both[0]}{more}; {_again(change, receipt)}", both[1:], facts
    if commit:
        notes.append(f"the checks ran on {commit[:12]}, in the PR base's history")
        others = change.others(commit, delivered) if commit != change.pull.base else 0
        facts["changedOnBaseSince"] = others
        if others:
            notes.append(
                f"{_plural(others, 'other file')} changed on the base since: the checks didn't "
                "see them together with this delivery"
            )
    if fit.there:
        notes.append(
            f"{_plural(fit.there, 'delivered file')} already on the base, with the same bytes"
        )
    detail = (
        f"{label}: {_plural(fit.touched, 'changed file')} = delivered files at head "
        f"{change.pull.head[:12]}"
        + (
            f" ({fit.removed} recorded deletion{'s' if fit.removed != 1 else ''})"
            if fit.removed
            else ""
        )
        + f"; before-images match base {base}"
    )
    facts["bound"] = fit.touched
    return True, detail, notes, facts


def bind_exactly(
    change: Change, prefix: str, receipt: verifier.Receipt
) -> tuple[bool, str, list[str], dict[str, object]]:
    """``bind`` for a signer: exactly Git's list, from the same base commit, and no file that
    decides what is checked or allowed."""
    matched, detail, notes, facts = bind(change, prefix, receipt)
    if not matched:
        return matched, detail, notes, facts
    base = change.pull.base
    if change.merge_base != base:
        detail = f"{change.pull.label} does not contain its base {base[:12]}"
    elif receipt.base.get("gitCommit") != base:
        detail = f"the receipt names another base than {base[:12]}"
    elif change.files != {prefix + path: sides for path, sides in receipt.files.items()}:
        detail = f"the receipt lists other changes than {change.pull.label} has"
    elif control := control_files(sorted(change.files), [f"{prefix}checks"]):
        detail = f"{change.pull.label} changes control files ({', '.join(control)})"
    else:
        return matched, detail, notes, facts
    return False, detail, [], facts


def _ascii(text: str) -> str:
    return "".join(char if " " <= char <= "~" else "?" for char in str(text))


def relative_display(path: Path, cwd: Path) -> str:
    try:
        return PurePosixPath(path.resolve().relative_to(cwd.resolve())).as_posix()
    except (ValueError, OSError):
        return str(path)
