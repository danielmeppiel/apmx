"""The factory's fingerprint before a run, or why it isn't known yet.

It is the definition digest that a finished run's receipt has. Both come from
``evidence.definition``: here with the plan's facts, there with the record's.
"""

import re
from dataclasses import dataclass
from pathlib import Path

from ..deps.lockfile import LockFile
from ..utils.github_host import is_full_commit_sha
from . import evidence, records
from .imports import read_lock, read_project_manifest
from .models import ContractError, FileEntry, LeafPlan
from .workspace import SELECTION_SCHEMA


@dataclass(frozen=True)
class Fingerprint:
    sha256: str | None = None
    doubts: tuple[str, ...] = ()  # why a later run may have another one, or none
    package: bool = False
    files: tuple[str, ...] = ()  # the project's own files that decide it
    packages: tuple[str, ...] = ()


def _plain(name: str) -> str:
    """A name with its spaces and unusual characters escaped: no name can look like a line."""
    return re.sub(
        r"[^A-Za-z0-9._/@#+:=-]",
        lambda found: "".join(
            f"\\x{byte:02x}" for byte in found[0].encode("utf-8", "surrogateescape")
        ),
        name,
    )


def planned(stages: tuple[tuple[LeafPlan, tuple[FileEntry, ...]], ...]) -> Fingerprint:
    """The fingerprint of these admitted contracts, in the order in which they run."""
    first = stages[0][0]
    source, limits = first.source, first.limits
    package = source is not None and source.package_ref is not None
    local = package and source.assurance == "observed-local-source"
    if local and not first.apm_backend:
        return Fingerprint(
            doubts=("The package is a local folder, which has no commit. Give a Git package.",)
        )
    imports_root = first.imports_root or first.project_root
    lock, digest = read_lock(imports_root, limits)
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
    dependencies = evidence.lock_dependencies(lock) if lock else []
    kept, _ = read_lock(first.project_root, limits)
    files, packages = _project(stages, package, kept, lock)
    return Fingerprint(
        evidence.digest(evidence.definition(entries, dependencies)),
        _doubts(first, imports_root / "apm_modules", kept, lock),
        package,
        files,
        packages,
    )


def _doubts(
    first: LeafPlan, modules: Path, kept: LockFile | None, lock: LockFile | None
) -> tuple[str, ...]:
    """What isn't fixed by a commit: a later run can resolve it to something else."""
    found = []
    dependencies = lock.get_all_dependencies() if lock else []
    roots = {dep.to_dependency_ref().get_install_path(modules) for dep in dependencies}
    for dep in dependencies:
        key, ref = dep.get_unique_key(), dep.resolved_ref or ""
        name = _plain(key)
        if dep.source == "local":
            found.append(f"{_plain(dep.name or key)} is a local folder, which has no commit.")
        elif dep.source == "registry":
            found.append(f"{name} is from a registry. Registry packages have no number yet.")
        elif not is_full_commit_sha(ref) and not (kept and kept.get_dependency(key)):
            commit = _plain(dep.resolved_commit or "")
            advice = (
                f"use {name}#{commit}"
                if dep.depth == 1
                else "ask the package's author to name it, or lock it in your project"
            )
            found.append(
                f"{name}{'#' if ref else ''}{_plain(ref)} isn't a full commit, so it can move. "
                f"It is {commit} now: {advice}."
            )
    if not first.apm_backend:
        for skill in first.imported_skills:
            owners = [path for path in roots if skill.source_path.is_relative_to(path)]
            root = max(owners, key=lambda path: len(path.parts))
            inside = any(path != root and path.is_relative_to(root) for path in roots)
            if inside and not skill.managed_metadata:
                found.append(f"{_plain(skill.name)} was installed by another version of APM.")
    return tuple(found)


def _project(
    stages: tuple[tuple[LeafPlan, tuple[FileEntry, ...]], ...],
    package: bool,
    kept: LockFile | None,
    lock: LockFile | None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The files of the project that decide the fingerprint, and the packages they bring."""
    first = stages[0][0]
    root = first.project_root
    names = set()
    if first.source is None:
        for plan, inventory in stages:
            names.add(plan.contract.path.relative_to(root).as_posix())
            names |= {
                item.relative_path for item in inventory if item.relative_path.startswith("checks/")
            }
    manifest, _, _ = read_project_manifest(root, first.limits, allow_missing=True)
    declared = any(
        (section or {}).get("apm") for section in (manifest.dependencies, manifest.dev_dependencies)
    )
    if not kept and not (package and declared):
        return tuple(map(_plain, sorted(names))), ()
    names |= {name for name in ("apm.yml", "apm.lock.yaml", "apm.lock") if (root / name).exists()}
    packages = (dep.get_unique_key() for dep in lock.get_all_dependencies()) if lock else ()
    return tuple(map(_plain, sorted(names))), tuple(map(_plain, sorted(packages)))
