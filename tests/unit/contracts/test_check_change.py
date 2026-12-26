"""`apmx check --change`: check commits that are already there, without a producer."""

import json
import shlex
import shutil
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_audit import _lines, _no_ambient_policy_or_pull_request
from test_audit_gate import _git, _write
from test_check import _definition, _fake_agent, _receipts

from apmx.audit import verifier
from apmx.audit.change import Change, PullRequest, bind
from apmx.cli import main
from apmx.contracts import git_change
from apmx.contracts.models import ContractError

__all__ = ["_no_ambient_policy_or_pull_request"]
pytestmark = [
    pytest.mark.component,
    pytest.mark.skipif(sys.platform == "win32", reason="the checks here use POSIX paths"),
]
PRICE = "job/src/price.py"


@pytest.fixture
def repo(tmp_path) -> Path:
    """A repository on main whose factory in job/ checks a patch, and a member's branch."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.autocrlf", "false")
    command = f"git apply changes.diff && {shlex.quote(sys.executable)} -I -B checks/check.py"
    _write(
        root,
        {
            "job/change.contract.md": "---\nproduces: changes.diff\nverify:\n"
            f"  price: {json.dumps(command)}\n---\nSet PRICE to 2.\n",
            "job/checks/check.py": "from pathlib import Path\n"
            "raise SystemExit(Path('src/price.py').read_text() != 'PRICE = 2\\n')\n",
            PRICE: "PRICE = 1\n",
            "job/src/old.py": "OLD = 1\n",
            "README.md": "shop\n",
            ".gitmodules": '[submodule "lib"]\n\tpath = job/lib\n\turl = ./lib\n\tignore = all\n',
        },
    )
    _commit(root, "base")
    _git(root, "switch", "-qc", "member")
    return root


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


def _executable(job: Path) -> None:
    (job / "run.sh").write_text("true\n")
    (job / "run.sh").chmod(0o755)


def _submodule(job: Path) -> None:
    """.gitmodules asks Git to leave it out of every diff."""
    _git(job, "init", "-q", "lib")
    _git(job / "lib", "commit", "-q", "--allow-empty", "-m", "lib")


def _check(repo: Path, tmp_path: Path, head: str):
    """What run.yml does: the shared commit, its files in a plain folder, then the check."""
    base = _git(repo, "merge-base", "main", head)
    _git(repo, "checkout", "-q", base)
    factory = tmp_path / "factory"
    shutil.copytree(repo / "job", factory)
    arguments = ["check", "--change", str(repo / "job"), base, head, str(factory)]
    return CliRunner().invoke(main, arguments), factory, base


def test_a_branch_with_a_merge_of_main_is_checked_and_accepted(repo, tmp_path, monkeypatch) -> None:
    _write(repo, {PRICE: "PRICE = 2\n", "job/src/new.py": "NEW = 1\n", "job/src/old.py": None})
    _commit(repo, "work")
    _git(repo, "switch", "-q", "main")
    _write(repo, {"README.md": "shop, moved on\n", "job/src/other.py": "OTHER = 1\n"})
    moved = _commit(repo, "main moved")
    _git(repo, "switch", "-q", "member")
    _git(repo, "merge", "-q", "-m", "merge main", "main")
    head = _git(repo, "rev-parse", "HEAD")
    monkeypatch.setenv("APMX_BASE_REPOSITORY", "acme/shop")
    monkeypatch.setenv("APMX_BASE_COMMIT", moved)

    result, factory, base = _check(repo, tmp_path, head)
    assert result.exit_code == 0, result.output
    assert base == moved
    (receipt,) = _receipts(factory)
    parsed, failure = verifier.inspect(receipt)
    assert failure is None and parsed.base["gitCommit"] == moved
    assert set(parsed.subjects) == {"src/price.py", "src/new.py"}
    assert set(parsed.deleted) == {"src/old.py"}
    provenance = _lines(receipt)[0]["predicate"]["buildDefinition"]
    (stage,) = provenance["internalParameters"]["stages"]
    assert stage["checkedBy"] == "apmx check (change)" and "reportedBy" not in stage
    assert (stage["harness"], stage["requestedModel"], stage["observedModels"]) == (None, None, [])
    assert "producer-receipt" not in map(verifier.role, provenance["resolvedDependencies"])
    as_producer = CliRunner().invoke(main, ["check", str(receipt), str(factory)])
    assert as_producer.exit_code == 1 and "names no harness" in as_producer.output
    explained = CliRunner().invoke(main, ["audit", str(receipt), "--explain", "stages"])
    assert "no producer observed" in explained.output, explained.output

    accepted = bind(Change.load(repo, PullRequest(moved, head, 7)), "job/", parsed)
    assert accepted[0], accepted
    _git(repo, "checkout", "-q", head)
    _write(repo, {"job/src/added.py": "x = 1\n"})
    added = bind(Change.load(repo, PullRequest(moved, _commit(repo, "add"), 7)), "job/", parsed)
    assert not added[0] and "job/src/added.py, which is not a delivered file" in added[1]


@pytest.mark.parametrize("name", ["apm-policy.yml", ".github/workflows/x.yml", "checks/new.py"])
def test_an_agents_patch_cannot_change_control_files_either(
    repo, tmp_path, monkeypatch, name
) -> None:
    """The ordinary way: a producer's receipt, checked where no agent ran."""
    _write(repo, {PRICE: "PRICE = 2\n", f"job/{name}": "changed\n"})
    head = _commit(repo, "work")
    _git(repo, "checkout", "-q", "main")
    patch = tmp_path / "changes.diff"
    git_change.make_patch(repo / "job", "main", head, patch)
    producer, checkout = tmp_path / "producer", tmp_path / "checkout"
    shutil.copytree(repo / "job", producer)
    shutil.copytree(repo / "job", checkout)
    _fake_agent(monkeypatch, patch.read_bytes(), "changes.diff")
    monkeypatch.setattr("apmx.runtime.utils.find_runtime_binary", lambda _: sys.executable)
    run = CliRunner().invoke(main, [str(producer), "--on", "copilot", "--allow-host-access"])
    assert run.exit_code == 0, run.output
    result = CliRunner().invoke(main, ["check", str(_receipts(producer)[0]), str(checkout)])
    assert result.exit_code == 1, result.output
    assert f"changes control files ({name})" in result.output
    assert not _receipts(checkout)


def test_the_definition_is_that_of_an_ordinary_run(repo, tmp_path, monkeypatch) -> None:
    """A policy approves the digest once, however the factory's work is checked."""
    _write(repo, {PRICE: "PRICE = 2\n"})
    head = _commit(repo, "work")
    result, factory, base = _check(repo, tmp_path, head)
    assert result.exit_code == 0, result.output
    patch = tmp_path / "changes.diff"
    git_change.make_patch(repo / "job", base, head, patch)
    ordinary = tmp_path / "ordinary"
    shutil.copytree(repo / "job", ordinary)
    _fake_agent(monkeypatch, patch.read_bytes(), "changes.diff")
    monkeypatch.setattr("apmx.runtime.utils.find_runtime_binary", lambda _: sys.executable)
    run = CliRunner().invoke(main, [str(ordinary), "--on", "copilot", "--allow-host-access"])
    assert run.exit_code == 0, run.output
    definition = _definition(_receipts(ordinary)[0])
    assert _definition(_receipts(factory)[0]) == definition
    preview = CliRunner().invoke(main, [str(ordinary), "--plan"])
    assert f"Fingerprint  sha256:{definition}\n" in preview.output


def test_a_wrong_change_is_rejected(repo, tmp_path) -> None:
    _write(repo, {PRICE: "PRICE = 3\n"})
    result, factory, _ = _check(repo, tmp_path, _commit(repo, "wrong"))
    assert result.exit_code == 20 and "REJECTED" in result.output, result.output
    assert not _receipts(factory)


def test_a_factory_folder_that_is_not_the_base_gets_no_receipt(repo, tmp_path) -> None:
    """The check would pass; the receipt couldn't say what changed from the real base."""
    _write(repo, {PRICE: "PRICE = 2\n", "job/src/old.py": "OLD = 2\n"})
    head = _commit(repo, "work")
    base = _git(repo, "rev-parse", "main")
    _git(repo, "checkout", "-q", base)
    factory = tmp_path / "factory"
    shutil.copytree(repo / "job", factory)
    (factory / "src/old.py").write_text("# tampered\nOLD = 1\n")
    contract = factory / "change.contract.md"
    contract.write_text(
        contract.read_text().replace("git apply", "git apply --reject").replace("&&", ";")
    )
    arguments = ["check", "--change", str(repo / "job"), base, head, str(factory)]
    result = CliRunner().invoke(main, arguments)
    assert result.exit_code == 1, result.output
    assert "doesn't list exactly the changed files" in result.output
    assert not _receipts(factory)


@pytest.mark.parametrize(
    "name",
    [
        "job/checks/helper.py",
        "job/change.contract.md",
        ".github/workflows/gate.yml",
        ".github/hooks/hooks.json",
        "job/.claude/settings.local.json",
        ".mcp.json",
        "apm-policy.yml",
    ],
)
def test_a_control_file_is_refused_by_name(repo, tmp_path, name) -> None:
    _write(repo, {PRICE: "PRICE = 2\n", name: "changed\n"})
    result, factory, _ = _check(repo, tmp_path, _commit(repo, "control"))
    assert result.exit_code == 1 and f"changes control files ({name})" in result.output
    assert not (factory / ".apm").exists()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda job: (job / "logo.png").write_bytes(b"\0\1"), "a binary file"),
        (lambda job: (job / "link").symlink_to("src/price.py"), "a symbolic link"),
        (lambda job: (job / "src/price.py").chmod(0o755), "a changed file mode"),
        (_executable, "a new executable file"),
        (_submodule, "a submodule"),
        (lambda job: (job / "old.txt").write_bytes(b"caf\xe9\n"), "a text encoding"),
        (lambda job: (job.parent / "README.md").write_text("x\n"), "README.md is outside job/"),
    ],
)
def test_an_unsupported_change_is_named(repo, tmp_path, change, reason) -> None:
    change(repo / "job")
    head = _commit(repo, "work")
    with pytest.raises(ContractError, match=reason):
        git_change.make_patch(repo / "job", "main", head, tmp_path / "patch")


def test_a_factory_with_another_output_is_refused(repo, tmp_path) -> None:
    contract = repo / "job/change.contract.md"
    contract.write_text(
        contract.read_text().replace("changes.diff\n", "[changes.diff, notes.md]\n", 1)
    )
    _commit(repo, "two outputs")
    _git(repo, "branch", "-f", "main")
    _write(repo, {PRICE: "PRICE = 2\n"})
    result, factory, _ = _check(repo, tmp_path, _commit(repo, "work"))
    assert result.exit_code == 22, result.output
    assert "one contract that produces one file" in " ".join(result.output.split())
    assert not _receipts(factory)


def test_a_package_factory_checks_a_change_to_the_callers_folder(
    repo, tmp_path, monkeypatch
) -> None:
    """The factory comes from its package; job/ holds only the product's files."""
    package = tmp_path / "package"
    shutil.copytree(repo / "job", package, ignore=shutil.ignore_patterns("src"))
    (package / "apm.yml").write_text("name: price\nversion: 1.0.0\n")
    (package / ".apm").mkdir()
    shutil.rmtree(repo / "job/checks")
    (repo / "job/change.contract.md").unlink()
    base = _commit(repo, "product only")
    _write(repo, {PRICE: "PRICE = 2\n"})
    head = _commit(repo, "work")
    _git(repo, "checkout", "-q", base)
    workspace = tmp_path / "workspace"
    shutil.copytree(repo / "job", workspace)
    monkeypatch.chdir(workspace)
    arguments = ["check", "--change", str(repo / "job"), base, head, "--from", str(package)]
    result = CliRunner().invoke(main, arguments)
    assert result.exit_code == 0, result.output
    parsed, failure = verifier.inspect(_receipts(workspace)[0])
    assert failure is None and set(parsed.subjects) == {"src/price.py"}
