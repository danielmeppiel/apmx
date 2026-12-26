"""`--plan` names the fingerprint that the receipt of a run has, or says why it can't."""

import json
import re
import shlex
import shutil
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_apmx import _package, _skill, caller
from test_audit import _no_ambient_policy_or_pull_request
from test_check import _definition, _receipts
from test_logger_presentation import _terminal

from apmx.cli import main
from apmx.contracts import evidence, fingerprint, frontend, workspace
from apmx.contracts.models import ContractLimits, ProcessRequest
from apmx.core.contract_logger import ContractLogger
from apmx.deps.lockfile import LockedDependency, LockFile
from apmx.install import apm_backend
from apmx.models.dependency.reference import DependencyReference
from apmx.runtime.factory import RuntimeFactory
from apmx.utils.content_hash import compute_package_hash

__all__ = ["_no_ambient_policy_or_pull_request", "caller"]
pytestmark = pytest.mark.component
COMMIT = "b" * 40


@pytest.fixture(autouse=True)
def agent(monkeypatch) -> None:
    """Writes every output of its contract. No model."""
    real = RuntimeFactory.get_runtime_by_name

    class Agent:
        def build_contract_request(self, plan, snapshot, directory, *, timeout_seconds):
            script = (
                "from pathlib import Path\n"
                f"for name in {plan.contract.outputs!r}:\n"
                "    Path(name).write_bytes(Path('notes.md').read_bytes())\n"
                """print('{"type":"result","exitCode":0,"sessionId":"s","usage":{}}')\n"""
            )
            return ProcessRequest(
                (sys.executable, "-c", script), snapshot.producer, timeout_seconds
            )

    monkeypatch.setattr(
        RuntimeFactory,
        "get_runtime_by_name",
        staticmethod(lambda name, model=None: Agent() if name == "copilot" else real(name, model)),
    )


@pytest.fixture
def apm(tmp_path, monkeypatch):
    """Stands in for APM's downloads. org/NAME is the folder NAME; org/job needs org/style."""
    job = _package(tmp_path / "job", imports=True)
    (job / "apm.yml").write_text("name: packaged-job\nversion: 1.0.0\n")
    _skill(tmp_path / "style")

    def acquire(stage, *, package_ref=None, frozen=False, **_):
        if package_ref:
            (stage / "apm.yml").write_text(
                f"name: x\nversion: 1.0.0\ndependencies: {{apm: ['{package_ref}']}}\n"
            )
        asked = re.findall(r"org/\w+#\w+", (stage / "apm.yml").read_text())
        if any(ref.startswith("org/job#") for ref in asked):
            asked.append(f"org/style#{COMMIT}")
        lock = LockFile()
        for ref in dict.fromkeys(asked):
            dependency = DependencyReference.parse(ref)
            parent = "org/job" if ref == asked[-1] and len(asked) > 1 else None
            locked = LockedDependency.from_dependency_ref(
                dependency, COMMIT, depth=2 if parent else 1, resolved_by=parent
            )
            place = dependency.get_install_path(stage / "apm_modules")
            shutil.copytree(tmp_path / dependency.repo_url.split("/")[-1], place)
            locked.content_hash = compute_package_hash(place)
            lock.add_dependency(locked)
        if not frozen:
            lock.write(stage / "apm.lock.yaml")
        return apm_backend.backend_identity(apm_backend.locate_backend())

    monkeypatch.setattr(apm_backend, "install", acquire)
    monkeypatch.setattr(apm_backend, "resolve", acquire)
    return acquire


def _plan(*selection: str) -> str:
    result = CliRunner().invoke(main, [*selection, "--on", "copilot", "--plan"])
    assert result.exit_code == 0, result.output
    return result.output


def _planned(*selection: str) -> str:
    last = _plan(*selection).splitlines()[-1]
    return re.fullmatch(r"Fingerprint  sha256:([0-9a-f]{64})", last).group(1)


def _run(root: Path, *selection: str) -> str:
    options = ["--on", "copilot", "--allow-host-access", "--allow-unproven-inputs"]
    result = CliRunner().invoke(main, [*selection, *options])
    assert result.exit_code == 0, result.output
    (receipt,) = _receipts(root)
    return _definition(receipt)


def _with_skill(root: Path, apm) -> None:
    """A folder whose apm.yml names a skill by its commit, installed and locked."""
    contract = root / "job.contract.md"
    contract.write_text(contract.read_text().replace("verify:", "imports: [style]\nverify:", 1))
    (root / "apm.yml").write_text(
        f"name: job\nversion: 1.0.0\ndependencies: {{apm: ['org/style#{COMMIT}']}}\n"
    )
    apm(root)


@pytest.mark.parametrize("kind", ["one", "several", "skill", "package"])
def test_the_preview_names_the_fingerprint_of_the_receipt(caller, tmp_path, apm, kind) -> None:
    if kind == "package":
        root, selection = caller, ("--from", f"org/job#{COMMIT}")
    else:
        root = _package(tmp_path / "folder")
        selection = (str(root),)
    if kind == "several":
        command = shlex.join([sys.executable, "-c", "raise SystemExit(0)"])
        (root / "more.contract.md").write_text(
            "---\nneeds: result.txt\nproduces: more.txt\nbudget: {max_attempts: 2, max_seconds: 60}"
            f"\nverify:\n  any: {json.dumps(command)}\n---\nWrite more.txt.\n"
        )
    elif kind == "skill":
        _with_skill(root, apm)
    before = _planned(*selection)
    assert _run(root, *selection) == before


def test_one_byte_of_a_check_and_a_leftover_file_change_it(caller, tmp_path) -> None:
    root = _package(tmp_path / "folder")
    shutil.copytree(root, tmp_path / "copy")
    first = _planned(str(root))
    assert _planned(str(tmp_path / "copy")) == first
    text = _plan(str(root))
    assert "this folder's checks/check.py, job.contract.md." in " ".join(text.split())
    (root / "notes.md").write_text("Inputs count by name only.\n")
    assert _planned(str(root)) == first
    (root / "checks/left.pyc").write_bytes(b"")
    assert "checks/left.pyc" in _plan(str(root)) and _planned(str(root)) != first
    (root / "checks/left.pyc").unlink()
    with (root / "checks/check.py").open("a") as check:
        check.write(" ")
    assert _planned(str(root)) != first


def test_a_projects_own_packages_change_a_packages_fingerprint(caller, apm) -> None:
    selection = ("--from", f"org/job#{COMMIT}")
    everywhere = _planned(*selection)
    assert "No file of this project is in it" in _plan(*selection)
    (caller / "apm.yml").write_text("name: shop\nversion: 1.0.0\n")
    assert _planned(*selection) == everywhere
    (caller / "apm.yml").write_text(
        "name: shop\nversion: 1.0.0\ndependencies: {apm: ['org/own#v1']}\n"
    )
    _package(caller.parent / "own")
    apm(caller)
    text = " ".join(_plan(*selection).split())
    assert "This project decides it, too, with apm.lock.yaml, apm.yml." in text
    assert "Packages in it: org/job, org/own, org/style." in text
    assert everywhere not in text


def _refused(text: str, reason: str) -> None:
    assert "sha256:" not in text, text
    assert text.splitlines()[-1].startswith("Fingerprint  none:"), text
    assert reason in " ".join(text.split()), text


def test_no_fingerprint_that_a_later_run_may_not_have(caller, tmp_path, apm) -> None:
    _refused(_plan("--from", "org/job#v1"), f"It is {COMMIT} now: use org/job#{COMMIT}.")
    local = _package(tmp_path / "local")
    _refused(_plan("--from", str(local)), "The package is a local folder")


@pytest.mark.parametrize(
    "ref,source,reason",
    [
        ("v2", "git", "ask the package's author to name it, or lock it in your project"),
        (None, "registry", "Registry packages have no number yet."),
    ],
)
def test_the_way_out_for_a_packages_own_dependency(
    caller, apm, monkeypatch, ref, source, reason
) -> None:
    def moving(stage, **options):
        backend = apm(stage, **options)
        lock = LockFile.read(stage / "apm.lock.yaml")
        style = lock.get_dependency("org/style")
        style.resolved_ref, style.source = ref, source
        lock.write(stage / "apm.lock.yaml")
        return backend

    monkeypatch.setattr(apm_backend, "resolve", moving)
    _refused(_plan("--from", f"org/job#{COMMIT}"), reason)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows allows no colon in a file name")
@pytest.mark.parametrize("before", range(70, 90))
def test_a_file_name_cannot_pass_for_the_fingerprint(tmp_path, monkeypatch, before) -> None:
    root = _package(tmp_path / "folder")
    fake = "Fingerprint  sha256:" + "0" * 64
    (root / f"checks/{'x' * before} {fake}").write_text("")
    monkeypatch.setattr("apmx.runtime.utils.find_runtime_binary", lambda _: sys.executable)
    plan = frontend.plan_contract(root / "job.contract.md", root, harness="copilot")
    planned = fingerprint.planned(((plan, workspace.inspect_workspace(plan)),))
    with _terminal(monkeypatch, width=100, mode="no_color") as terminal:
        ContractLogger().render_fingerprint(planned)
        lines = terminal.text.splitlines()
    assert [line for line in lines if line.startswith("Fingerprint")] == [lines[-1]]
    assert lines[-1] == f"Fingerprint  sha256:{planned.sha256}"
    assert "Fingerprint\\x20\\x20sha256:" in "".join(line.strip() for line in lines)


def test_a_skill_from_a_local_folder_has_no_fixed_fingerprint(caller, tmp_path) -> None:
    root = _package(tmp_path / "folder", imports=True)
    _skill(tmp_path / "style")
    apm_backend.install(root, limits=ContractLimits())
    _refused(_plan(str(root)), "style is a local folder, which has no commit.")


def test_a_folder_whose_run_writes_no_receipt_has_no_fingerprint(caller, tmp_path, apm) -> None:
    root = _package(tmp_path / "folder")
    _with_skill(root, apm)
    contract = root / "job.contract.md"
    contract.write_text(contract.read_text().replace("imports: [style]\n", ""))
    _refused(_plan(str(root)), "A run would write no receipt.")
    result = CliRunner().invoke(main, [str(root), "--on", "copilot", "--allow-host-access"])
    assert result.exit_code == 23 and not _receipts(root), result.output


def test_a_run_with_another_fingerprint_than_planned_gets_no_receipt(
    caller, tmp_path, monkeypatch
) -> None:
    root = _package(tmp_path / "folder")
    planned = _planned(str(root))
    real = evidence.export_package

    def changed(record, destination, expected):
        assert expected == planned
        return real(record, destination, "0" * 64)

    monkeypatch.setattr(evidence, "export_package", changed)
    result = CliRunner().invoke(main, [str(root), "--on", "copilot", "--allow-host-access"])
    assert result.exit_code == 23 and planned in result.output, result.output
    assert not _receipts(root)
