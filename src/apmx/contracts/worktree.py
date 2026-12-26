"""The lasting Git worktree a member works in, and the clean copy of its base for the checks.

The agent can write everything in the worktree, its `.git` file too, and on Linux most of the
repository. APMX runs outside the sandbox. So after the first start it never lets the
repository's configuration, hooks, filters or index steer Git: it commits with a small Git
folder of its own, which shares only the object store, and names every folder itself.
"""

import os
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from ..utils.file_capture import open_regular
from ..utils.git_env import get_git_executable
from .models import ContractError

SECONDS = 600


def _refuse(message: str) -> ContractError:
    return ContractError(message, code="member_refused")


def _unsupported(message: str) -> ContractError:
    return ContractError(message, code="unsupported_change")


def _git(
    *arguments: str,
    work: Path,
    codes: tuple[int, ...] = (0,),
    given: bytes | None = None,
    **variables: str,
) -> str:
    """Run Git without the caller's settings. What it says about a failure is for the agent."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_LAZY_FETCH="1",  # a missing object must not run a remote's program
        GIT_NO_REPLACE_OBJECTS="1",
        LC_ALL="C",
        **variables,
    )
    safe = ("core.hooksPath=" + os.devnull, "core.fsmonitor=false", "gc.auto=0")
    settings = [word for setting in (*safe, "maintenance.auto=false") for word in ("-c", setting)]
    try:
        done = subprocess.run(
            [get_git_executable(), *settings, *arguments],
            cwd=work,
            env=env,
            input=given or b"",
            capture_output=True,
            timeout=SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise _unsupported(f"Git did not end in {SECONDS} seconds.") from exc
    if done.returncode not in codes:
        said = done.stderr.decode("utf-8", "replace").strip()[-1000:]
        raise _unsupported(f"Git could not read the worktree: {said}")
    return done.stdout.decode("utf-8", "surrogateescape").rstrip("\n")


def _author(root: Path, name: str) -> dict[str, str]:
    """Who commits here. Copilot's sandbox hides the global configuration from the agent."""

    def configured(key: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(root), "config", key], capture_output=True, check=False
        )
        return done.stdout.decode("utf-8", "surrogateescape").strip()

    people = {}
    for part, fallback in (("NAME", name), ("EMAIL", f"{name}@member.invalid")):
        author = os.environ.get(f"GIT_AUTHOR_{part}") or configured(f"user.{part.lower()}")
        people[f"GIT_AUTHOR_{part}"] = author or fallback
        committer = os.environ.get(f"GIT_COMMITTER_{part}")
        people[f"GIT_COMMITTER_{part}"] = committer or author or fallback
    return people


def _mark(root: Path) -> str:
    """The text of the worktree's `.git` file, which says where its Git folder is."""
    try:
        with open_regular(root / ".git") as source:
            return source.read(8192).decode("utf-8", "surrogateescape")
    except OSError:
        return ""


CHANGED = (
    "The worktree's .git file is not what it was. Put it back, or go on with the same branch in "
    "another folder: git worktree add FOLDER {branch}"
)
UNFINISHED = {
    "MERGE_HEAD": "merge",
    "CHERRY_PICK_HEAD": "cherry-pick",
    "REVERT_HEAD": "revert",
    "rebase-merge": "rebase",
    "rebase-apply": "rebase",
}


@dataclass(frozen=True)
class Worktree:
    """What APMX fixed at the first start. The member's folder keeps it, not the worktree."""

    root: str
    branch: str
    base: str
    target: str  # the branch this work goes to, as this repository names it
    git_dir: str
    common: str
    mark: str
    author: dict[str, str]

    @classmethod
    def enter(
        cls, root: Path, name: str, last: dict | None, scratch: Path
    ) -> tuple["Worktree", bool]:
        """Start here, or go on here. A first start wants a clean worktree on a branch."""
        mark = _mark(root)
        if last and mark == last["mark"]:  # `git worktree move` keeps it, too
            work = cls(**{**last, "root": str(root)})
            if (branch := work._branch()) not in ("", work.branch):
                raise _refuse(
                    f"This worktree is on branch {branch}. Switch back to {work.branch}, or use "
                    "another folder for new work."
                )
            return work._on_base(work.head(), returns=True), True
        if last and last["root"] == str(root):
            raise _refuse(CHANGED.format(branch=last["branch"]))

        def ask(*arguments: str, codes: tuple[int, ...] = (0,)) -> str:
            return _git(*arguments, work=root, codes=codes)

        top = ask("rev-parse", "--show-toplevel", codes=(0, 128))
        if not top or Path(top).resolve() != root:
            raise _refuse(f"A member starts in the top folder of a Git worktree. {root} is none.")
        branch = ask("symbolic-ref", "--quiet", "--short", "HEAD", codes=(0, 1))
        if not branch:
            raise _refuse("The worktree is on no branch. Switch to the branch for this work.")
        if ask("config", "--bool", "core.sparseCheckout", codes=(0, 1)) == "true":
            raise _refuse("A sparse worktree is not supported yet.")
        head = ask("rev-parse", "HEAD")
        upstream = ("rev-parse", "--symbolic-full-name", "--verify", "--quiet", "@{upstream}")
        target = ask(*upstream, codes=(0, 1, 128))
        if target.endswith(f"/{branch}"):
            target = ""  # the branch's own copy on the server doesn't say where it goes
        folders = [
            str(Path(ask("rev-parse", "--path-format=absolute", kind)).resolve())
            for kind in ("--git-dir", "--git-common-dir")
        ]
        if folders[0] == folders[1]:
            raise _refuse(
                "A member works in a worktree of its own, not in the main checkout: "
                "git worktree add FOLDER -b BRANCH"
            )
        # The same branch in another folder is the same work.
        same = last is not None and branch == last["branch"]
        base, target = (last["base"], last["target"]) if same else ("", target)
        work = cls(str(root), branch, base, target, *folders, mark, _author(root, name))
        if not same and work.content(scratch) != work._tree(head):
            raise _refuse("The worktree has uncommitted changes. Commit or remove them first.")
        return work._on_base(head, returns=same), same

    def facts(self) -> dict:
        return asdict(self)

    def _repository(
        self, *arguments: str, codes: tuple[int, ...] = (0,), given: bytes | None = None
    ) -> str:
        """Read objects, or read and move references. No configuration can add a program to it."""
        folders = {"GIT_DIR": self.git_dir, "GIT_COMMON_DIR": self.common}
        return _git(*arguments, work=Path(self.common), codes=codes, given=given, **folders)

    def _branch(self) -> str:
        return self._repository("symbolic-ref", "--quiet", "--short", "HEAD", codes=(0, 1))

    def head(self) -> str:
        return self._repository("rev-parse", "--verify", "HEAD")

    def _tree(self, commit: str) -> str:
        return self._repository("rev-parse", "--verify", f"{commit}^{{tree}}")

    def _contains(self, commit: str, earlier: str) -> bool:
        return self._repository("merge-base", commit, earlier, codes=(0, 1, 128)) == earlier

    def _on_base(self, head: str, *, returns: bool = False) -> "Worktree":
        """The base is the last commit in common with the target branch, as on GitHub.

        It only moves forward, so a target that the agent rewinds changes nothing. But the agent
        can move its local copy of the target forward. Only GitHub's own base is proof.

        After crossed merges there can be several such commits. GitHub's gate then can't tell what
        a merge would change, so the agent has to merge the target. One that `returns` keeps its
        base until then: only it can do that.
        """
        found = ""
        if self.target:
            name = f"{self.target}^{{commit}}"
            tip = self._repository("rev-parse", "--verify", "--quiet", name, codes=(0, 1, 128))
            found = tip and self._repository("merge-base", "--all", head, tip, codes=(0, 1))
        if "\n" in found:
            if not returns:
                target = self.target.removeprefix("refs/heads/").removeprefix("refs/remotes/")
                fetch = " Fetch it first; if you have no login for that, ask a person to fetch it."
                raise _unsupported(
                    f"Branch {self.branch} and {target} have several common ancestors, so what a "
                    f"merge would change isn't clear. Merge the newest {target} into the branch."
                    + (fetch if self.target.startswith("refs/remotes/") else "")
                )
            found = ""
        if not self.base:
            return replace(self, base=found or head)
        if found and self._contains(found, self.base):
            return replace(self, base=found)
        if not self._contains(head, self.base):
            raise _unsupported(
                f"Branch {self.branch} no longer contains {self.base[:12]}, where this work began."
            )
        return self

    def moved(self, head: str) -> bool:
        """Has the agent merged newer work from the target branch?"""
        return self._on_base(head).base != self.base

    def _own_folder(self, folder: Path) -> None:
        """A Git folder that knows nothing of the repository."""
        if folder.exists():
            shutil.rmtree(folder)  # an APMX that died may have left a lock in it
        folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _git("init", "--quiet", "--template=", work=folder.parent, GIT_DIR=str(folder))

    def _share_objects(self, folder: Path) -> None:
        (folder / "objects/info/alternates").write_text(
            f"{self.common}/objects\n", "utf-8", "surrogateescape"
        )

    def place_base(self, target: Path) -> None:
        """Put the base's exact files into a small repository of APMX's own, without a remote.

        Contracts, checks and inputs are read there, never in the worktree. The agent can write
        the repository's objects, and Git trusts their names. So the base's objects are copied
        and named again by their content: a forged one is missing here, and nothing starts.
        What earlier runs left in .apm stays.
        """
        self._own_folder(target / ".git")
        objects = self._repository("rev-list", "--objects", "--no-walk", self.base)
        packs = target / ".git/objects/pack"
        given = (objects + "\n").encode("utf-8", "surrogateescape")
        self._repository("pack-objects", "--quiet", str(packs / "pack"), given=given)
        for path in list(packs.iterdir()):
            if path.suffix != ".pack":
                path.unlink()
        for path in list(packs.glob("*.pack")):
            _git("index-pack", str(path), work=target)
        (target / ".git/info").mkdir()
        (target / ".git/info/attributes").write_text(
            "* -text -filter -ident -working-tree-encoding\n", "ascii"
        )
        _git("reset", "--quiet", "--hard", self.base, work=target)
        _git("clean", "-ffdxq", "--exclude=/.apm", work=target)
        self._share_objects(target / ".git")

    def _own(self, scratch: Path, *arguments: str, given: bytes | None = None, **more: str) -> str:
        own = {
            "GIT_DIR": str(scratch),
            "GIT_WORK_TREE": self.root,
            "GIT_OBJECT_DIRECTORY": f"{self.common}/objects",
        }
        return _git(*arguments, work=Path(self.root), given=given, **own, **more)

    def content(self, scratch: Path) -> str:
        """The worktree's files as a tree. .gitattributes can name a filter; none is defined."""
        if _mark(Path(self.root)) != self.mark:
            raise _refuse(CHANGED.format(branch=self.branch))
        self._own_folder(scratch)
        self._share_objects(scratch)
        self._own(scratch, "read-tree", self.head())
        ignored = f"core.excludesFile={self.common}/info/exclude"
        others = ("ls-files", "-z", "--others", "--exclude-standard")
        new = self._own(scratch, "-c", ignored, *others).split("\0")
        nested = [name for name in new if name.endswith("/")]
        stages = self._own(scratch, "ls-files", "-z", "--stage").split("\0")
        nested += [line.partition("\t")[2] for line in stages if line.startswith("160000")]
        if nested:
            raise _unsupported(f"There is another Git repository in the worktree: {nested[0]}")
        names = [line.partition("\t")[2] for line in stages] + new
        self._own(
            scratch,
            *("update-index", "--add", "--remove", "--replace", "-z", "--stdin"),
            given="\0".join(filter(None, names)).encode("utf-8", "surrogateescape"),
        )
        return self._own(scratch, "write-tree")

    def commit_rest(self, scratch: Path, content: str) -> str:
        """Commit what the agent left, as `content` just read it. That commit is the change."""
        place, common = Path(self.git_dir), Path(self.common)
        for name, what in UNFINISHED.items():
            if os.path.lexists(place / name):
                raise _unsupported(
                    f"There is an unfinished {what}. Finish it with a commit, or abort it."
                )
        if (branch := self._branch()) != self.branch:
            where = f"on branch {branch}" if branch else "on no branch"
            raise _unsupported(
                f"The worktree is {where}. Your work must end on branch {self.branch}."
            )
        head = self.head()
        if content == self._tree(head):
            return head
        # Git appends to these. A link would lead it to another file, a pipe would hold it.
        reference = f"refs/heads/{self.branch}"
        for path in (place / "logs/HEAD", common / "logs" / reference, common / reference):
            if path.resolve() != path or path.exists() and not path.is_file():
                raise _refuse(f"{path} is no ordinary file. Repair the repository.")
        text = ("-m", "Work left uncommitted by the agent")
        commit = self._own(scratch, "commit-tree", content, "-p", head, *text, **self.author)
        self._repository("update-ref", reference, commit, head)
        # The agent's own Git must see the new commit.
        handle, name = tempfile.mkstemp(prefix="apmx-index-", dir=place)
        with os.fdopen(handle, "wb") as target, (scratch / "index").open("rb") as source:
            shutil.copyfileobj(source, target)
        os.replace(name, place / "index")
        return commit
