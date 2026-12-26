"""Every checked delivery of a factory with imports gets a receipt that ``apmx audit`` accepts."""

import json
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_apmx import _package, _skill, caller, producer
from test_audit import (
    _audit,
    _lines,
    _no_ambient_policy_or_pull_request,
    _rows,
    needs_backend,
)

from apmx.audit import verifier
from apmx.cli import main
from apmx.contracts import evidence
from apmx.deps.lockfile import LockedDependency, LockFile
from apmx.install import apm_backend
from apmx.models.dependency.reference import DependencyReference
from apmx.utils.content_hash import compute_package_hash

__all__ = ["_no_ambient_policy_or_pull_request", "caller", "producer"]
pytestmark = [pytest.mark.component, needs_backend]
COMMIT = "b" * 40


def _import(root: Path, *names: str) -> None:
    contract = root / "job.contract.md"
    contract.write_text(
        contract.read_text().replace("imports: [style]", f"imports: {json.dumps(names)}")
    )


def _run(*selection: str) -> Path:
    result = CliRunner().invoke(main, [*selection, "--on", "copilot", "--allow-host-access"])
    assert result.exit_code == 0, result.output
    return next(Path.cwd().glob(".apm/*/*/receipt.intoto.jsonl"))


@pytest.fixture
def one_repository(tmp_path, monkeypatch) -> None:
    """Stands in for APM's downloads: a factory whose two skills lie in its own folder."""
    job = _package(tmp_path / "job", imports=True)
    (job / "apm.yml").write_text("name: packaged-job\nversion: 1.0.0\n")
    (job / "skills").mkdir()
    _import(job, "style", "tone")
    for name in ("style", "tone"):
        _skill(job / "skills" / name)
        for file in ("apm.yml", "SKILL.md"):
            path = job / "skills" / name / file
            path.write_text(path.read_text().replace("name: style", f"name: {name}"))

    def acquire(stage, *, package_ref=None, **_):
        (stage / "apm.yml").write_text(
            f"name: x\nversion: 1.0.0\ndependencies: {{apm: ['{package_ref}']}}\n"
        )
        lock = LockFile()
        for folder in ("", "skills/style", "skills/tone"):
            dependency = DependencyReference.parse(f"org/job/{folder}".rstrip("/") + f"#{COMMIT}")
            place = dependency.get_install_path(stage / "apm_modules")
            if not folder:
                shutil.copytree(job, place)
            locked = LockedDependency.from_dependency_ref(
                dependency,
                COMMIT,
                depth=2 if folder else 1,
                resolved_by="org/job" if folder else None,
            )
            locked.content_hash = compute_package_hash(job / folder)
            lock.add_dependency(locked)
            if folder:
                pin = {"schema_version": 1, "resolved_commit": COMMIT}
                (place / ".apm-pin").write_text(json.dumps(pin))
        lock.write(stage / "apm.lock.yaml")
        return apm_backend.backend_identity(apm_backend.locate_backend())

    monkeypatch.setattr(apm_backend, "install", acquire)
    monkeypatch.setattr(apm_backend, "resolve", acquire)


def test_skills_in_the_factorys_own_repository_get_a_receipt(
    caller, producer, one_repository, tmp_path
) -> None:
    selection = ("--from", f"org/job#{COMMIT}")
    preview = CliRunner().invoke(main, [*selection, "--on", "copilot", "--plan"]).output
    receipt = _run(*selection)
    parsed, failure = verifier.inspect(receipt)
    assert failure is None, failure
    assert preview.splitlines()[-1] == f"Fingerprint  sha256:{parsed.definition_sha256}"
    name = f"pkg:generic/job@{COMMIT}"
    assert {item["bomRef"] for item in parsed.bindings} == {
        f"{name}#skills/style",
        f"{name}#skills/tone",
    }
    assert {item["purl"] for item in parsed.bindings} == {name}
    again = evidence.export_package(receipt.parent / "record.json", tmp_path / "again")
    assert verifier.inspect(again)[0].definition_sha256 == parsed.definition_sha256


@pytest.fixture
def imported(caller, tmp_path):
    """Run a contract in ``caller`` that imports from the package folder ../tools."""

    def run(*names: str, change=lambda package: None) -> Path:
        shutil.copytree(_package(tmp_path / "job", imports=True), caller, dirs_exist_ok=True)
        _import(caller, *names)
        package = tmp_path / "tools"
        _skill(package)
        change(package)
        (caller / "apm.yml").write_text(
            "name: caller\nversion: 1.0.0\ndependencies:\n  apm: [../tools]\n"
        )
        return _run("job.contract.md")

    return run


def _several(package: Path) -> None:
    (package / "SKILL.md").unlink()
    for name in ("first", "second"):
        (package / "skills" / name).mkdir(parents=True)
        (package / "skills" / name / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {name} skill\n---\nBe {name}.\n"
        )


@pytest.mark.parametrize("change", [lambda package: None, _several], ids=["one", "several"])
def test_the_audit_finds_a_skill_whatever_its_folder_is_called(imported, producer, change) -> None:
    result = _audit(imported("style", change=change))
    assert result.exit_code == 0, result.output
    assert _rows(result.output)["Dependencies"].startswith("[+]")


@pytest.mark.parametrize("lie", ["changed", "left-out"])
def test_the_audit_refuses_an_import_that_its_package_does_not_have(
    imported, producer, lie
) -> None:
    """The receipt agrees with itself. Only the reinstalled package can show the lie."""
    receipt = imported("style", change=_several)
    parsed, _ = verifier.inspect(receipt)
    first, _ = (item["bodySha256"] for item in parsed.bindings)
    statements = _lines(receipt)
    build = statements[0]["predicate"]["buildDefinition"]
    dependencies = build["resolvedDependencies"]
    (entry,) = [item for item in dependencies if item["digest"].get("sha256") == first]
    if lie == "changed":
        entry["digest"]["sha256"] = "0" * 64
    else:
        dependencies.remove(entry)
    receipt.chmod(0o600)
    receipt.write_bytes(verifier.bundle_bytes(statements))
    shutil.rmtree(receipt.parent / "evidence")
    result = _audit(receipt)
    assert result.exit_code == 1, result.output
    assert "reinstalled skill style does not match" in _rows(result.output)["Dependencies"]
