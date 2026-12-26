"""Which packages of an APM lock a packaged factory uses, and which only the project does.

The lock names one parent for each package, but it can have several. So this follows what
APM followed: the ``apm.yml`` of each installed package. A package counts as the project's
own only if the project's packages lead to it and the factory's don't. Any doubt keeps it
with the factory, where another version of it changes the fingerprint.
"""

import posixpath
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..deps.lockfile import LockedDependency, LockFile
from ..models.dependency.reference import DependencyReference
from .imports import read_project_manifest
from .models import ContractError, ContractLimits, FactoryPackages, ImportedSkill
from .native_integrity import verify_inventory_package


def plain(name: str) -> str:
    """A name with its spaces and unusual characters escaped: no name can look like a line."""
    return re.sub(
        r"[^A-Za-z0-9._/@#+:=-]",
        lambda found: "".join(
            f"\\x{byte:02x}" for byte in found[0].encode("utf-8", "surrogateescape")
        ),
        name,
    )


@dataclass(frozen=True)
class _Inventory:
    lock: LockFile
    root: Path  # the folder that holds apm_modules
    limits: ContractLimits
    verified: frozenset[str]  # packages whose bytes this plan has already compared with the lock
    read: dict[str, tuple[list[LockedDependency], str]] = field(default_factory=dict)

    def place(self, dep: LockedDependency) -> Path:
        return dep.to_dependency_ref().get_install_path(self.root / "apm_modules")

    def children(self, dep: LockedDependency) -> tuple[list[LockedDependency], str]:
        """What APM installs for this package, and why that may not be all.

        APM ignores a package's devDependencies.
        """
        key = dep.get_unique_key()
        if key not in self.read:
            self.read[key] = self._read(key, dep)
        return self.read[key]

    def _read(self, key: str, dep: LockedDependency) -> tuple[list[LockedDependency], str]:
        place, found = self.place(dep), []
        try:
            if key not in self.verified and dep.source != "local":
                verify_inventory_package(self.root, dep, self.lock)
            if not (place / "apm.yml").exists() and (place / "SKILL.md").is_file():
                return found, ""
            manifest, _, _ = read_project_manifest(place, self.limits)
        except (ContractError, OSError):
            return found, f"{plain(key)} isn't installed as its lock says, or can't be read"
        for declared in (manifest.dependencies or {}).get("apm", []):
            if declared.is_local and dep.source == "local":
                child = self._beside(key, declared.local_path)
            else:
                child = self.lock.get_dependency(_key(dep, declared))
            if child is None:
                said = plain(declared.local_path or declared.get_unique_key())
                return found, f"the lock doesn't show what {plain(key)} means by {said}"
            found.append(child)
        return found, ""

    def _beside(self, parent: str, path: str | None) -> LockedDependency | None:
        """A folder that a package in a folder names."""
        for dep in self.lock.get_all_dependencies():
            if (dep.source, dep.declaring_parent, dep.local_path) == ("local", parent, path):
                return dep
        return None

    def walk(self, start: Iterable[LockedDependency]) -> tuple[set[str], str]:
        """These packages and all that they lead to, and the first doubt on the way."""
        found: set[str] = set()
        doubt, pending = "", list(start)
        while pending:
            dep = pending.pop()
            if dep.get_unique_key() in found:
                continue
            found.add(dep.get_unique_key())
            children, unknown = self.children(dep)
            pending.extend(children)
            doubt = doubt or unknown
        return found, doubt


def _key(parent: LockedDependency, declared: DependencyReference) -> str:
    """The lock's key for a declared package. APM turns a path in a Git package into one, too."""
    if declared.is_parent_repo_inheritance:
        path = declared.virtual_path
    elif declared.is_local:
        path = posixpath.normpath(
            posixpath.join(
                parent.virtual_path or "", (declared.local_path or "").replace("\\", "/")
            )
        )
        path = None if path == "." else path
    else:
        return declared.get_unique_key()
    return replace(
        parent.to_dependency_ref(), virtual_path=path, is_virtual=path is not None
    ).get_unique_key()


def factory_packages(
    lock: LockFile,
    root: Path,
    factory: Path,
    imports: tuple[ImportedSkill, ...],
    limits: ContractLimits,
) -> FactoryPackages:
    """Split the lock of ``root`` for the factory that is installed in the folder ``factory``."""
    dependencies = {dep.get_unique_key(): dep for dep in lock.get_all_dependencies()}
    selected = {skill.lock_identity for skill in imports}
    itself = {
        key
        for key, dep in dependencies.items()
        if dep.to_dependency_ref().get_install_path(root / "apm_modules").resolve() == factory
    }
    if len(itself) != 1:
        return FactoryPackages(
            None, tuple(sorted(dependencies)), "the lock doesn't show the factory"
        )
    inventory = _Inventory(lock, root, limits, frozenset(itself | selected))
    used, doubt = inventory.walk(dependencies[key] for key in itself | selected)
    direct = [dep for key, dep in dependencies.items() if dep.depth == 1 and key not in itself]
    led, unexplained = inventory.walk(direct)
    if doubt:
        return FactoryPackages(None, tuple(sorted(led)), doubt)
    places = [inventory.place(dependencies[key]) for key in used]
    kept = {
        key
        for key, dep in dependencies.items()
        # A package installed inside a used one changes that one's folder.
        if key in used or key not in led or any(p in inventory.place(dep).parents for p in places)
    }
    return FactoryPackages(
        tuple(sorted(kept)),
        tuple(sorted(kept - (used - led))),
        unexplained if dependencies.keys() - used - led else "",
    )
