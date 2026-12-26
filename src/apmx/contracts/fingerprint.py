"""The factory's fingerprint before a run, or why it isn't known yet.

It is the definition digest that a finished run's receipt has. Both come from
``evidence.definition``: here with the plan's facts, there with the record's.
"""

from dataclasses import dataclass
from pathlib import Path

from ..deps.lockfile import LockFile
from ..utils.github_host import is_full_commit_sha
from . import evidence, records
from .factory_packages import plain
from .imports import read_lock
from .models import ContractError, FileEntry, LeafPlan
from .workspace import SELECTION_SCHEMA

Stages = tuple[tuple[LeafPlan, tuple[FileEntry, ...]], ...]


@dataclass(frozen=True)
class Fingerprint:
    sha256: str | None = None
    doubts: tuple[str, ...] = ()  # why a later run may have another one, or none
    package: bool = False
    files: tuple[str, ...] = ()  # the project's own files that decide it
    packages: tuple[str, ...] = ()
    shared: tuple[str, ...] = ()  # those of them that the project brings, too
    others: tuple[str, ...] = ()  # the project's packages that are not in it
    unclear: str = ""  # why APMX can't tell them all apart, so that more of them are in it


def planned(stages: Stages) -> Fingerprint:
    """The fingerprint of these admitted contracts, in the order in which they run."""
    first = stages[0][0]
    source = first.source
    package = source is not None and source.package_ref is not None
    local = package and source.assurance == "observed-local-source"
    if local and not first.apm_backend:
        return Fingerprint(
            doubts=("The package is a local folder, which has no commit. Give a Git package.",)
        )
    imports_root = first.imports_root or first.project_root
    lock, digest = read_lock(imports_root)
    if digest != first.lock_digest:
        raise ContractError("The APM lock changed. Plan again.", code="plan_changed")
    # A run lets APM install what this preview reads from where it is installed already.
    installs = package or any(plan.contract.imports for plan, _ in stages)
    if lock and not installs:
        return Fingerprint(
            doubts=(
                (
                    "This folder has an APM lock, but no contract imports anything from it. "
                    "A run would write no receipt."
                ),
            )
        )
    entries = []
    for plan, inventory in stages:
        baseline = {"files": inventory, "selection_schema": SELECTION_SCHEMA}
        facts = records._json_value({**records.plan_facts(plan), "baseline": baseline})
        entries.append((plan.contract, facts))
    everything = {dep.get_unique_key() for dep in lock.get_all_dependencies()} if lock else set()
    splits = [plan.packages for plan, _ in stages]
    unclear = next((split.doubt for split in splits if split.doubt), "")
    used = everything if any(split.keys is None for split in splits) else set()
    used = used.union(*(split.keys or () for split in splits))
    kept, _ = read_lock(first.project_root)
    shared = {key for split in splits for key in split.shared}
    if package and kept:  # Its lock decides what a branch or a tag stands for.
        shared |= {
            key
            for key in used
            if kept.get_dependency(key)
            and not is_full_commit_sha(lock.get_dependency(key).resolved_ref or "")
        }
    doubts = _doubts(stages, imports_root / "apm_modules", kept, lock, used)
    if unclear and not first.apm_backend:
        doubts += (f"{unclear}. Run apm install in this project.",)
    return Fingerprint(
        evidence.digest(evidence.definition(entries, lock)),
        doubts,
        package,
        _files(stages, package, bool(shared), lock),
        *(tuple(map(plain, sorted(keys))) for keys in (used, shared, everything - used)),
        unclear if shared else "",
    )


def _doubts(
    stages: Stages, modules: Path, kept: LockFile | None, lock: LockFile | None, used: set[str]
) -> tuple[str, ...]:
    """What isn't fixed by a commit: a later run can resolve it to something else."""
    found = []
    dependencies = lock.get_all_dependencies() if lock else []
    roots = {dep.to_dependency_ref().get_install_path(modules) for dep in dependencies}
    for dep in dependencies:
        key, ref = dep.get_unique_key(), dep.resolved_ref or ""
        name = plain(key)
        if key not in used:
            continue
        if dep.source == "local":
            found.append(f"{plain(dep.name or key)} is a local folder, which has no commit.")
        elif dep.source == "registry":
            found.append(f"{name} is from a registry. Registry packages have no number yet.")
        elif not is_full_commit_sha(ref) and not (kept and kept.get_dependency(key)):
            commit = plain(dep.resolved_commit or "")
            advice = (
                f"use {name}#{commit}"
                if dep.depth == 1
                else "ask the package's author to name it, or lock it in your project"
            )
            found.append(
                f"{name}{'#' if ref else ''}{plain(ref)} isn't a full commit, so it can move. "
                f"It is {commit} now: {advice}."
            )
    if not stages[0][0].apm_backend:
        for skill in dict.fromkeys(skill for plan, _ in stages for skill in plan.imported_skills):
            owners = [path for path in roots if skill.source_path.is_relative_to(path)]
            root = max(owners, key=lambda path: len(path.parts))
            inside = any(path != root and path.is_relative_to(root) for path in roots)
            if inside and not skill.managed_metadata:
                found.append(f"{plain(skill.name)} was installed by another version of APM.")
    return tuple(found)


def _files(stages: Stages, package: bool, shared: bool, lock: LockFile | None) -> tuple[str, ...]:
    """The files of the project that decide the fingerprint."""
    root = stages[0][0].project_root
    names = set()
    if not package:
        for plan, inventory in stages:
            if plan.source is None:
                names.add(plan.contract.path.relative_to(root).as_posix())
            names |= {
                item.relative_path for item in inventory if item.relative_path.startswith("checks/")
            }
    if shared if package else lock:
        manifests = ("apm.yml", "apm.lock.yaml", "apm.lock")
        names |= {name for name in manifests if (root / name).exists()}
    return tuple(map(plain, sorted(names)))
