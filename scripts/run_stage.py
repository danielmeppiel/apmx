"""Stage a factory for .github/workflows/run.yml (produce and check jobs).

Standard library only: it runs with the runner's Python, without apmx's
dependencies.

    stage         Copy what apmx runs out of the caller's Git checkout (or the
                  target repository's tree, in platform mode). A local
                  factory directory is copied whole; for a package factory
                  (an APM package reference), the caller's workspace is copied
                  and apmx runs the package against it with --from. Exports
                  the base the run builds on (APMX_BASE_REPOSITORY and
                  APMX_BASE_COMMIT) for the receipt's provenance.
    request       Write the run's request text (REQUEST) into the run root.
    credentials   apmx CI only: the hermetic agent saw no credential-shaped
                  environment value, no Git credential and no .git directory.
    requirements  Install the factory's checks-requirements file into a fresh
                  virtualenv, whose python3 only the checks use.
    verify        Require the installed requirements file to be the one the
                  receipt's factory definition records.
    package       Package the receipt of record (apmx-receipt: the bundle,
                  evidence and outputs) and a code-only delivery (apmx-delivery:
                  the delivered files at their repository paths, plus
                  .apmx-deleted listing the files the factory deleted and, if
                  there are any, .apmx-executable listing new executable files).

apmx refuses native runs inside a Git repository with remotes (fail-closed
no-policy prerequisite), so the factory or workspace runs from a copy. The copy
is a Git repository without remotes that tracks every file, so that a
.gitignore line can't hide one from the checks.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

_REPOSITORY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_GITHUB = re.compile(
    r"^(?:https://)?(?:github\.com/)?(?P<owner>[A-Za-z0-9-]+)/(?P<repo>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?(?P<path>(?:/[A-Za-z0-9._-]+)*)(?:#(?P<ref>[A-Za-z0-9._/-]+))?$"
)


class StageError(Exception):
    pass


def _inside(root: Path, relative: str, what: str) -> Path:
    parts = PurePosixPath(relative).parts
    if PurePosixPath(relative).is_absolute() or ".." in parts:
        raise StageError(f"{what} must be a relative path inside the factory: {relative}")
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise StageError(f"{what} must be a relative path inside the factory: {relative}")
    return path


def _env(**values: str) -> None:
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as stream:
        for key, value in values.items():
            if "\n" in value:
                raise StageError(f"{key} contains a newline")
            stream.write(f"{key}={value}\n")


def base(repository: str, commit: str) -> dict[str, str]:
    """The repository and commit the run builds on, as recorded in its provenance."""
    if not _REPOSITORY.fullmatch(repository) or ".." in repository:
        raise StageError(f"base repository must be owner/name: {repository!r}")
    if not _COMMIT.fullmatch(commit):
        raise StageError(f"base commit must be a 40-hex commit SHA: {commit!r}")
    return {"APMX_BASE_REPOSITORY": repository, "APMX_BASE_COMMIT": commit}


def _copy(source: Path, root: Path) -> None:
    shutil.copytree(source, root, ignore=shutil.ignore_patterns(".git", ".apm"))
    _git("init", "--quiet", cwd=root)
    _git("add", "--all", "--force", ".", cwd=root)


def stage(
    caller: Path, factory: str, workspace: str, temp: Path, target: bool = False
) -> dict[str, str]:
    """Copy the factory (local) or the workspace (package) and describe the run."""
    if target and "#" not in factory:
        raise StageError(
            "with target-repository, factory must be a pinned package reference "
            f"(owner/repo[/path]#tag-or-commit), not a directory: {factory}"
        )
    local = _inside(caller, factory, "factory") if factory not in ("", ".") else caller.resolve()
    if local.is_dir():
        root = temp / "factory"
        _copy(local, root)
        return {"APMX_RUN_ROOT": str(root), "APMX_FACTORY_REF": "", "APMX_DELIVERY": factory}
    if "#" not in factory:
        raise StageError(
            f"factory is not a directory in this repository: {factory}. A package factory "
            "must pin its ref (owner/repo[/path]#tag-or-commit)."
        )
    source = _inside(caller, workspace, "workspace") if workspace not in ("", ".") else caller
    if not source.is_dir():
        raise StageError(f"workspace is not a directory in this repository: {workspace}")
    root = temp / "workspace"
    _copy(source, root)
    return {"APMX_RUN_ROOT": str(root), "APMX_FACTORY_REF": factory, "APMX_DELIVERY": workspace}


def request(root: Path, relative: str, text: str) -> Path:
    """Write the request text into the run root, where the factory reads its inputs."""
    path = _inside(root, relative, "request-file")
    if ".git" in path.relative_to(root.resolve()).parts:
        raise StageError(f"request-file is inside .git: {relative}")
    if path.is_dir():
        raise StageError(f"request-file is a directory: {relative}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    return path


def credentials(log: Path, caller: Path, home: Path, target: bool = False) -> int:
    """The hermetic agent's record: every invocation saw no credential; nothing to borrow on disk."""
    lines = log.read_text(encoding="ascii").splitlines() if log.is_file() else []
    if not lines:
        raise StageError(f"the hermetic agent recorded no environment in {log}")
    seen = sorted({name for line in lines for name in json.loads(line)})
    if seen:
        raise StageError(f"the agent's environment held credentials: {', '.join(seen)}")
    if target and (caller / ".git").exists():
        raise StageError(f"{caller} is a Git checkout of the target; it must be a plain tree")
    for config in (caller / ".git/config", home / ".gitconfig", home / ".git-credentials"):
        if config.is_file() and re.search(
            r"extraheader|x-access-token|gh[pousr]_",
            config.read_text(encoding="utf-8"),
            re.IGNORECASE,
        ):
            raise StageError(f"{config} holds a GitHub credential")
    return len(lines)


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.DEVNULL)


def package_file(ref: str, relative: str, scratch: Path) -> Path:
    """Fetch one file of a GitHub package at its ref (the ref apmx resolves too)."""
    match = _GITHUB.match(ref)
    if not match:
        raise StageError(
            "checks-requirements with a package factory needs a GitHub package reference "
            f"(owner/repo[/path][#ref]): {ref}"
        )
    clone = scratch / "package"
    clone.mkdir(parents=True)
    _git("init", "--quiet", cwd=clone)
    url = f"https://github.com/{match['owner']}/{match['repo']}.git"
    _git("fetch", "--quiet", "--depth", "1", url, match["ref"] or "HEAD", cwd=clone)
    _git("checkout", "--quiet", "FETCH_HEAD", cwd=clone)
    package = clone / match["path"].lstrip("/") if match["path"] else clone
    return _inside(package, relative, "checks-requirements")


def requirements(root: Path, ref: str, relative: str, temp: Path) -> Path:
    """Install the requirements file into a fresh venv; return the file installed."""
    if ref:
        target = temp / "checks-requirements.txt"
        with tempfile.TemporaryDirectory(dir=temp) as scratch:
            source = package_file(ref, relative, Path(scratch))
            if not source.is_file():
                raise StageError(f"checks-requirements is not a file in {ref}: {relative}")
            shutil.copyfile(source, target)
    else:
        target = _inside(root, relative, "checks-requirements")
        if not target.is_file():
            raise StageError(f"checks-requirements is not a file inside the factory: {relative}")
    venv = temp / "checks-python"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    args = ["--disable-pip-version-check", "--no-input", "--quiet", "-r", str(target)]
    if "--hash=" in target.read_text(encoding="utf-8"):
        args.append("--require-hashes")
    # Installing a package can run its code, so it is contained like a check.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from apmx.contracts.containment import contained

    install, env = contained((str(venv / "bin/python"), "-m", "pip", "install", *args), venv)
    subprocess.run(install, env=env, check=True)
    return target


def _statements(bundle: Path) -> list[dict]:
    return [
        json.loads(base64.b64decode(json.loads(line)["payload"]))
        for line in bundle.read_bytes().splitlines()
    ]


def _definition(bundle: Path) -> tuple[str, dict]:
    """The factory definition digest and document (from evidence/, checked by its name)."""
    factory = _statements(bundle)[0]["predicate"]["buildDefinition"]["externalParameters"]
    digest = factory["factory"]["definition"]["sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise StageError("the receipt names no factory definition digest")
    raw = (bundle.parent / "evidence/sha256" / digest).read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise StageError("the receipt's definition evidence does not match its digest")
    return digest, json.loads(raw)


def verify(receipt: Path, relative: str, installed: Path) -> str:
    """The installed file must be the checker resource the definition records."""
    _, definition = _definition(receipt)
    recorded = {
        resource["sha256"]
        for stage_ in definition["stages"]
        for resource in stage_["resources"]
        if resource["relative_path"] == PurePosixPath(relative).as_posix()
    }
    actual = hashlib.sha256(installed.read_bytes()).hexdigest()
    if not recorded:
        raise StageError(
            f"checks-requirements {relative} is not a checker resource of this factory "
            "definition (resources are the files under checks/)"
        )
    if recorded != {actual}:
        raise StageError(
            f"checks-requirements {relative} (sha256:{actual[:12]}..) is not the file the "
            "factory definition records; the package ref moved during the run"
        )
    return actual


def _prefix(delivery: str) -> str:
    value = delivery.strip().strip("/")
    if value in ("", "."):
        return ""
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise StageError(f"unsafe delivery directory: {delivery}")
    return value + "/"


def package(
    root: Path, delivery: str, output: Path, request_file: str | None = None
) -> dict[str, str]:
    """apmx-receipt and a code-only apmx-delivery from the receipt of record.

    A ``request_file`` that was written over the base must be among the inputs
    the receipt names: otherwise it says less than what the checks saw.
    """
    found = sorted(root.glob(".apm/*/*/receipt.intoto.jsonl"))
    if len(found) != 1:
        raise StageError(f"expected one receipt of record under {root}/.apm, found {len(found)}")
    bundle = found[0]
    receipt = output / "receipt"
    receipt.mkdir(parents=True)
    shutil.copyfile(bundle, receipt / "receipt.intoto.jsonl")
    for name in ("evidence", "outputs"):
        shutil.copytree(bundle.parent / name, receipt / name)
    statements = _statements(bundle)
    provenance = statements[0]["predicate"]["buildDefinition"]
    if request_file is not None:
        digest = hashlib.sha256((root / request_file).read_bytes()).hexdigest()
        if not any(
            (item.get("annotations") or {}).get("apmx.role") == "input"
            and item["name"] == PurePosixPath(request_file).as_posix()
            and item["digest"]["sha256"] == digest
            for item in provenance["resolvedDependencies"]
        ):
            raise StageError(f"no contract lists {request_file} in its needs, so it isn't recorded")
    prefix = _prefix(delivery)
    tree = output / "delivery"
    tree.mkdir(parents=True)
    shutil.copytree(
        bundle.parent / "outputs", tree / prefix if prefix else tree, dirs_exist_ok=True
    )
    changes = receipt / "evidence/sha256" / statements[0]["subject"][0]["digest"]["sha256"]
    files = [json.loads(line) for line in changes.read_bytes().splitlines()]
    deleted = [prefix + item["path"] for item in files if item["after"] is None]
    executable = [
        prefix + item["path"]
        for item in files
        if item["after"] and item["after"][0] == "100755" != (item["before"] or [""])[0]
    ]
    if any("\n" in path for path in deleted + executable):
        raise StageError("a deleted or executable path contains a newline")
    (tree / ".apmx-deleted").write_text("".join(f"{path}\n" for path in deleted), encoding="utf-8")
    if executable:
        listing = "".join(f"{path}\n" for path in executable)
        (tree / ".apmx-executable").write_text(listing, encoding="utf-8")
    digest, _ = _definition(bundle)
    return {
        "definition": digest,
        "receipt": hashlib.sha256((receipt / "receipt.intoto.jsonl").read_bytes()).hexdigest(),
        # Never empty: GitHub can drop a job output, and that must not mean the root.
        "prefix": prefix or ".",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    staging = commands.add_parser("stage")
    staging.add_argument("--caller", type=Path, required=True)
    staging.add_argument("--factory", required=True)
    staging.add_argument("--workspace", default=".")
    staging.add_argument("--target", action="store_true")
    staging.add_argument("--base-repository", required=True)
    staging.add_argument("--base-commit", required=True)
    requesting = commands.add_parser("request")
    requesting.add_argument("--file", required=True)
    auditing = commands.add_parser("credentials")
    auditing.add_argument("--log", type=Path, required=True)
    auditing.add_argument("--caller", type=Path, required=True)
    auditing.add_argument("--target", action="store_true")
    installing = commands.add_parser("requirements")
    installing.add_argument("--file", required=True)
    checking = commands.add_parser("verify")
    checking.add_argument("--receipt", type=Path, required=True)
    checking.add_argument("--file", required=True)
    packaging = commands.add_parser("package")
    packaging.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    temp = Path(os.environ["RUNNER_TEMP"])
    try:
        if args.command == "stage":
            values = stage(args.caller, args.factory, args.workspace, temp, args.target)
            values.update(base(args.base_repository, args.base_commit))
            _env(**values)
            kind = (
                "package " + values["APMX_FACTORY_REF"] if values["APMX_FACTORY_REF"] else "local"
            )
            print(f"Factory: {kind}; running in {values['APMX_RUN_ROOT']}")
            print(f"Base: {values['APMX_BASE_REPOSITORY']}@{values['APMX_BASE_COMMIT']}")
        elif args.command == "credentials":
            count = credentials(args.log, args.caller, Path.home(), args.target)
            print(f"[+] the agent saw no credential in {count} invocations; no .git, no Git token")
        elif args.command == "request":
            root = Path(os.environ["APMX_RUN_ROOT"])
            written = request(root, args.file, os.environ.get("REQUEST", ""))
            print(f"Wrote the request to {written.relative_to(root.resolve())}")
        elif args.command == "requirements":
            root = Path(os.environ["APMX_RUN_ROOT"])
            installed = requirements(root, os.environ.get("APMX_FACTORY_REF", ""), args.file, temp)
            _env(
                APMX_CHECKS_REQUIREMENTS=str(installed),
                APMX_CHECKS_PATH=str(temp / "checks-python/bin"),
            )
            print(f"Installed {args.file} into a fresh virtualenv for the checks")
        elif args.command == "verify":
            digest = verify(args.receipt, args.file, Path(os.environ["APMX_CHECKS_REQUIREMENTS"]))
            print(f"{args.file} sha256:{digest[:12]}.. is the factory definition's own file")
        else:
            values = package(
                Path(os.environ["APMX_RUN_ROOT"]),
                os.environ.get("APMX_DELIVERY", "."),
                args.output,
                os.environ.get("REQUEST_FILE") or None,
            )
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
                for key, value in values.items():
                    stream.write(f"{key}={value}\n")
            print(
                f"Receipt of record sha256:{values['receipt'][:12]}.. (definition "
                f"sha256:{values['definition'][:12]}..); delivery under '{values['prefix']}'"
            )
    except (StageError, subprocess.CalledProcessError, OSError, ValueError, KeyError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
