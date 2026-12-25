"""The change between two commits, read from Git's objects, never from working files."""

import re
from pathlib import Path

from . import patches
from .models import ContractError, ContractLimits
from .process import local_git

# At every level: what GitHub, agent tools and editors read as rules, rights or hooks.
CONTROL_DIRECTORIES = frozenset(
    {".github", ".agents", ".claude", ".copilot", ".cursor", ".codex", ".opencode", ".vscode"}
)
CONTROL_FILES = frozenset({"apm-policy.yml", "apm.yml", "apm.lock", "apm.lock.yaml", ".mcp.json"})
# Plumbing: unlike `git diff`, it ignores the settings people make for their own reading.
# A submodule can ask to be left out of diffs; it isn't.
_DIFF = (
    *("-c", "core.quotePath=false", "-c", "diff.suppressBlankEmpty=false"),
    *("diff-tree", "-r", "--ignore-submodules=none"),
)
_UNSUPPORTED = (
    (rb"GIT binary patch$", "a binary file"),
    (rb"(new|deleted) file mode 120000$|index \S+ 120000$", "a symbolic link"),
    (rb"(new|deleted) file mode 160000$|index \S+ 160000$", "a submodule"),
    (rb"old mode ", "a changed file mode"),
    (rb"new file mode 100755$", "a new executable file"),
)


def _refuse(message: str) -> ContractError:
    return ContractError(message, code="unsupported_change")


def directory_prefix(repository: Path) -> str:
    """``repository`` as seen from the repository's root: ``""`` or ``sub/dir/``."""
    return local_git(repository, "rev-parse", "--show-prefix").decode("utf-8").strip("\n")


def changed_paths(repository: Path, base: str, head: str) -> list[str]:
    """Every path that differs, from the repository's root, whatever subdirectory is given."""
    raw = local_git(repository, *_DIFF, "--name-only", "--no-renames", "-z", base, head, "--")
    try:
        return sorted(name for name in raw.decode("utf-8").split("\0") if name)
    except UnicodeDecodeError as exc:
        raise _refuse("The change isn't supported: a file name isn't UTF-8.") from exc


def control_files(paths: list[str], contract_paths: list[str]) -> list[str]:
    """Changed paths that decide what is checked or allowed; an agent's change can't have them.

    ``contract_paths`` are the contract's own files and directories, such as ``checks``.
    """
    own = [name.strip("/").casefold() for name in contract_paths]
    found = []
    for path in paths:
        folded = path.casefold()
        *directories, name = folded.split("/")
        if (
            not CONTROL_DIRECTORIES.isdisjoint(directories)
            or name in CONTROL_FILES
            or name.endswith(".contract.md")
            or any(folded == item or folded.startswith(f"{item}/") for item in own)
        ):
            found.append(path)
    return found


def make_patch(repository: Path, base: str, head: str, target: Path) -> None:
    """Write the change from ``base`` to ``head`` as a patch the receipt can list file by file.

    ``repository`` may be a subdirectory: paths are then relative to it, and a
    change outside it is refused. So is anything a patch output can't hold.
    """
    prefix = directory_prefix(repository)
    paths = changed_paths(repository, base, head)
    if not paths:
        raise _refuse(f"The commit {head[:12]} changes nothing since {base[:12]}.")
    outside = [path for path in paths if not path.startswith(prefix)]
    if outside:
        raise _refuse(f"The change isn't supported: {outside[0]} is outside {prefix}")
    limit = ContractLimits().output_bytes
    try:
        raw = local_git(
            repository,
            *_DIFF,
            "-p",
            "--binary",
            "--full-index",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--relative",
            base,
            head,
            "--",
            maximum_bytes=limit,
        )
    except ContractError as exc:
        if exc.code != "git_output_limit":
            raise
        raise _refuse(
            f"The change isn't supported: its patch is larger than {limit >> 20} MiB."
        ) from exc
    for section in re.split(rb"^(?=diff --git )", raw, flags=re.MULTILINE)[1:]:
        files = patches.parse(section)
        if (
            not files
            or patches.unsafe(files[0].path)
            or (files[0].old is None and files[0].mode != "100644")
        ):
            header = section.split(b"\n", 1)[0].decode("utf-8", "backslashreplace")
            reason = next(
                (text for pattern, text in _UNSUPPORTED if re.search(rb"(?m)^" + pattern, section)),
                "a text encoding or file name",
            )
            raise _refuse(
                f"The change isn't supported: {reason}, in {header[len('diff --git ') :]}"
            )
    if sorted(prefix + item.path for item in patches.parse(raw) or ()) != paths:
        raise _refuse("The change isn't supported: its patch doesn't list every changed file.")
    target.write_bytes(raw)
