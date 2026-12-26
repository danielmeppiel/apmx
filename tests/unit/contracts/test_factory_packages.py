"""The fingerprint of a packaged factory covers the factory and what it uses, checks included."""

import json
import shlex
import shutil
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_apmx import _package, _skill, caller
from test_audit import _no_ambient_policy_or_pull_request
from test_check import _receipts
from test_fingerprint import COMMIT, _manifest, _plan, _planned, _refused, _run, agent, apm

from apmx.audit import verifier
from apmx.cli import main
from apmx.contracts.factory_packages import factory_packages
from apmx.contracts.models import ContractLimits
from apmx.deps.lockfile import LockedDependency, LockFile
from apmx.models.dependency.reference import DependencyReference
from apmx.utils.content_hash import compute_package_hash

__all__ = ["_no_ambient_policy_or_pull_request", "agent", "apm", "caller"]
pytestmark = pytest.mark.component
OTHER = "c" * 40
JOB = ("--from", f"org/job#{COMMIT}")
TOOL = ".agents/skills/{}/scripts/tool.py"


def _said(text: str) -> str:
    return " ".join(text.split())


def _tool(package: Path, passes: str = "raise SystemExit(0)\n") -> None:
    """A script that comes with a skill, for a check to run."""
    (package / "scripts").mkdir(exist_ok=True)
    (package / "scripts/tool.py").write_text(passes)


def _check(job: Path, name: str, command: str, imports: str = "style") -> None:
    contract = job / "job.contract.md"
    contract.write_text(
        f"---\nneeds: notes.md\nproduces: result.txt\nimports: [{imports}]\n"
        f"verify:\n  {name}: {json.dumps(command)}\n---\nWrite result.txt from notes.md.\n"
    )


@pytest.fixture
def factory(caller, tmp_path, apm) -> Path:
    """org/job, whose check runs a script of org/style, which needs org/deep."""
    job, style = tmp_path / "job", tmp_path / "style"
    _tool(style)
    (style / "apm.yml").write_text(_manifest("style", f"org/deep#{COMMIT}"))
    _skill(tmp_path / "deep")
    (tmp_path / "deep/apm.yml").write_text("name: deep\nversion: 1.0.0\n")
    skill = tmp_path / "deep/SKILL.md"
    skill.write_text(skill.read_text().replace("name: style", "name: deep"))
    _tool(tmp_path / "deep")
    _check(job, "uses-tool", f"{shlex.quote(sys.executable)} {TOOL.format('style')}")
    return tmp_path


def _project(caller: Path, *needs: str) -> None:
    (caller / "apm.yml").write_text(_manifest("shop", *needs))


def _change(factory: Path, caller: Path, kind: str) -> None:
    job, python = factory / "job", shlex.quote(sys.executable)
    run = f"{python} {TOOL.format('style')}"
    if kind == "command":
        _check(job, "uses-tool", f"{run} --strict")
    elif kind == "name":
        _check(job, "used-tool", run)
    elif kind == "byte":
        with (job / "checks/check.py").open("a") as check:
            check.write(" ")
    elif kind == "direct":
        _tool(factory / "style", "raise SystemExit(0) \n")
    elif kind == "indirect":
        _tool(factory / "deep", "raise SystemExit(0) \n")
    else:
        name = "style" if kind == "replaced" else "deep"
        shutil.copytree(factory / name, factory / f"{name}@{OTHER}")
        _tool(factory / f"{name}@{OTHER}", "raise SystemExit(0) \n")
        _project(caller, f"org/{name}#{OTHER}")


@pytest.mark.parametrize("both", [False, True], ids=["style", "style-and-deep"])
@pytest.mark.parametrize(
    "kind", ["command", "name", "byte", "direct", "indirect", "replaced", "replaced-indirect"]
)
def test_every_way_to_change_a_check_changes_the_number(factory, caller, kind, both) -> None:
    """A package counts whether or not a contract imports it."""
    if both:
        command = f"{shlex.quote(sys.executable)} {TOOL.format('deep')}"
        _check(factory / "job", "uses-tool", command, "style, deep")
    before = _planned(*JOB)
    _change(factory, caller, kind)
    after = _planned(*JOB)
    assert after != before
    if kind in ("indirect", "replaced-indirect"):
        assert _run(caller, *JOB) == after


def test_the_projects_unrelated_packages_are_listed_but_do_not_count(factory, caller) -> None:
    before = _planned(*JOB)
    assert "Nothing of this project is in it." in _said(_plan(*JOB))
    _package(factory / "own")
    (factory / "own/apm.yml").write_text(_manifest("own", "org/more#main"))
    _package(factory / "more")
    _project(caller, "org/own#main")
    text = _said(_plan(*JOB))
    assert text.endswith(f"Fingerprint sha256:{before}")
    assert "Packages in it: org/deep, org/job, org/style." in text
    assert "only this project uses them: org/more, org/own. The receipt lists them." in text
    assert "can still read files that they put into this project." in text
    assert _run(caller, *JOB) == before
    (receipt,) = _receipts(caller)
    names = {item["name"] for item in verifier.inspect(receipt)[0].bom["components"]}
    assert {"org/own", "org/more"} <= names
    audit = CliRunner().invoke(main, ["audit", "--offline"])
    assert audit.exit_code == 0, audit.output
    assert "5 APM dependencies (2 only the project's)" in audit.output
    explained = CliRunner().invoke(main, ["audit", "--explain", "dependencies"]).output
    assert "project      org/own  only the project uses it: not in the definition" in explained


def test_a_package_with_two_parents_stays_in(factory, caller) -> None:
    """The lock names the project's package as the only parent of org/deep."""
    before = _planned(*JOB)
    _package(factory / "own")
    for ref in (COMMIT, OTHER):
        (factory / "own/apm.yml").write_text(_manifest("own", f"org/deep#{ref}"))
        _project(caller, "org/own#main")
        text = _said(_plan(*JOB))
        assert "apm.yml it brings org/deep, which the number covers." in text
        assert (before in text) is (ref == COMMIT)


def test_the_projects_lock_decides_what_a_branch_means(factory, caller, apm) -> None:
    """The project has the factory installed, and its lock keeps org/deep where it was."""
    (factory / "style/apm.yml").write_text(_manifest("style", "org/deep#main"))
    _refused(_plan(*JOB), "org/deep#main isn't a full commit, so it can move.")
    _project(caller, f"org/job#{COMMIT}")
    apm(caller)
    text = _said(_plan(*JOB))
    assert "with apm.lock.yaml, apm.yml it brings org/deep, which the number covers." in text
    assert "Nothing of this project" not in text and "Fingerprint sha256:" in text


def test_a_project_package_that_fulfils_an_import_counts(factory, caller) -> None:
    before = _planned(*JOB)
    shutil.copytree(factory / "style", factory / "mine")
    _project(caller, f"org/mine#{COMMIT}")
    text = _said(_plan(*JOB))
    assert "apm.yml it brings org/deep, org/mine, which the number covers." in text
    assert before not in text and "only this project" not in text


def test_a_doubt_keeps_every_package_in(factory, caller, apm, monkeypatch) -> None:
    from apmx.install import apm_backend

    def unclear(stage, **options):
        backend = apm(stage, **options)
        lock = LockFile.read(stage / "apm.lock.yaml")
        del lock.dependencies["org/deep"]
        lock.write(stage / "apm.lock.yaml")
        return backend

    _package(factory / "own")
    _project(caller, f"org/own#{COMMIT}")
    monkeypatch.setattr(apm_backend, "resolve", unclear)
    text = _said(_plan(*JOB))
    assert "This project decides it, too: the lock doesn't show what org/style means" in text
    assert "Packages in it: org/job, org/own, org/style." in text


@pytest.mark.parametrize("name", ["deep", "own"], ids=["the-factorys", "the-projects"])
def test_a_changed_installed_package_gives_no_number(factory, caller, apm, name) -> None:
    """The preview reads what the project has installed. A run would install it again."""
    _package(factory / "own")
    (factory / "own/apm.yml").write_text(_manifest("own", "org/more#main"))
    _package(factory / "more")
    everywhere = _planned(*JOB)
    _project(caller, f"org/job#{COMMIT}", "org/own#main")
    apm(caller)
    assert _planned(*JOB) == everywhere
    (caller / f"apm_modules/org/{name}/apm.yml").write_text(_manifest(name))
    _refused(_plan(*JOB), "isn't installed as its lock says, or can't be read. Run apm install")


@pytest.mark.parametrize("planning", [True, False])
def test_a_package_does_not_run_beside_the_projects_own_checks(factory, caller, planning) -> None:
    (caller / "checks").mkdir()
    before = _planned(*JOB)  # An empty folder is nothing.
    (caller / "checks/unrelated.txt").write_text("x\n")
    options = ["--plan"] if planning else ["--allow-host-access"]
    result = CliRunner().invoke(main, [*JOB, "--on", "copilot", *options])
    assert result.exit_code == 22, result.output
    assert "Package checks or reserved _apmx_source collide with caller content." in _said(
        result.output
    )
    assert before not in result.output and not _receipts(caller)


def test_paths_inside_a_git_package_are_followed(tmp_path) -> None:
    """APM installs them as packages of the same repository."""
    root, lock = tmp_path / "stage", LockFile()

    def install(ref: str, depth: int, manifest: str) -> Path:
        dependency = DependencyReference.parse(ref)
        place = dependency.get_install_path(root / "apm_modules")
        place.mkdir(parents=True)
        (place / "apm.yml").write_text(manifest)
        locked = LockedDependency.from_dependency_ref(
            dependency, COMMIT, depth=depth, resolved_by=None if depth == 1 else "org/mono"
        )
        locked.content_hash = compute_package_hash(place)
        lock.add_dependency(locked)
        return place

    parent = "name: a\nversion: 1.0.0\ndependencies:\n  apm: [{git: parent, path: skills/b}]\n"
    factory = install(f"org/mono/factories/a#{COMMIT}", 1, parent)
    install(f"org/mono/skills/b#{COMMIT}", 2, _manifest("b", "../c"))
    install(f"org/mono/skills/c#{COMMIT}", 3, _manifest("c"))
    install(f"org/mono/skills/own#{COMMIT}", 1, _manifest("own"))
    packages = factory_packages(lock, root, factory.resolve(), (), ContractLimits())
    assert packages.doubt == "" and packages.shared == ()
    assert packages.keys == tuple(
        f"org/mono/{name}" for name in ("factories/a", "skills/b", "skills/c")
    )
