"""Patch outputs become post-apply subjects; a code-only PR is gated by signed attestations."""

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_audit import _no_ambient_policy_or_pull_request, _rows, no_organization
from test_engine import _plan, _python_check

from apmx.audit import command, identity, policy, verifier
from apmx.audit.change import Change, ChangeUnavailable, PullRequest, bind, bind_exactly
from apmx.cli import main
from apmx.contracts import engine, evidence, patches
from apmx.contracts.models import Outcome, ProcessRequest
from apmx.core.contract_logger import ContractLogger

__all__ = ["_no_ambient_policy_or_pull_request"]
pytestmark = [
    pytest.mark.component,
    pytest.mark.skipif(
        sys.platform == "win32", reason="The native contract execution profile is POSIX-only"
    ),
]
RUN = "20300101T000000Z-cccccccccccc"
APP = "".join(f"line {n}\n" for n in range(1, 31))
BASELINE = {
    "src/app.py": APP,
    "src/old.py": "old = True\n",
    "docs/guide.md": "# Guide\n\nUse the app.\n",
}
CHANGED = {
    "src/app.py": APP.replace("line 2\n", "line two\n").replace("line 29\n", "line 29!\n"),
    "src/new.py": "new = True\n",
    "src/old.py": None,
}
DOCUMENTED = {"docs/guide.md": "# Guide\n\nUse the app. It now says two.\n"}


def _git(root: Path, *args: str, binary: bool = False):
    completed = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return completed.stdout if binary else completed.stdout.decode().strip()


def _write(root: Path, files: dict[str, str | None]) -> None:
    for name, text in files.items():
        path = root / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)


def _diff(scratch: Path, before: dict[str, str], after: dict[str, str | None]) -> bytes:
    """What export_changes writes: a full-index Git patch of real file edits."""
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    _git(scratch, "init", "-q")
    _write(scratch, before)
    _git(scratch, "add", "-A")
    _git(scratch, "commit", "-qm", "base")
    _write(scratch, after)
    _git(scratch, "add", "-A")
    return _git(
        scratch,
        "-c",
        "core.autocrlf=false",
        "diff",
        "--cached",
        "--no-ext-diff",
        "--no-renames",
        "--full-index",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        binary=True,
    )


def _produce(tmp_path: Path, monkeypatch, outputs: dict[str, bytes]) -> Path:
    """A real COMPLETE run whose producer writes these exact outputs."""
    root = tmp_path / "factory"
    root.mkdir()
    plan = _plan(root, (_python_check("acceptance", "raise SystemExit(0)"),))
    _write(root, BASELINE)
    names = tuple(outputs)
    plan.contract.path.write_text(
        "---\nneeds: input.txt\nproduces:\n"
        + "".join(f"  - {name}\n" for name in names)
        + "verify:\n  acceptance: "
        + json.dumps(plan.contract.checks[0].command)
        + "\n---\nWrite the patches.\n"
    )
    plan = replace(
        plan,
        contract=replace(
            plan.contract,
            produces=names,
            source_digest=hashlib.sha256(plan.contract.path.read_bytes()).hexdigest(),
        ),
    )
    event = json.dumps(
        {
            "type": "assistant.message",
            "data": {"messageId": "m", "content": "Done", "model": "gpt-6-astra"},
        }
    )
    completed = json.dumps({"type": "result", "exitCode": 0, "sessionId": "s", "usage": {}})
    code = (
        "from pathlib import Path\n"
        + "".join(f"Path({name!r}).write_bytes({raw!r})\n" for name, raw in outputs.items())
        + f"print({event!r}, flush=True)\nprint({completed!r}, flush=True)\n"
    )

    def build_request(selected, snapshot, directory, *, timeout_seconds):
        return ProcessRequest(
            argv=(sys.executable, "-c", code),
            cwd=snapshot.producer,
            timeout_seconds=timeout_seconds,
        )

    adapter = Mock()
    adapter.build_contract_request.side_effect = build_request
    monkeypatch.setattr(engine.frontend, "plan_contract", lambda *args, **kwargs: plan)
    monkeypatch.setattr(
        engine.RuntimeFactory, "get_runtime_by_name", lambda *args, **kwargs: adapter
    )
    result = engine.run_contract(plan, logger=ContractLogger(), allow_advisory=True)
    assert result.outcome == Outcome.COMPLETE, result.stop_reason
    return evidence.export_package(result.run_directory / "record.json", tmp_path / "receipt")


WORKFLOW = "acme/platform/.github/workflows/run.yml"
SIGNER_SHA = "c" * 40
MAIN = "refs/heads/main"


@pytest.fixture
def receipt(tmp_path, monkeypatch) -> Path:
    scratch = tmp_path / "scratch"
    code = _diff(scratch, BASELINE, CHANGED)
    docs = _diff(scratch, BASELINE, DOCUMENTED)
    return _produce(
        tmp_path,
        monkeypatch,
        {"changes.diff": code, "documentation.diff": docs, "report.md": b"# Report\n"},
    )


def _statements(bundle: Path) -> list[dict]:
    return [
        json.loads(base64.b64decode(json.loads(line)["payload"]))
        for line in bundle.read_bytes().splitlines()
    ]


# ------------------------------------------------------------------ writer: post-apply files


def test_patch_outputs_become_post_apply_subjects_with_before_images(receipt) -> None:
    parsed, failure = verifier.inspect(receipt)
    assert failure is None, failure
    expected = {
        name: hashlib.sha256(text.encode()).hexdigest()
        for name, text in {**CHANGED, **DOCUMENTED}.items()
        if text is not None
    }
    assert parsed.subjects == expected
    assert parsed.deleted == {"src/old.py": hashlib.sha256(b"old = True\n").hexdigest()}
    assert parsed.before["src/new.py"] is None
    assert parsed.before["src/app.py"] == hashlib.sha256(APP.encode()).hexdigest()
    outputs = receipt.parent / "outputs"
    assert sorted(p.relative_to(outputs).as_posix() for p in outputs.rglob("*") if p.is_file()) == [
        "docs/guide.md",
        "src/app.py",
        "src/new.py",
    ]
    stage = parsed.stages[0]
    assert {item["name"] for item in stage["outputs"]} == {
        "changes.diff",
        "documentation.diff",
        "report.md",
    }
    assert "report.md" not in parsed.subjects


def test_patches_that_do_not_combine_refuse_the_receipt(tmp_path, monkeypatch) -> None:
    scratch = tmp_path / "scratch"
    first = _diff(scratch, BASELINE, {"src/app.py": APP + "one\n"})
    second = _diff(scratch, BASELINE, {"src/app.py": APP + "two\n"})
    with pytest.raises(Exception, match="cannot be combined"):
        _produce(tmp_path, monkeypatch, {"a.diff": first, "b.diff": second})


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"# Report\n",
        b"--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n",
        b"diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n",
        b"diff --git a/x b/y\nindex " + b"1" * 40 + b".." + b"2" * 40 + b" 100644\n",
        b"diff --git a/x b/x\nindex "
        + b"1" * 40
        + b".."
        + b"2" * 40
        + b" 100644\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n+extra\n",
        b"diff --git a/x b/x\nindex "
        + b"1" * 40
        + b".."
        + b"2" * 40
        + b" 100644\nGIT binary patch\n",
        b"diff --git a/x b/x\nnew file mode 120000\nindex "
        + b"0" * 40
        + b".."
        + b"2" * 40
        + b"\n--- /dev/null\n+++ b/x\n@@ -0,0 +1 @@\n+t\n",
    ],
    ids=["empty", "text", "no-git-header", "no-index", "rename", "hunk-count", "binary", "symlink"],
)
def test_anything_but_an_export_changes_patch_is_an_ordinary_output(raw) -> None:
    assert patches.parse(raw) is None


def test_crlf_content_and_spaced_paths_parse(tmp_path) -> None:
    raw = _diff(
        tmp_path / "scratch",
        {"a b.txt": "x\r\n", "e.txt": ""},
        {"a b.txt": "y\r\n", "e.txt": None, "n.txt": ""},
    )
    sections = patches.parse(raw)
    assert sections is not None
    assert [item.path for item in sections] == ["a b.txt", "e.txt", "n.txt"]


@pytest.mark.parametrize(
    "path", ["../escape.py", "/etc/passwd", ".git/hooks/x", "a/.gitmodules", ".apm/runs/x", "a\\b"]
)
def test_paths_outside_the_workspace_are_never_applied(path) -> None:
    assert patches.unsafe(path)
    assert not patches.unsafe("src/app.py")


# ------------------------------------------------------------------ the PR


@pytest.fixture
def pull(tmp_path, receipt, monkeypatch):
    """A repository whose PR delivers ``receipt``'s outputs (code only, no receipt)."""

    def build(*, prefix="", base=None, head=None):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "core.autocrlf", "false")
        _write(repo / prefix, BASELINE)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base")
        fork = _git(repo, "rev-parse", "HEAD")
        _git(repo, "switch", "-qc", "factory")
        shutil.copytree(receipt.parent / "outputs", repo / prefix, dirs_exist_ok=True)
        (repo / prefix / "src/old.py").unlink()
        if head is not None:
            head(repo / prefix)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "factory delivery")
        head_sha = _git(repo, "rev-parse", "HEAD")
        base_sha = fork
        if base is not None:
            _git(repo, "switch", "-q", "main")
            _write(repo / prefix, base)
            _git(repo, "add", "-A")
            _git(repo, "commit", "-qm", "base moved")
            base_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "switch", "-q", "factory")
        event = tmp_path / "event.json"
        event.write_text(
            json.dumps(
                {
                    "pull_request": {
                        "number": 7,
                        "base": {
                            "sha": base_sha,
                            "ref": "main",
                            "repo": {"clone_url": "https://github.com/acme/shop.git"},
                        },
                        "head": {"sha": head_sha},
                    }
                }
            )
        )
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
        monkeypatch.setattr(policy, "_apm_status", no_organization)
        monkeypatch.chdir(repo)
        return Change.load(repo, PullRequest(base_sha, head_sha, 7, base_ref=MAIN))

    return build


def _audit(*args: str):
    from click.testing import CliRunner

    return CliRunner().invoke(main, ["audit", *map(str, args)])


def test_explicit_bundle_binds_a_code_only_pr(pull, receipt) -> None:
    pull()
    result = _audit(receipt)
    assert result.exit_code == 0, result.output
    row = _rows(result.output)["Outputs"]
    assert row.startswith("[+] Outputs       PR #7: 4 changed files = delivered files at head")
    assert "(1 recorded deletion)" in row and "before-images match base" in row


def test_a_file_the_delivery_does_not_name_is_unbound(pull, receipt) -> None:
    pull(head=lambda root: (root / "src/extra.py").write_text("smuggled = True\n"))
    result = _audit(receipt)
    assert result.exit_code == 1, result.output
    assert "PR #7 changes src/extra.py, which is not a delivered file" in result.output


def test_edited_delivered_bytes_are_unbound(pull, receipt) -> None:
    pull(head=lambda root: (root / "src/app.py").write_text("tampered\n"))
    result = _audit(receipt)
    assert result.exit_code == 1, result.output
    assert "src/app.py, whose bytes differ from the delivered file" in result.output


def test_an_unrecorded_deletion_is_unbound(pull, receipt) -> None:
    pull(head=lambda root: (root / "docs/guide.md").unlink())
    result = _audit(receipt)
    assert result.exit_code == 1, result.output
    assert "deletes docs/guide.md, which the delivery does not delete" in result.output


@pytest.mark.parametrize("name", ["src/app.py", "src/new.py", "src/old.py"])
def test_a_delivered_change_the_pr_leaves_out_is_refused(pull, receipt, name) -> None:
    def leave_out(root: Path) -> None:
        (root / name).unlink(missing_ok=True)
        if name in BASELINE:
            (root / name).write_text(BASELINE[name])

    pull(head=leave_out)
    result = _audit(receipt)
    assert result.exit_code == 1, result.output
    assert f"PR #7 leaves out {name}, which the delivery changes" in result.output


def test_a_delivered_file_the_base_already_had_is_not_left_out(pull, receipt, monkeypatch) -> None:
    monkeypatch.setitem(BASELINE, "docs/guide.md", DOCUMENTED["docs/guide.md"])
    pull()
    result = _audit(receipt)
    assert "leaves out" not in result.output, result.output
    assert "3 changed files = delivered files at head" in result.output


@pytest.mark.parametrize("name", ["src/app.py", "src/new.py"])
def test_a_file_mode_that_was_not_checked_is_refused(pull, receipt, name) -> None:
    pull(head=lambda root: (root / name).chmod(0o755))
    result = _audit(receipt)
    assert result.exit_code == 1, result.output
    assert f"changes {name}, whose file mode 100755 was not checked" in result.output


def test_a_submodule_that_asks_to_be_ignored_is_seen(pull, receipt) -> None:
    def add(root: Path) -> None:
        (root / ".gitmodules").write_text(
            '[submodule "lib"]\n\tpath = lib\n\turl = ./lib\n\tignore = all\n'
        )
        _git(root, "init", "-q", "lib")
        _git(root / "lib", "commit", "-q", "--allow-empty", "-m", "lib")

    change = pull(head=add)
    assert change.changed["lib"] == "A"
    result = _audit(receipt)
    assert "lib" in result.output and result.exit_code == 1, result.output


def test_stale_base_is_refused(pull, receipt) -> None:
    pull(base={"src/app.py": APP + "moved on main\n"})
    result = _audit(receipt)
    assert result.exit_code == 1, result.output
    assert "built on a stale base: src/app.py is different at base" in result.output


def test_a_created_file_that_now_exists_at_base_is_stale(pull, receipt) -> None:
    pull(base={"src/new.py": "someone else\n"})
    result = _audit(receipt)
    assert result.exit_code == 1, result.output
    assert "src/new.py already exists at base" in result.output


def test_unrelated_base_progress_is_fresh(pull, receipt) -> None:
    pull(base={"README.md": "unrelated\n"})
    result = _audit(receipt)
    assert result.exit_code == 0, result.output


# ------------------------------------------------------------------ what a merge brings


def _commit(repo: Path, files: dict[str, str | None]) -> None:
    _write(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work")


def _merge(repo: Path, branch: str, other: str, *options: str) -> None:
    _git(repo, "switch", "-q", branch)
    _git(repo, "merge", "-q", "--no-ff", "--no-edit", *options, other)


def _gate_branch(repo: Path, receipt: Path):
    """The gate's answer for the branch ``factory``, as it is now, into ``main``."""
    path = Path(os.environ["GITHUB_EVENT_PATH"])
    event = json.loads(path.read_text())
    for side, branch in (("base", "main"), ("head", "factory")):
        event["pull_request"][side]["sha"] = _git(repo, "rev-parse", branch)
    path.write_text(json.dumps(event))
    return _audit(receipt)


@pytest.mark.parametrize("same", [True, False], ids=["same-as-main", "unlike-main"])
def test_several_common_ancestors_are_refused_until_main_is_merged(
    pull, receipt, monkeypatch, same
) -> None:
    repo = pull(base={"limit.txt": "1\n"}).root
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2030-01-01T00:00:00Z")
    _git(repo, "switch", "-qc", "side", "main")
    _commit(repo, {"limit.txt": "2\n"})
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2030-01-02T00:00:00Z")
    _git(repo, "switch", "-q", "main")
    _commit(repo, {"README.md": "news\n"})
    _merge(repo, "factory", "main")
    _merge(repo, "factory", "side", *(() if same else ("-s", "ours")))
    _merge(repo, "main", "side")
    assert len(_git(repo, "merge-base", "--all", "main", "factory").split()) == 2
    result = _gate_branch(repo, receipt)
    assert result.exit_code == 2, result.output
    assert "several common ancestors" in result.output
    assert "merge the newest main into the branch and push it" in result.output

    _merge(repo, "factory", "main")
    assert len(_git(repo, "merge-base", "--all", "main", "factory").split()) == 1
    result = _gate_branch(repo, receipt)
    assert result.exit_code == (0 if same else 1), result.output
    assert same or "PR #7 changes limit.txt, which is not a delivered file" in result.output


def test_a_branch_that_merged_main_is_accepted(pull, receipt) -> None:
    repo = pull(base={"README.md": "unrelated\n"}).root
    _merge(repo, "factory", "main")
    result = _gate_branch(repo, receipt)
    assert result.exit_code == 0, result.output


def test_a_file_that_both_sides_changed_is_refused(pull, receipt) -> None:
    """The merged file would be neither the base's nor the delivered one."""
    repo = pull(base={"src/app.py": APP.replace("line 2\n", "line two\n")}).root
    _git(repo, "switch", "-qC", "factory", "main")
    _commit(repo, {**CHANGED, **DOCUMENTED})
    _git(repo, "switch", "-q", "main")
    _commit(repo, {"src/app.py": APP})
    result = _gate_branch(repo, receipt)
    assert result.exit_code == 1, result.output
    assert "PR #7 changes src/app.py, which its base changed too; merge the newest main" in (
        result.output
    )
    _merge(repo, "main", "factory")
    assert (repo / "src/app.py").read_text() not in (APP, CHANGED["src/app.py"])


def test_a_shallow_checkout_is_not_read(pull, receipt, tmp_path) -> None:
    change = pull(base={"README.md": "unrelated\n"})
    shallow = tmp_path / "shallow"
    source = change.root.as_uri()
    _git(tmp_path, "clone", "-q", "--depth=2", "--no-single-branch", source, str(shallow))
    with pytest.raises(ChangeUnavailable, match="shallow"):
        Change.load(shallow, change.pull)


# ------------------------------------------------------------------ the signer's own list from Git


def _rewrite(receipt: Path, change) -> None:
    """A receipt that says something else, and is well-formed: every statement agrees."""
    statements = _statements(receipt)
    base = statements[0]["predicate"]["buildDefinition"]["resolvedDependencies"]
    change([statement["subject"] for statement in statements], base)
    receipt.chmod(0o600)
    receipt.write_bytes(verifier.bundle_bytes(statements))


def _other_bytes(subjects, base) -> None:
    for files in subjects:
        next(item for item in files if item["name"] == "src/app.py")["digest"]["sha256"] = "a" * 64


def _left_out(subjects, base) -> None:
    for files in subjects:
        files[:] = [item for item in files if item["name"] != "src/new.py"]
    base[0]["annotations"]["created"].remove("src/new.py")


def _added(subjects, base) -> None:
    for files in subjects:
        files.append({"name": "src/more.py", "digest": {"sha256": "a" * 64}})
    base[0]["annotations"]["created"].append("src/more.py")


def _added_unchanged(subjects, base) -> None:
    digest = {"sha256": hashlib.sha256(b"shop\n").hexdigest()}
    for files in subjects:
        files.append({"name": "README.md", "digest": digest})
    base.append({**base[1], "name": "README.md", "digest": digest})


def _without_base(subjects, base) -> None:
    del base[0]["digest"]["gitCommit"]


@pytest.mark.parametrize(
    ("lie", "reason"),
    [
        (None, None),
        (_other_bytes, "changes src/app.py, whose bytes differ"),
        (_left_out, "changes src/new.py, which is not a delivered file"),
        (_added, "leaves out src/more.py"),
        (_added_unchanged, "lists README.md, which The branch does not change"),
        (_without_base, "names another base"),
    ],
)
def test_the_signer_compares_the_receipt_with_git(
    pull, receipt, tmp_path, monkeypatch, lie, reason
) -> None:
    """From a bare repository: no file is written, so .gitattributes can't change one."""
    monkeypatch.setitem(BASELINE, "README.md", "shop\n")
    monkeypatch.setitem(BASELINE, ".gitattributes", "*.py text eol=crlf ident filter=other\n")
    change = pull()
    _with_base_commit(receipt, change.pull.base)
    if lie is not None:
        _rewrite(receipt, lie)
    assert verifier.inspect(receipt)[1] is None
    bare = tmp_path / "commits"
    _git(tmp_path, "clone", "-q", "--bare", str(change.root), str(bare))
    monkeypatch.delenv("GITHUB_EVENT_NAME")
    monkeypatch.chdir(tmp_path)
    arguments = (receipt, "--offline", "--change", bare, change.pull.base, change.pull.head, "")
    result = _audit(*arguments)
    assert result.exit_code == (0 if lie is None else 1), result.output
    assert reason is None or reason in result.output


@pytest.mark.parametrize("name", [".github/workflows/x.yml", "apm-policy.yml", "checks/x.py"])
def test_the_signer_refuses_a_true_list_with_a_control_file(pull, receipt, name) -> None:
    """The check job refuses them first; the signer doesn't rely on that."""
    change = pull(prefix="app/", head=lambda root: _write(root, {name: "x\n"}))
    _with_base_commit(receipt, change.pull.base)

    def told(subjects, base) -> None:
        for files in subjects:
            digest = hashlib.sha256(b"x\n").hexdigest()
            files.append({"name": name, "digest": {"sha256": digest}})
        base[0]["annotations"]["created"].append(name)

    _rewrite(receipt, told)
    parsed, failure = verifier.inspect(receipt)
    assert failure is None and bind(change, "app/", parsed)[0]
    matched, detail, _, _ = bind_exactly(change, "app/", parsed)
    assert not matched and f"changes control files (app/{name})" in detail


def test_a_tree_that_lists_a_path_twice_is_not_read(pull) -> None:
    change = pull()
    blobs = [
        subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=change.root,
            input=text,
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
        for text in (b"one\n", b"two\n")
    ]
    listing = "".join(f"100644 blob {blob}\tsame.py\n" for blob in blobs)
    tree = subprocess.run(
        ["git", "mktree"], cwd=change.root, input=listing.encode(), capture_output=True, check=True
    )
    with pytest.raises(ChangeUnavailable, match="listed twice"):
        change.files(tree.stdout.decode().strip(), ["same.py"])


# ------------------------------------------------------------------ the gate (attestation store)


def _summary(receipt: Path, *, prefix: str = "", result: str = "PASSED") -> dict:
    statements = _statements(receipt)
    digest = statements[0]["predicate"]["buildDefinition"]["externalParameters"]["factory"][
        "definition"
    ]["sha256"]
    return verifier.statement(
        [
            {"name": prefix + item["name"], "digest": item["digest"]}
            for item in statements[0]["subject"]
        ],
        verifier.VSA,
        {
            "verifier": {"id": f"https://github.com/{WORKFLOW}@{SIGNER_SHA}"},
            "timeVerified": "2026-10-21T18:52:30Z",
            "resourceUri": "git+https://github.com/acme/shop@" + "a" * 40,
            "policy": {"uri": f"apmx:factory/{digest}", "digest": {"sha256": digest}},
            "inputAttestations": [
                {"uri": f"receipt.intoto.jsonl#{n}", "digest": {"sha256": verifier.line_digest(s)}}
                for n, s in enumerate(statements, 1)
            ],
            "verificationResult": result,
            "verifiedLevels": [],
        },
    )


class Store:
    """A fake attestation store: ``gh api`` lists bundles, ``gh attestation verify --bundle``."""

    def __init__(self, documents: list[dict], workflow: str = WORKFLOW) -> None:
        self.documents = documents
        self.repository = "acme/platform"
        self.called_from = {verifier.VSA: MAIN, verifier.BUNDLE_TYPE: MAIN}
        self.workflow = workflow
        self.calls: list[list[str]] = []
        self.fail: bytes | None = None

    def __call__(self, argv: list[str]) -> tuple[int, bytes, bytes]:
        self.calls.append(argv)
        if argv[:2] == ["gh", "api"]:
            if self.fail is not None:
                return 1, b"", self.fail
            digest = argv[2].split("sha256:", 1)[1].split("?", 1)[0]
            listed = [
                {
                    "bundle": {
                        "dsseEnvelope": {
                            "payload": base64.b64encode(json.dumps(item).encode()).decode()
                        },
                        "fixture": item,
                    }
                }
                for item in self.documents
                if digest in {s["digest"]["sha256"] for s in item["subject"]}
            ]
            if not listed:
                return 1, b'{"message":"Not Found","status":"404"}', b"gh: Not Found (HTTP 404)\n"
            return 0, json.dumps({"attestations": listed}).encode(), b""
        assert argv[:3] == ["gh", "attestation", "verify"]
        assert "--bundle" in argv and "--deny-self-hosted-runners" in argv
        kind = argv[argv.index("--predicate-type") + 1]
        wanted = argv[argv.index("--signer-workflow") + 1]
        bundle = Path(argv[argv.index("--bundle") + 1])
        documents = [json.loads(line)["fixture"] for line in bundle.read_text().splitlines()]
        found = [
            {
                "attestation": {
                    "bundle": {
                        "dsseEnvelope": {
                            "payload": base64.b64encode(json.dumps(item).encode()).decode()
                        }
                    }
                },
                "verificationResult": {
                    "statement": item,
                    "signature": {
                        "certificate": {
                            "issuer": identity.ISSUER,
                            "runnerEnvironment": "github-hosted",
                            "buildSignerURI": f"https://github.com/{self.workflow}@refs/heads/main",
                            "buildSignerDigest": SIGNER_SHA,
                            "runInvocationURI": "https://github.com/acme/platform/actions/runs/1",
                            "sourceRepositoryURI": f"https://github.com/{self.repository}",
                            "sourceRepositoryRef": self.called_from[kind],
                        }
                    },
                },
            }
            for item in documents
            if item["predicateType"] == kind
        ]
        if not found:
            return 1, b"", f"Error: no attestations found with predicate type: {kind}".encode()
        if wanted != self.workflow:
            return 1, b"", b'Error: verifying with issuer "sigstore.dev"'
        return 0, json.dumps(found).encode(), b""

    def kinds(self) -> list[str]:
        return [
            call[call.index("--predicate-type") + 1]
            for call in self.calls
            if call[:3] == ["gh", "attestation", "verify"]
        ]


def _resolution(**extra) -> policy.Resolution:
    rules = policy.FactoryPolicy(
        source="test",
        signers=(policy.Signer(WORKFLOW, repo="acme/platform", source_ref=MAIN, **extra),),
        present=True,
    )
    return policy.Resolution("found", "test policy", policy=rules)


def _gate(change, store, **extra):
    return command.run_gate(change, policy=_resolution(**extra), offline=False, run=store)


def _carrier(receipt: Path, prefix: str = "") -> dict:
    """The receipt bundle as run.yml attests it: one statement over the delivered files."""
    statements = _statements(receipt)
    return {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [
            {"name": prefix + item["name"], "digest": item["digest"]}
            for item in statements[0]["subject"]
        ],
        "predicateType": verifier.BUNDLE_TYPE,
        "predicate": {"lines": statements},
    }


def _store(receipt: Path, **summary) -> Store:
    return Store([_carrier(receipt, summary.get("prefix", "")), _summary(receipt, **summary)])


def test_gate_passes_a_code_only_pr_from_the_attestation_store(pull, receipt) -> None:
    store = _store(receipt)
    audit = _gate(pull(), store, workflow_sha=SIGNER_SHA)
    assert audit.result == "valid", command.to_text(audit)
    assert audit.signer == WORKFLOW
    assert audit.rows["Identity"].status == "pass"
    assert audit.rows["Outputs"].detail.startswith("PR #7: 4 changed files = delivered files")
    assert store.kinds() == [verifier.VSA, verifier.BUNDLE_TYPE]
    lists = [call for call in store.calls if call[:2] == ["gh", "api"]]
    assert lists and all(call[2].startswith("repos/acme/platform/attestations/") for call in lists)


def test_gate_with_a_workspace_prefix(pull, receipt) -> None:
    store = _store(receipt, prefix="app/")
    audit = _gate(pull(prefix="app/"), store)
    assert audit.result == "valid", command.to_text(audit)
    assert audit.facts["subjectPrefix"] == "app/"


def test_gate_refuses_a_pr_without_a_verification_summary(pull, receipt) -> None:
    audit = _gate(pull(), Store([_carrier(receipt)]))
    assert audit.result == "invalid"
    assert "no PASSED verification summary" in audit.rows["Identity"].detail


def test_gate_refuses_a_summary_from_another_signer(pull, receipt) -> None:
    store = Store(
        [_carrier(receipt), _summary(receipt)], workflow="evil/x/.github/workflows/run.yml"
    )
    audit = _gate(pull(), store)
    assert audit.result == "invalid"
    assert audit.rows["Identity"].status == "fail"


def test_gate_refuses_a_failed_summary(pull, receipt) -> None:
    audit = _gate(pull(), _store(receipt, result="FAILED"))
    assert audit.result == "invalid" and audit.rows["Identity"].status == "fail"


def test_gate_refuses_a_summary_that_does_not_cover_a_changed_file(pull, receipt) -> None:
    change = pull(head=lambda root: (root / "src/extra.py").write_text("x = 1\n"))
    store = _store(receipt)
    store.documents[-1]["subject"].append(
        {"name": "unrelated", "digest": {"sha256": hashlib.sha256(b"x = 1\n").hexdigest()}}
    )
    audit = _gate(change, store)
    assert audit.result == "invalid"
    assert audit.rows["Identity"].status == "fail"


def test_gate_refuses_a_signer_at_another_commit(pull, receipt, monkeypatch) -> None:
    monkeypatch.setattr(identity, "_tag_target", lambda *_: None)
    audit = _gate(pull(), _store(receipt), workflow_sha="d" * 40)
    assert audit.result == "invalid"
    assert "policy requires dddddddddddd" in audit.rows["Identity"].detail


def test_gate_refuses_a_tampered_input_attestation(pull, receipt) -> None:
    store = _store(receipt)
    store.documents[0]["predicate"]["lines"][1]["predicate"]["result"] = "PASSED "
    audit = _gate(pull(), store)
    assert audit.result == "invalid"
    assert audit.rows["Integrity"].detail.startswith("input attestation receipt.intoto.jsonl#2")


def test_gate_refuses_a_stale_base(pull, receipt) -> None:
    audit = _gate(pull(base={"docs/guide.md": "moved\n"}), _store(receipt))
    assert audit.result == "invalid"
    assert audit.rows["Outputs"].detail.startswith("built on a stale base: docs/guide.md")


@pytest.mark.parametrize("allow", [False, True], ids=["any-factory", "allow-list"])
@pytest.mark.parametrize("approved", [False, True], ids=["other-factory", "approved-factory"])
@pytest.mark.parametrize("branch", ["main", "topic"])
def test_the_signer_must_be_called_from_the_base_branch(
    pull, receipt, monkeypatch, branch, approved, allow
) -> None:
    """From the base branch the policy decides; from any other nothing is accepted."""
    fingerprint = "a" * 64
    if approved:
        text = json.dumps(_statements(receipt))
        actual = verifier.inspect(receipt)[0].definition_sha256
        receipt.chmod(0o600)
        receipt.write_bytes(verifier.bundle_bytes(json.loads(text.replace(actual, fingerprint))))
    store = _store(receipt)
    store.repository = "acme/shop"
    store.called_from = dict.fromkeys(store.called_from, f"refs/heads/{branch}")
    change = pull()
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/shop")
    rules = policy.FactoryPolicy(
        source="test",
        signers=(policy.Signer(WORKFLOW),),
        allow=(("acme/approved", fingerprint),) if allow else None,
        present=True,
    )
    resolution = policy.Resolution("found", "test policy", policy=rules)
    audit = command.run_gate(change, policy=resolution, run=store)
    if branch == "topic":
        assert audit.result == "invalid" and audit.rows["Identity"].status == "fail"
        assert "called from refs/heads/topic, not refs/heads/main" in (
            " ".join(audit.rows["Identity"].notes)
        )
    elif allow and not approved:
        assert audit.result == "invalid" and audit.rows["Factory"].status == "fail"
    else:
        assert audit.result == "valid", command.to_text(audit)


def test_a_receipt_bundle_from_another_branch_is_not_used(pull, receipt) -> None:
    store = _store(receipt)
    store.called_from[verifier.BUNDLE_TYPE] = "refs/heads/topic"
    audit = _gate(pull(), store)
    assert audit.result == "invalid" and audit.rows["Integrity"].status == "fail"


def test_a_signer_in_another_repository_needs_a_ref(pull, receipt) -> None:
    signer = policy.Signer(WORKFLOW, repo="acme/platform")
    rules = policy.FactoryPolicy(source="test", signers=(signer,), present=True)
    resolution = policy.Resolution("found", "test policy", policy=rules)
    audit = command.run_gate(pull(), policy=resolution, run=_store(receipt))
    assert audit.result == "invalid"
    assert "such as ref: refs/heads/main" in audit.rows["Identity"].detail


def _signed_twice(receipt: Path, older: str, newer: str) -> Store:
    """The same content signed on two bases, by the same workflow at the same commit."""
    documents = []
    for commit, time in ((older, "2026-10-21T18:00:00Z"), (newer, "2026-10-21T19:00:00Z")):
        _with_base_commit(receipt, commit)
        summary = _summary(receipt)
        summary["predicate"]["timeVerified"] = time
        documents += [_carrier(receipt), summary]
    return Store(documents[::-1])


def test_gate_finds_the_older_summary_whose_base_fits(pull, receipt) -> None:
    change = pull()
    audit = _gate(change, _signed_twice(receipt, change.merge_base, "e" * 40))
    assert audit.result == "valid", command.to_text(audit)
    assert audit.facts["change"]["builtOn"] == change.merge_base


def test_gate_reports_the_newest_summary_when_none_fits(pull, receipt) -> None:
    audit = _gate(pull(), _signed_twice(receipt, "d" * 40, "e" * 40))
    assert (audit.result, audit.exit_code) == ("incomplete", 2), command.to_text(audit)
    assert "recorded base commit eeeeeeeeeeee is not in this checkout" in (
        audit.rows["Outputs"].detail
    )


def test_gate_never_combines_a_summary_with_another_receipt(pull, receipt) -> None:
    """The fitting summary's own receipt is damaged; the other receipt can't stand in."""
    change = pull()
    store = _signed_twice(receipt, change.merge_base, "e" * 40)
    store.documents[-1]["predicate"]["lines"].pop()
    audit = _gate(change, store)
    assert audit.result != "valid", command.to_text(audit)


def test_gate_without_signers_is_incomplete(pull, receipt) -> None:
    resolution = policy.Resolution("none", "none found")
    audit = command.run_gate(pull(), policy=resolution, run=_store(receipt))
    assert (audit.result, audit.exit_code) == ("incomplete", 2)
    assert "factories.signers" in audit.rows["Identity"].detail


POLICY = f"factories:\n  signers:\n    - workflow: {WORKFLOW}\n      repo: acme/platform\n      ref: {MAIN}\n"


def test_gate_is_the_default_in_a_pull_request(pull, receipt, monkeypatch) -> None:
    pull(base={"apm-policy.yml": POLICY})
    store = _store(receipt)
    monkeypatch.setattr(identity, "_gh", store)
    result = _audit("--offline")
    assert result.exit_code == 2, result.output
    assert "signature not checked (offline)" in result.output


def _with_base_commit(receipt: Path, commit: str) -> None:
    statements = _statements(receipt)
    base = statements[0]["predicate"]["buildDefinition"]["resolvedDependencies"][0]
    base["digest"]["gitCommit"] = commit
    base["uri"] = f"git+https://github.com/acme/shop@{commit}"
    receipt.chmod(0o600)
    receipt.write_bytes(verifier.bundle_bytes(statements))


def test_a_recorded_base_commit_must_be_in_the_pr_base_history(pull, receipt) -> None:
    change = pull()
    _with_base_commit(receipt, change.merge_base)
    result = _audit(receipt)
    assert result.exit_code == 0, result.output
    assert f"built on {change.merge_base[:12]}, in the PR base's history" in result.output
    _git(change.root, "switch", "-qc", "elsewhere", change.merge_base)
    (change.root / "other.txt").write_text("x\n")
    _git(change.root, "add", "-A")
    _git(change.root, "commit", "-qm", "unrelated")
    unrelated = _git(change.root, "rev-parse", "HEAD")
    _git(change.root, "switch", "-q", "factory")
    _with_base_commit(receipt, unrelated)
    result = _audit(receipt)
    assert result.exit_code == 1, result.output
    assert f"it was built on {unrelated[:12]}, which is not in the PR base's history" in (
        result.output
    )
    _with_base_commit(receipt, "e" * 40)
    result = _audit(receipt)
    assert result.exit_code == 2, result.output
    assert "is not in this checkout" in result.output


# ------------------------------------------------------------------ not a factory delivery


def _human(root: Path, files: dict[str, str | None] | None = None) -> None:
    """Undo the delivery: the PR becomes an ordinary human edit (plus ``files``)."""
    _write(root, BASELINE)
    (root / "src/new.py").unlink()
    _write(root, {"docs/contributing.md": "Be kind.\n"} if files is None else files)


def _others(audit) -> set[str]:
    return {
        audit.rows[name].status for name in command.DISPLAY if name not in ("Policy", "Identity")
    }


def test_a_pr_no_factory_attestation_covers_fails_as_not_a_factory_delivery(pull, receipt) -> None:
    store = _store(receipt)
    audit = _gate(pull(head=_human), store)
    assert (audit.result, audit.exit_code) == ("invalid", 1), command.to_text(audit)
    assert audit.reason == command.NOT_FACTORY
    assert audit.rows["Identity"].status == "fail"
    assert audit.rows["Identity"].detail.startswith("not a factory delivery: none of 1 changed")
    assert _others(audit) == {"skipped"}
    assert command.to_text(audit).endswith(
        "[x] Not a factory delivery: no changed file carries an attestation from "
        "factories.signers. This check only passes factory deliveries; merge other PRs "
        "through your normal review process (e.g. a ruleset bypass for maintainers)."
    )
    data = json.loads(command.to_json(audit))
    assert (data["result"], data["exitCode"], data["reason"]) == ("invalid", 1, command.NOT_FACTORY)
    assert data["facts"]["delivery"] == {
        "factory": False,
        "lookedUp": 1,
        "repositories": ["acme/platform"],
    }
    assert store.kinds() == []  # nothing to verify


def test_a_deletion_only_pr_is_not_a_factory_delivery(pull, receipt) -> None:
    def delete(root: Path) -> None:
        _human(root, {})
        (root / "docs/guide.md").unlink()

    audit = _gate(pull(head=delete), _store(receipt))
    assert (audit.result, audit.exit_code, audit.reason) == ("invalid", 1, command.NOT_FACTORY)


@pytest.mark.parametrize("human", [True, False], ids=["human-pr", "factory-pr"])
def test_a_failed_lookup_is_incomplete_never_a_verdict(pull, receipt, human) -> None:
    store = _store(receipt)
    store.fail = b"gh: Bad Gateway (HTTP 502)\n"
    audit = _gate(pull(head=_human if human else None), store)
    assert (audit.result, audit.exit_code) == ("incomplete", 2), command.to_text(audit)
    assert audit.rows["Identity"].detail == "attestations could not be looked up"
    assert "HTTP 502" in " ".join(audit.rows["Identity"].notes)


def test_a_delivery_plus_human_edits_fails(pull, receipt) -> None:
    change = pull(head=lambda root: (root / "docs/contributing.md").write_text("Be kind.\n"))
    audit = _gate(change, _store(receipt))
    assert (audit.result, audit.exit_code) == ("invalid", 1)
    assert "(docs/contributing.md is not a delivered file)" in audit.rows["Identity"].detail


def test_copying_an_attested_file_into_a_human_pr_does_not_help(pull, receipt) -> None:
    copied = {"src/new.py": CHANGED["src/new.py"], "docs/contributing.md": "Be kind.\n"}
    audit = _gate(pull(head=lambda root: _human(root, copied)), _store(receipt))
    assert (audit.result, audit.exit_code) == ("invalid", 1), command.to_text(audit)
    assert audit.facts["delivery"]["attested"] == "src/new.py"
    assert "(docs/contributing.md is not a delivered file)" in audit.rows["Identity"].detail


# ------------------------------------------------------------------ a PR cannot rewrite its gate

GATE = ".github/workflows/audit.yml"
PASSING_GATE = "on: pull_request\njobs:\n  audit:\n    steps:\n      - run: exit 0\n"


@pytest.mark.parametrize("delivery", [True, False], ids=["with-delivery", "alone"])
def test_a_pr_modified_gate_workflow_and_policy_have_no_effect(
    pull, receipt, monkeypatch, delivery
) -> None:
    """The PR's own audit.yml and apm-policy.yml are only bytes to hash: never read or run."""
    lenient = "factories:\n  signers:\n    - workflow: evil/x/.github/workflows/sign.yml\n"

    def rewrite(root: Path) -> None:
        if not delivery:
            _human(root, {})
        _write(root, {GATE: PASSING_GATE, "apm-policy.yml": lenient})

    change = pull(base={"apm-policy.yml": POLICY, GATE: "on: pull_request_target\n"}, head=rewrite)
    monkeypatch.setattr(identity, "_gh", _store(receipt))
    result = _audit("--format", "json")
    data = json.loads(result.output)
    assert (result.exit_code, data["result"]) == (1, "invalid"), result.output
    assert data["facts"]["policy"]["sources"][0]["policy"].startswith(
        f"apm-policy.yml (repository, PR base {change.pull.base[:12]})"
    )
    identity_row = next(row for row in data["rows"] if row["name"] == "Identity")
    if delivery:
        assert "is not a delivered file" in identity_row["detail"]
    else:
        assert data["reason"] == command.NOT_FACTORY
