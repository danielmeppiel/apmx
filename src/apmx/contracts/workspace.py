"""Exact byte capture and independent assessment copies for a single leaf."""

import hashlib
import json
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from pathlib import Path, PurePosixPath

from ..utils.file_capture import capture_path_stat, open_readonly_nofollow
from ..utils.path_security import (
    PathTraversalError,
    is_link_or_reparse,
    validate_path_segments,
)
from .context_layout import context_directory, is_native_skill_path
from .models import (
    Artifact,
    ArtifactSet,
    ArtifactView,
    BaselineSnapshot,
    CapturedInput,
    ContractError,
    FileEntry,
    LeafPlan,
    ProjectSnapshot,
    RepairContext,
    RetainedInput,
    RunResult,
    artifact_files,
)
from .process import local_git

SELECTION_SCHEMA = "apmx-project-selection/1"
EXCLUDED_DIRECTORIES = frozenset(
    {
        ".git",
        ".apm",
        "apm_modules",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        ".nox",
        "_apmx_source",
        "_apmx_context",
    }
)


def _path(root: Path, name: str) -> Path:
    target = root / name
    try:
        validate_path_segments(name, reject_empty=True, context="contract snapshot")
    except PathTraversalError as exc:
        raise ContractError(
            f"Snapshot path leaves its allowed directory: {name}", code="unsafe_snapshot_path"
        ) from exc
    # Without a link and without "..", a path below root can't lead out of it. Checked on plain
    # text, because this runs many times for each file of a large project.
    parts = name.split("/") if os.name != "nt" else name.replace("\\", "/").split("/")
    current = str(root)
    linked = is_link_or_reparse(current) or (os.name == "nt" and not target.is_relative_to(root))
    for part in parts:
        current = f"{current}{os.sep}{part}"
        linked = linked or is_link_or_reparse(current)
    if linked:
        raise ContractError(
            f"Snapshot path contains a symlink: {name}", code="unsafe_snapshot_path"
        )
    return target


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


# Every step proves again that nothing changed. The system sets a file's change time and no
# program can choose it, so a file whose identity is the same isn't read again.
_known: dict[tuple[int, int, int, int, int], str] = {}
_SETTLED_NS = 2_000_000_000


def forget_files() -> None:
    """A program that ran may still have written through memory it had mapped: read again."""
    _known.clear()


def _open(root: Path, name: str, maximum: int | None, use: Callable[[bytes], object]) -> FileEntry:
    """Read without following a link, in pieces, and refuse a file that changes meanwhile."""
    path = _path(root, name)
    digest = hashlib.sha256()
    with os.fdopen(open_readonly_nofollow(path), "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode) or (maximum is not None and before.st_size > maximum):
            raise ContractError(
                f"Expected a bounded regular file: {name}", code="snapshot_file_limit"
            )
        size = 0
        while size <= before.st_size and (chunk := source.read(1024 * 1024)):
            size += len(chunk)
            digest.update(chunk)
            use(chunk)
        after = os.fstat(source.fileno())
        named = capture_path_stat(path)
    identity = _identity(before)
    if size != before.st_size or identity != _identity(after) or identity != _identity(named):
        raise ContractError(f"File changed during capture: {name}", code="source_changed")
    found = digest.hexdigest()
    # Windows has no change time, and a very recent one could hide a second write.
    if os.name != "nt" and time.time_ns() - before.st_ctime_ns > _SETTLED_NS:
        _known[identity] = found
    return FileEntry(name, found, size, stat.S_IMODE(after.st_mode) & 0o777)


def _read(root: Path, name: str, maximum: int | None = None) -> tuple[bytes, FileEntry]:
    data = bytearray()
    entry = _open(root, name, maximum, data.extend)
    return bytes(data), entry


def _entry(root: Path, name: str) -> FileEntry:
    """What a file is, without keeping its bytes."""
    info = os.lstat(_path(root, name))
    if found := _known.get(_identity(info)):
        return FileEntry(name, found, info.st_size, stat.S_IMODE(info.st_mode) & 0o777)
    return _open(root, name, None, len)


def _tree(root: Path) -> Iterator[tuple[str, FileEntry | None]]:
    """Everything below root, each folder read once: a file's identity, None for a folder."""
    pending = [""]
    while pending:
        inside = pending.pop()
        with os.scandir(root / inside) as found:
            for item in found:
                name = f"{inside}{item.name}"
                info = item.stat(follow_symlinks=False)
                if item.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ContractError(
                        f"Snapshot path contains a symlink: {name}", code="unsafe_snapshot_path"
                    )
                if stat.S_ISDIR(info.st_mode):
                    pending.append(f"{name}/")
                    yield name, None
                elif digest := _known.get(_identity(info)):
                    mode = stat.S_IMODE(info.st_mode) & 0o777
                    yield name, FileEntry(name, digest, info.st_size, mode)
                else:
                    yield name, _open(root, name, None, len)


def _folders(names: Iterable[str]) -> set[str]:
    """Every folder that these paths need."""
    found: set[str] = set()
    for name in names:
        while (name := name.rpartition("/")[0]) and name not in found:
            found.add(name)
    return found


def _digest(entries: tuple[FileEntry, ...]) -> str:
    content = [[item.relative_path, item.sha256, item.size, item.mode] for item in entries]
    return hashlib.sha256(json.dumps(content, separators=(",", ":")).encode("utf-8")).hexdigest()


def artifact_inventory_digest(files: tuple[Artifact, ...]) -> str:
    """Bind sorted path/hash/size entries with the canonical retained read-only mode."""
    return _digest(
        tuple(
            FileEntry(item.relative_path, item.sha256, item.size, 0o400)
            for item in sorted(files, key=lambda item: item.relative_path)
        )
    )


def inspect_retained_log(run_directory: Path, maximum_bytes: int) -> FileEntry:
    """Read the finalized bounded transcript through the exact-byte authority."""
    return _read(run_directory, "transcript.log", maximum_bytes)[1]


def _git_marker(root: Path) -> Path | None:
    return next(
        (parent / ".git" for parent in (root, *root.parents) if (parent / ".git").exists()), None
    )


def _resource_name(name: str) -> bool:
    folded = name.casefold()
    return (
        folded.startswith("checks/")
        or folded.endswith(".contract.md")
        or folded in {"apm.yml", "apm.lock", "apm.lock.yaml"}
    )


def _application_name(name: str) -> bool:
    return (
        not _resource_name(name)
        and not is_native_skill_path(name)
        and EXCLUDED_DIRECTORIES.isdisjoint(name.casefold().split("/"))
    )


def project_inventory(plan: LeafPlan, entries: tuple[FileEntry, ...]) -> tuple[FileEntry, ...]:
    supplied = {binding.artifact.relative_path for binding in plan.input_bindings}
    return tuple(
        entry
        for entry in entries
        if _application_name(entry.relative_path) and entry.relative_path not in supplied
    )


def validate_project(snapshot: ProjectSnapshot, root: Path) -> None:
    names = [entry.relative_path for entry in snapshot.files]
    if (
        snapshot.schema != SELECTION_SCHEMA
        or snapshot.root.name != "project"
        or snapshot.root.parent.parent
        not in (root / ".apm/chains", root / ".apm/runs", root / ".apm/controllers")
        or any(not _application_name(entry.relative_path) for entry in snapshot.files)
        or names != sorted(names)
        or len({name.casefold() for name in names}) != len(names)
    ):
        raise ContractError("Invalid original project capture.", code="baseline_changed")
    try:
        inspect_artifact_view(ArtifactView(snapshot.root, snapshot.files, snapshot.digest, ()))
    except (ContractError, OSError) as exc:
        raise ContractError("Original project capture changed.", code="baseline_changed") from exc


def capture_project(plan: LeafPlan, directory: Path) -> ProjectSnapshot:
    """Freeze application bytes once; source/check/import identities remain separately admitted."""
    captures = [
        CapturedInput(plan.project_root, name, _entry(plan.project_root, name))
        for name in _project_names(plan)
    ]
    files = tuple(item.entry for item in captures)
    if len({entry.relative_path.casefold() for entry in files}) != len(files):
        raise ContractError("Case-colliding snapshot paths are unsupported.")
    root = directory / "project"
    root.mkdir(mode=0o700)
    _copy_captures(tuple(captures), root)
    snapshot = ProjectSnapshot(root, files, _digest(files), _original_head(plan.project_root))
    validate_project(snapshot, plan.project_root)
    return snapshot


def _project_names(plan: LeafPlan) -> tuple[str, ...]:
    """Select working bytes with Git's project-local ignore parser, never a new glob DSL."""
    if plan.project_snapshot is not None:
        validate_project(plan.project_snapshot, plan.project_root)
        return tuple(entry.relative_path for entry in plan.project_snapshot.files)
    root = plan.project_root
    from .imports import read_lock

    excluded_roots = []
    lock, _ = read_lock(plan.imports_root or root, plan.limits)
    if lock:
        for dependency in lock.dependencies.values():
            if dependency.source == "local":
                origin = Path(dependency.anchored_local_path or dependency.local_path or "")
                if not origin.is_absolute():
                    origin = root / origin
                origin = origin.resolve()
                if origin.is_relative_to(root) and origin != root:
                    excluded_roots.append(origin)
    if plan.source and plan.source.original_root:
        excluded_roots.append(plan.source.original_root)
    produced = {name.casefold() for name in (*plan.chain_outputs, *plan.contract.outputs)}
    names: set[str] = set()

    def decode(encoded: bytes) -> str:
        try:
            return encoded.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ContractError(
                "Project paths must be UTF-8.", code="unsafe_snapshot_path"
            ) from exc

    def select(name: str) -> None:
        if (
            not EXCLUDED_DIRECTORIES.isdisjoint(name.casefold().split("/"))
            or is_native_skill_path(name)
            or name.casefold() in produced
        ):
            return
        path = _path(root, name.rstrip("/"))
        if any(path.is_relative_to(excluded) for excluded in excluded_roots):
            return
        if name.endswith("/") or path.is_dir():
            raise ContractError(
                f"Nested repositories and submodules are unsupported: {name}",
                code="unsupported_project_entry",
            )
        if path.exists() and not _resource_name(name):
            names.add(name)

    if _git_marker(root) is not None:
        for line in local_git(root, "ls-files", "--stage", "-z", "--", ".").split(b"\0"):
            if not line:
                continue
            metadata, encoded = line.split(b"\t", 1)
            name = decode(encoded)
            if metadata.split()[0] == b"160000":
                raise ContractError("Git submodules are unsupported in captured baselines.")
            select(name)
    # A disposable index makes Git/non-Git consumers use the same local .gitignore
    # semantics, without global excludes, parent-project rules or writes to the caller.
    with tempfile.TemporaryDirectory(prefix="apmx-selection-") as temporary:
        selection = Path(temporary)
        template = selection / "template"
        template.mkdir()
        local_git(selection, "init", "--bare", "--quiet", f"--template={template}")
        listing = local_git(
            root,
            f"--git-dir={selection}",
            f"--work-tree={root}",
            "ls-files",
            "--others",
            "-z",
            "--exclude-per-directory=.gitignore",
            *(f"--exclude={name}/" for name in sorted(EXCLUDED_DIRECTORIES)),
            "--",
            ".",
        )
        for encoded in listing.split(b"\0"):
            if encoded:
                select(decode(encoded))
    return tuple(sorted(names))


def _selected_names(plan: LeafPlan) -> tuple[str, ...]:
    root = plan.project_root
    names = set(_project_names(plan))
    supplied = {
        *plan.deferred_inputs,
        *(item.artifact.relative_path for item in plan.input_bindings),
    }
    for name in plan.contract.needs:
        if name in supplied:
            continue
        if is_native_skill_path(name):
            raise ContractError(
                "Inputs cannot activate project skills; declare skill packages in imports instead.",
                code="source_collision",
            )
        if any(part.casefold() in EXCLUDED_DIRECTORIES for part in PurePosixPath(name).parts) or (
            name not in names and not _resource_name(name)
        ):
            raise ContractError(
                f"Required input is excluded from project capture: {name}", code="excluded_input"
            )
        names.add(name)
    if plan.source is None:
        names.add(plan.contract.path.relative_to(root).as_posix())
    for name in ("apm.yml", "apm.lock.yaml", "apm.lock"):
        if (root / name).exists():
            names.add(name)
    names.update(_check_names(root))
    produced = {name.casefold() for name in (*plan.chain_outputs, *plan.contract.outputs)}
    names = {name for name in names if name.casefold() not in produced}
    names.difference_update(plan.deferred_inputs)
    names.difference_update(binding.artifact.relative_path for binding in plan.input_bindings)
    if len({name.casefold() for name in names}) != len(names):
        raise ContractError("Case-colliding snapshot paths are unsupported.")
    return tuple(sorted(names))


def _check_names(root: Path) -> tuple[str, ...]:
    names = []
    checks = _path(root, "checks")
    if checks.exists():
        if not checks.is_dir():
            raise ContractError("The checks resource bundle must be a directory.")
        for path in checks.rglob("*"):
            name = path.relative_to(root).as_posix()
            path = _path(root, name)
            if not path.is_dir():
                names.append(name)
    return tuple(sorted(names))


def _capture_mapping(plan: LeafPlan) -> tuple[CapturedInput, ...]:
    """Own caller/package mapping and collision admission for inspection and copy."""
    selected = [
        (
            plan.project_snapshot.root
            if plan.project_snapshot is not None and _application_name(name)
            else plan.project_root,
            name,
            name,
        )
        for name in _selected_names(plan)
    ]
    from .records import validate_binding

    for binding in plan.input_bindings:
        validate_binding(binding, plan.project_root, plan.limits)
        artifact = binding.artifact
        selected.append((artifact.path.parent, artifact.path.name, artifact.relative_path))
    if plan.imported_skills:
        if any(child.name.casefold() == "_apmx_context" for child in plan.project_root.iterdir()):
            raise ContractError(
                "Reserved _apmx_context collides with caller content.", code="source_collision"
            )
        for index, context in enumerate(plan.imported_skills, start=1):
            base = context_directory(context, index)
            selected.append(
                (
                    context.source_path.parent,
                    context.source_path.name,
                    f"{base}/{context.source_path.name}",
                )
            )
            selected.extend(
                (context.source_path.parent, item.relative_path, f"{base}/{item.relative_path}")
                for item in context.resources
            )
    if plan.source is not None:
        from ..install.contract_source_validation import resource_root, validate_source

        validate_source(plan.source, plan.contract, limits=plan.limits)
        for child in plan.project_root.iterdir():
            if child.name.casefold() == "_apmx_source" or (
                child.name.casefold() == "checks"
                and (
                    child.name != "checks"
                    or child.is_symlink()
                    or not child.is_dir()
                    or any(child.iterdir())
                )
            ):
                raise ContractError(
                    "Package checks or reserved _apmx_source collide with caller content. "
                    "Use a caller directory without those resources.",
                    code="source_collision",
                )
        selected.append(
            (
                plan.source.root,
                plan.source.contract_relative_path,
                "_apmx_source/contract.contract.md",
            )
        )
        resources = resource_root(plan.source)
        selected.extend((resources, name, name) for name in _check_names(resources))
    destinations = {name.casefold() for _, _, name in selected}
    if len(destinations) != len(selected):
        raise ContractError(
            "Selected source destinations collide by case.", code="source_collision"
        )
    if not _folders(destinations).isdisjoint(destinations):
        raise ContractError(
            "Selected source destinations overlap or collide by case.", code="source_collision"
        )
    captures = [
        CapturedInput(root, original, replace(_entry(root, original), relative_path=name))
        for root, original, name in sorted(selected, key=lambda item: item[2])
    ]
    source = (
        "_apmx_source/contract.contract.md"
        if plan.source
        else plan.contract.path.relative_to(plan.project_root).as_posix()
    )
    expected = {source: plan.contract.source_digest}
    for index, context in enumerate(plan.imported_skills, start=1):
        base = context_directory(context, index)
        expected[f"{base}/{context.source_path.name}"] = context.source_digest
        expected.update({f"{base}/{item.relative_path}": item.sha256 for item in context.resources})
    if plan.source is None:
        expected["apm.yml"] = plan.manifest_digest
    if plan.source is None and plan.consumer_lock_digest is not None:
        lock_name = (
            "apm.lock.yaml" if (plan.project_root / "apm.lock.yaml").exists() else "apm.lock"
        )
        expected[lock_name] = plan.consumer_lock_digest
    for captured in captures:
        entry = captured.entry
        digest = expected.get(entry.relative_path)
        if digest is not None and digest != entry.sha256:
            raise ContractError("Planned source identity changed. Plan again.", code="plan_changed")
    if plan.source is not None:
        validate_source(plan.source, plan.contract, limits=plan.limits)
    return tuple(captures)


def inspect_workspace(plan: LeafPlan) -> tuple[FileEntry, ...]:
    """Read the implicit project and separately admitted resources without caller writes."""
    return tuple(captured.entry for captured in _capture_mapping(plan))


def capture_provenance(
    plan: LeafPlan, run_directory: Path
) -> tuple[dict[str, str], tuple[FileEntry, ...]]:
    """Retain exact selected source metadata before disposable acquisition ends."""
    from ..deps.lockfile import resolve_lockfile_path_for_read

    root = plan.source.root if plan.source else plan.project_root
    selected = [
        (
            root,
            plan.contract.path.relative_to(root).as_posix(),
            "contract.contract.md",
            plan.contract.source_digest,
        )
    ]
    if plan.manifest_digest is not None:
        selected.append((root, "apm.yml", "apm.yml", plan.manifest_digest))
    if plan.lock_digest is not None:
        imports_root = plan.imports_root or root
        lock = resolve_lockfile_path_for_read(imports_root, read_only=True)
        selected.append((imports_root, lock.name, lock.name, plan.lock_digest))
    if plan.imports_root and plan.imports_root != root:
        manifest = plan.imports_root / "apm.yml"
        if manifest.is_file():
            _, entry = _read(plan.imports_root, "apm.yml", plan.limits.source_bytes)
            selected.append((plan.imports_root, "apm.yml", "imports-apm.yml", entry.sha256))
    if plan.consumer_manifest_digest is not None:
        selected.append(
            (
                plan.project_root,
                "apm.yml",
                "consumer-apm.yml",
                plan.consumer_manifest_digest,
            )
        )
    if plan.consumer_lock_digest is not None:
        lock = resolve_lockfile_path_for_read(plan.project_root, read_only=True)
        selected.append(
            (
                plan.project_root,
                lock.name,
                "consumer-apm.lock.yaml",
                plan.consumer_lock_digest,
            )
        )
    if plan.source and plan.source.imports_root and plan.source.imports_root != plan.imports_root:
        lock = resolve_lockfile_path_for_read(plan.source.imports_root, read_only=True)
        if lock.is_file():
            _, entry = _read(plan.source.imports_root, lock.name)
            selected.append(
                (
                    plan.source.imports_root,
                    lock.name,
                    "package-resolution-apm.lock.yaml",
                    entry.sha256,
                )
            )
    destination = run_directory / "source"
    destination.mkdir(mode=0o700)
    retained = {}
    identities = []
    for selected_root, original, name, expected in selected:
        raw, entry = _read(selected_root, original)
        if entry.sha256 != expected:
            raise ContractError("Source changed before provenance capture.", code="plan_changed")
        entry = replace(entry, relative_path=name, mode=0o400)
        _write(destination, entry, raw)
        identities.append(entry)
        retained[name] = str(destination / name)
    if plan.source:
        for name, raw in (
            ("original-apm.yml", plan.source.original_manifest),
            ("original-apm.lock.yaml", plan.source.original_lock),
        ):
            if raw is not None:
                entry = FileEntry(name, hashlib.sha256(raw).hexdigest(), len(raw), 0o400)
                _write(destination, entry, raw)
                identities.append(entry)
                retained[name] = str(destination / name)
    for index, skill in enumerate(plan.imported_skills, start=1):
        name = f"import-{index}.{'SKILL.md' if skill.kind == 'skill' else 'instructions.md'}"
        raw = skill.content.encode("utf-8")
        if hashlib.sha256(raw).hexdigest() != skill.source_digest:
            raise ContractError("Imported skill evidence changed.", code="import_drift")
        entry = FileEntry(name, skill.source_digest, len(raw), 0o400)
        _write(destination, entry, raw)
        identities.append(entry)
        retained[name] = str(destination / name)
    return retained, tuple(identities)


def _write(root: Path, entry: FileEntry, data: bytes) -> None:
    destination = _path(root, entry.relative_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as target:
        target.write(data)
    destination.chmod(entry.mode)


def _copy_entries(source: Path, destination: Path, entries: tuple[FileEntry, ...]) -> None:
    _copy_captures(
        tuple(CapturedInput(source, entry.relative_path, entry) for entry in entries),
        destination,
    )


def _copy_captures(
    captures: tuple[CapturedInput, ...],
    destination: Path,
    *,
    readonly: bool = False,
) -> tuple[FileEntry, ...]:
    """One exact-copy authority for leaf baselines, assessments and aggregate views."""
    entries = []
    for captured in captures:
        entry = captured.entry
        target = _path(destination, entry.relative_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as copy:
            observed = _open(
                captured.source_root, captured.source_relative_path, entry.size, copy.write
            )
        if replace(observed, relative_path=entry.relative_path) != entry:
            raise ContractError("Captured source identity changed.", code="baseline_changed")
        if readonly:
            entry = replace(entry, mode=entry.mode & 0o555)
        target.chmod(entry.mode)
        entries.append(entry)
    return tuple(entries)


def _initialize_git(root: Path, template: Path) -> str:
    local_git(root, "init", "--quiet", f"--template={template}")
    info = root / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text(
        "* -text -filter -ident -working-tree-encoding\n", encoding="ascii"
    )
    local_git(root, "add", "--all", "--force", "--", ".")
    local_git(root, "commit", "--quiet", "--allow-empty", "-m", "Captured contract baseline")
    return local_git(root, "rev-parse", "HEAD").decode("ascii").strip()


def _original_head(root: Path) -> str | None:
    if _git_marker(root) is None:
        return None
    refs = local_git(root, "rev-parse", "--verify", "--quiet", "HEAD", accepted_codes=(0, 1))
    return refs.decode("ascii").strip() or None


def capture_workspace(
    plan: LeafPlan, run_directory: Path, worktree: Path | None = None
) -> BaselineSnapshot:
    """Materialize the admitted effective tree, and a fresh producer copy without a worktree."""
    captures = _capture_mapping(plan)
    entries = tuple(captured.entry for captured in captures)
    if plan.deferred_inputs:
        raise ContractError("Preview dependencies cannot be executed.", code="unresolved_inputs")
    if plan.input_inventory is not None and entries != plan.input_inventory:
        raise ContractError("Admitted input or resource bytes changed.", code="plan_changed")
    baseline = run_directory / "baseline"
    producer = worktree or run_directory / "producer"
    baseline.mkdir(mode=0o700)
    _copy_captures(captures, baseline)
    if worktree is None:
        producer.mkdir(mode=0o700)
        _copy_entries(baseline, producer, entries)
    template = run_directory / "git-template"
    template.mkdir(mode=0o700)
    original_head = (
        plan.project_snapshot.original_head
        if plan.project_snapshot is not None
        else _original_head(plan.project_root)
    )
    head = _initialize_git(baseline, template)
    if worktree is None:
        shutil.copytree(baseline / ".git", producer / ".git")
    from .records import validate_binding

    for binding in plan.input_bindings:
        validate_binding(binding, plan.project_root, plan.limits)
    resources = tuple(entry for entry in entries if entry.relative_path.startswith("checks/"))
    return BaselineSnapshot(
        baseline,
        producer,
        entries,
        _digest(entries),
        original_head,
        head,
        _digest(resources),
        SELECTION_SCHEMA,
        _digest(project_inventory(plan, entries)),
    )


def inspect_artifact_view(view: ArtifactView) -> None:
    """Verify the published projection against its recorded identities."""
    _path(view.root.parent, view.root.name)
    if _digest(view.files) != view.digest:
        raise ContractError("Aggregate artifact manifest changed.", code="artifact_view_changed")
    wanted = {entry.relative_path.casefold(): entry for entry in view.files}
    folders = _folders(wanted)
    found = 0
    for name, entry in _tree(view.root):
        expected = wanted.get(name.casefold())
        if name.casefold() not in folders if entry is None else expected is None:
            raise ContractError(
                "Aggregate view contains an unrecorded path.", code="artifact_view_changed"
            )
        if entry is not None:
            found += 1
            if replace(entry, relative_path=expected.relative_path) != expected:
                break
    else:
        if found == len(view.files):
            return
    raise ContractError("Aggregate artifact bytes changed.", code="artifact_view_changed")


def prepare_repair_context(
    plan: LeafPlan, snapshot: BaselineSnapshot, context: RepairContext
) -> BaselineSnapshot:
    """Copy rejected references into protected state, never into the captured baseline."""
    from .records import validate_binding

    if context.previous:
        target = snapshot.producer / ".apm" / "repair"
        target.mkdir(parents=True, mode=0o700)
        for binding in context.previous:
            validate_binding(binding, plan.project_root, plan.limits)
            artifact = binding.artifact
            raw, entry = _read(artifact.path.parent, artifact.path.name, artifact.size)
            if entry.sha256 != artifact.sha256 or entry.size != artifact.size:
                raise ContractError("Repair reference changed.", code="artifact_changed")
            _write(target, replace(entry, relative_path=artifact.relative_path, mode=0o400), raw)
            validate_binding(binding, plan.project_root, plan.limits)
    return replace(snapshot, repair=context)


def capture_chain_view(
    directory: Path,
    completed: tuple[tuple[LeafPlan, RunResult], ...],
    bindings: tuple[RetainedInput, ...],
) -> ArtifactView:
    """Project only admitted outputs and captured root inputs/checks, never caller files."""
    from .records import validate_binding

    if not completed or sum(len(artifact_files(result.artifact)) for _, result in completed) != len(
        bindings
    ):
        raise ContractError(
            "Aggregate view requires every selected leaf's admission.", code="incomplete_chain"
        )
    selected: dict[str, CapturedInput] = {}

    def select(captured: CapturedInput) -> None:
        name = captured.entry.relative_path
        previous = selected.get(name)
        if previous is not None and previous.entry != captured.entry:
            raise ContractError("Aggregate source identities disagree.", code="source_collision")
        selected.setdefault(name, captured)

    remaining = list(bindings)
    for plan, result in completed:
        receipts = tuple(
            item for item in remaining if item.record_path.parent == result.run_directory
        )
        if tuple(item.artifact for item in receipts) != artifact_files(result.artifact):
            raise ContractError(
                "Aggregate leaf receipt differs from its result.", code="invalid_binding"
            )
        for binding in receipts:
            validate_binding(binding, plan.project_root, plan.limits)
            remaining.remove(binding)
        if plan.deferred_inputs or plan.input_inventory is None:
            raise ContractError(
                "Aggregate inputs must have been captured.", code="unresolved_inputs"
            )
        roots = set(plan.contract.needs) - set(plan.chain_outputs)
        baseline = result.run_directory / "baseline"
        for entry in plan.input_inventory:
            if (
                entry.relative_path in roots
                or entry.relative_path.startswith("checks/")
                or (
                    _application_name(entry.relative_path)
                    and entry.relative_path not in plan.chain_outputs
                )
            ):
                select(CapturedInput(baseline, entry.relative_path, entry))
        origin = result.run_directory / "artifacts"
        for artifact in artifact_files(result.artifact):
            entry = _entry(origin, artifact.relative_path)
            if (entry.sha256, entry.size) != (artifact.sha256, artifact.size):
                raise ContractError("Assessed aggregate output changed.", code="artifact_changed")
            select(CapturedInput(origin, artifact.relative_path, entry))
    names = {name.casefold() for name in selected}
    if len(names) != len(selected) or not _folders(names).isdisjoint(names):
        raise ContractError("Aggregate artifact paths collide.", code="source_collision")
    pending = _path(directory, "artifacts.pending")
    destination = _path(directory, "artifacts")
    if destination.exists():
        raise ContractError("Aggregate artifacts already exist.", code="artifact_view_collision")
    pending.mkdir(mode=0o700)
    captures = tuple(selected[name] for name in sorted(selected))
    entries = _copy_captures(captures, pending, readonly=True)
    view = ArtifactView(pending, entries, _digest(entries), captures)
    inspect_artifact_view(view)
    for binding in bindings:
        validate_binding(binding, completed[0][0].project_root, completed[0][0].limits)
    _path(directory, destination.name)
    if destination.exists():
        raise ContractError(
            "Aggregate artifacts appeared during capture.", code="artifact_view_collision"
        )
    pending.rename(destination)
    return replace(view, root=destination)


def capture_output(
    snapshot: BaselineSnapshot,
    declared_path: str | tuple[str, ...],
    run_directory: Path,
) -> Artifact | ArtifactSet | None:
    """Publish a complete opaque delivery atomically, never a partial output set."""
    names = (declared_path,) if isinstance(declared_path, str) else declared_path
    captured = []
    for name in names:
        if not _path(snapshot.producer, name).exists():
            return None
        raw, entry = _read(snapshot.producer, name)
        captured.append((raw, replace(entry, mode=0o400)))
    pending = _path(run_directory, "artifacts.pending")
    output_root = _path(run_directory, "artifacts")
    if output_root.exists() or pending.exists():
        raise ContractError("Artifact publication paths already exist.", code="artifact_collision")
    pending.mkdir(mode=0o700)
    for raw, entry in captured:
        _write(pending, entry, raw)
        observed = _entry(pending, entry.relative_path)
        if (observed.sha256, observed.size) != (entry.sha256, entry.size):
            raise ContractError("Artifact changed during publication.", code="artifact_changed")
    if _path(run_directory, "artifacts").exists():
        raise ContractError("Artifact publication destination appeared.", code="artifact_collision")
    pending.rename(output_root)
    files = tuple(
        Artifact(
            entry.relative_path,
            output_root / entry.relative_path,
            entry.sha256,
            entry.size,
        )
        for _, entry in captured
    )
    return (
        files[0]
        if isinstance(declared_path, str)
        else ArtifactSet(files, artifact_inventory_digest(files))
    )


def prepare_check_workspace(
    snapshot: BaselineSnapshot,
    artifact: Artifact | ArtifactSet,
    run_directory: Path,
    check_name: str,
) -> Path:
    """Fresh baseline plus captured bytes; never apply candidate patches here."""
    parent = run_directory / "assessments"
    parent.mkdir(exist_ok=True, mode=0o700)
    root = _path(parent, check_name)
    root.mkdir(mode=0o700)
    _copy_entries(snapshot.root, root, snapshot.files)
    shutil.copytree(snapshot.root / ".git", root / ".git", symlinks=False)
    for item in artifact_files(artifact):
        data, observed = _read(item.path.parent, item.path.name, item.size)
        if observed.sha256 != item.sha256 or observed.size != item.size:
            raise ContractError("Captured output identity changed.", code="artifact_changed")
        _write(root, FileEntry(item.relative_path, item.sha256, item.size, 0o400), data)
    return root


def verify_check_integrity(
    snapshot: BaselineSnapshot, artifact: Artifact | ArtifactSet, check_workspace: Path
) -> bool:
    """Check supplied identities; no claim against same-user mutation-and-restore."""
    try:
        for item in artifact_files(artifact):
            captured = _entry(item.path.parent, item.path.name)
            subject = _entry(check_workspace, item.relative_path)
            if any(
                entry.sha256 != item.sha256 or entry.size != item.size
                for entry in (captured, subject)
            ):
                return False
        for expected in snapshot.files:
            if (
                expected.relative_path.startswith("checks/")
                and _entry(check_workspace, expected.relative_path) != expected
            ):
                return False
        return True
    except (OSError, ContractError):
        return False
