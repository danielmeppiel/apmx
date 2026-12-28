"""The setup and attest composite actions: verified install, pinned dependencies."""

import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import zipfile
from datetime import UTC
from pathlib import Path

import pytest

from apmx.utils.yaml_io import load_yaml_str

ROOT = Path(__file__).resolve().parents[2]
ACTIONS = ROOT / ".github/actions"


def _installer():
    spec = importlib.util.spec_from_file_location("apmx_setup", ACTIONS / "setup/install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


install = _installer()


def _release(directory: Path, version: str, target: str, members: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    name = install.archive_name(version, target)
    archive = directory / name
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive, "w") as stream:
            for member, data in members.items():
                stream.writestr(member, data)
    else:
        with tarfile.open(archive, "w:gz") as stream:
            for member, data in members.items():
                info = tarfile.TarInfo(member)
                if isinstance(data, tuple):
                    info.type, info.linkname = tarfile.SYMTYPE, data[1]
                    stream.addfile(info)
                    continue
                info.size, info.mode = len(data), 0o755
                stream.addfile(info, io.BytesIO(data))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (directory / f"{name}.sha256").write_text(f"{digest}  {name}\n", encoding="ascii")
    (directory / "release-manifest.json").write_text(
        json.dumps({"schema": "apmx-release/1", "version": version, "archives": {name: digest}})
    )
    return archive


def _install(tmp_path, target="linux-x86_64", **kwargs):
    return install.install(
        "0.5.0",
        source=str(tmp_path / "release"),
        work=tmp_path / "work",
        tools=tmp_path / "tools",
        target_name=target,
        **kwargs,
    )


@pytest.mark.parametrize("target", ["linux-x86_64", "windows-x86_64"])
def test_verified_archive_is_installed(tmp_path, target) -> None:
    executable = "apmx.exe" if target.startswith("windows") else "apmx"
    archive = _release(
        tmp_path / "release", "0.5.0", target, {f"apmx-{target}/{executable}": b"binary"}
    )
    bundle, digest = _install(tmp_path, target)
    assert bundle == tmp_path / "tools/apmx/0.5.0" / target / f"apmx-{target}"
    assert (bundle / executable).read_bytes() == b"binary"
    assert digest == hashlib.sha256(archive.read_bytes()).hexdigest()
    _install(tmp_path, target, pinned=digest.upper())


def test_checksum_manifest_and_pin_must_all_agree(tmp_path) -> None:
    archive = _release(
        tmp_path / "release", "0.5.0", "linux-x86_64", {"apmx-linux-x86_64/apmx": b"x"}
    )
    with pytest.raises(install.SetupError, match="pinned sha256"):
        _install(tmp_path, pinned="0" * 64)
    manifest = tmp_path / "release/release-manifest.json"
    original = manifest.read_text()
    manifest.write_text(original.replace('"0.5.0"', '"0.4.2"'))
    with pytest.raises(install.SetupError, match="does not describe this version"):
        _install(tmp_path)
    manifest.write_text(original)
    archive.write_bytes(archive.read_bytes() + b"tampered")
    with pytest.raises(install.SetupError, match=r"does not match .*\.sha256"):
        _install(tmp_path)


@pytest.mark.parametrize(
    "member", ["../escape", "/etc/passwd", "other-root/apmx", "apmx-linux-x86_64/../../x"]
)
def test_archive_members_outside_the_bundle_are_refused(tmp_path, member) -> None:
    _release(
        tmp_path / "release",
        "0.5.0",
        "linux-x86_64",
        {"apmx-linux-x86_64/apmx": b"x", member: b"evil"},
    )
    with pytest.raises(install.SetupError, match="refusing archive member"):
        _install(tmp_path)


@pytest.mark.skipif(sys.platform == "win32", reason="macOS archive symlinks need POSIX links")
def test_internal_symlinks_install_but_escaping_links_are_refused(tmp_path) -> None:
    root = "apmx-macos-arm64"
    members = {
        f"{root}/apmx": b"x",
        f"{root}/_internal/Python.framework/Python": b"lib",
        f"{root}/_internal/Python": ("link", "Python.framework/Python"),
    }
    _release(tmp_path / "release", "0.5.0", "macos-arm64", members)
    bundle, _ = _install(tmp_path, "macos-arm64")
    assert (bundle / "_internal/Python").read_bytes() == b"lib"
    members[f"{root}/_internal/escape"] = ("link", "../../../../../../etc/passwd")
    _release(tmp_path / "release2", "0.5.0", "macos-arm64", members)
    with pytest.raises(tarfile.TarError):
        install.install(
            "0.5.0",
            source=str(tmp_path / "release2"),
            work=tmp_path / "work2",
            tools=tmp_path / "tools2",
            target_name="macos-arm64",
        )


def test_runner_targets_and_versions() -> None:
    assert install.target("Linux", "x86_64") == "linux-x86_64"
    assert install.target("Linux", "aarch64") == "linux-arm64"
    assert install.target("Darwin", "arm64") == "macos-arm64"
    assert install.target("Windows", "AMD64") == "windows-x86_64"
    with pytest.raises(install.SetupError):
        install.target("Windows", "ARM64")
    with pytest.raises(install.SetupError, match="invalid apmx version"):
        install.install("latest", source=".", work=Path("."), tools=Path("."))


def test_action_archive_names_match_the_release_tooling() -> None:
    spec = importlib.util.spec_from_file_location("apmx_release", ROOT / "scripts/release.py")
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    for target in release.TARGETS:
        assert install.archive_name("0.5.0", target) == release.archive_name("0.5.0", target)
        system, _, machine = target.partition("-")
        os_name = {"linux": "Linux", "macos": "Darwin", "windows": "Windows"}[system]
        assert install.target(os_name, machine) == target


def test_actions_pin_third_party_steps_and_keep_privilege_out_of_setup() -> None:
    for name in ("setup", "attest"):
        action = load_yaml_str((ACTIONS / name / "action.yml").read_text())
        assert action["runs"]["using"] == "composite"
        for step in action["runs"]["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"]), step["uses"]
    attest = (ACTIONS / "attest/action.yml").read_text()
    assert "apmx audit --offline" in attest and "predicate.py" in attest
    assert "subject-checksums" in attest
    setup = (ACTIONS / "setup/action.yml").read_text()
    assert "id-token" not in setup and "install.py" in setup


def _workflow(name: str) -> dict:
    return load_yaml_str((ROOT / ".github/workflows" / name).read_text())


def test_run_workflow_keeps_the_agent_away_from_checks_and_signing() -> None:
    run = _workflow("run.yml")
    jobs = run["jobs"]
    assert run["permissions"] == {}
    assert jobs["produce"]["permissions"] == {"contents": "read"}
    assert jobs["check"]["permissions"] == {"contents": "read"}
    assert jobs["attest"]["permissions"] == {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
    }
    assert jobs["check"]["needs"] == ["target", "produce"] and jobs["attest"]["needs"] == [
        "target",
        "check",
    ]
    text = (ROOT / ".github/workflows/run.yml").read_text()
    # Only the produce job sees the agent token or runs the factory with an agent.
    for name in ("target", "check", "attest", "deliver"):
        job = str(jobs[name])
        assert "agent-token" not in job and "copilot" not in job.lower()
    assert text.count("secrets.agent-token") == 1
    # The check job replays outputs; the attest job never checks out the caller's code.
    assert "apmx check" in str(jobs["check"]["steps"])
    # Whatever is checked, the checks and what they install are contained.
    assert jobs["check"]["env"]["APMX_CONTAIN_CHECKS"] == "1"
    for step in jobs["attest"]["steps"]:
        if str(step.get("uses", "")).startswith("actions/checkout@"):
            assert step["with"]["repository"] == "${{ job.workflow_repository }}"
    assert any(
        step.get("uses") == "./apmx/.github/actions/attest" for step in jobs["attest"]["steps"]
    )


def test_the_agents_job_runs_a_fixed_copilot() -> None:
    text = _script("produce", "Install the Copilot CLI")
    assert re.search(r"@github/copilot@\d+\.\d+\.\d+$", text.strip())


def test_the_caller_does_not_choose_the_code_of_any_job() -> None:
    run = _workflow("run.yml")
    inputs = (run.get("on") or run[True])["workflow_call"]["inputs"]
    assert not [name for name in inputs if name.startswith("apmx")]
    for name in ("produce", "check", "attest", "deliver"):
        (own,) = [
            step["with"]
            for step in run["jobs"][name]["steps"]
            if str(step.get("uses", "")).startswith("actions/checkout@")
            and step["with"]["path"] == "apmx"
        ]
        assert own["repository"] == "${{ job.workflow_repository }}"
        assert own["ref"] == "${{ job.workflow_sha }}"


def _script(job: str, name: str) -> str:
    (step,) = [
        step for step in _workflow("run.yml")["jobs"][job]["steps"] if name in step.get("name", "")
    ]
    return step["run"]


def _bash(script: str, cwd: Path, **env: str) -> subprocess.CompletedProcess:
    (cwd / "output").touch()
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=cwd,
        env={**os.environ, "RUNNER_TEMP": str(cwd), "GITHUB_OUTPUT": str(cwd / "output"), **env},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.skipif(sys.platform != "linux", reason="run.yml's jobs run on Linux")
def test_a_replaced_artifact_is_refused(tmp_path) -> None:
    receipt = tmp_path / "receipt/receipt.intoto.jsonl"
    receipt.parent.mkdir()
    receipt.write_text("one\n")
    digest = hashlib.sha256(receipt.read_bytes()).hexdigest()
    script = _script("attest", "The receipt is the one")
    assert _bash(script, tmp_path, RECEIPT=digest, PREFIX=".").returncode == 0
    assert _bash(script, tmp_path, RECEIPT=digest, PREFIX="").returncode == 1
    receipt.write_text("another\n")
    assert _bash(script, tmp_path, RECEIPT=digest, PREFIX=".").returncode != 0

    delivered = tmp_path / "delivery/src/app.py"
    delivered.parent.mkdir(parents=True)
    delivered.write_text("one\n")
    package = "true" + _script("check", "Package the receipt").split('--output "$RUNNER_TEMP"')[1]
    assert _bash(package, tmp_path).returncode == 0
    digest = (tmp_path / "output").read_text().strip().removeprefix("delivery=")
    script = _script("deliver", "The delivery is the one")
    assert _bash(script, tmp_path, DELIVERY=digest).returncode == 0
    delivered.write_text("another\n")
    assert _bash(script, tmp_path, DELIVERY=digest).returncode == 1

    (tmp_path / "target").mkdir()
    (tmp_path / "target/target.tar").write_bytes(b"another")
    for job in ("produce", "check"):
        script = _script(job, "Unpack the target")
        assert _bash(script, tmp_path, TREE="0" * 64).returncode != 0
        assert not (tmp_path / "caller").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="run.yml's jobs run on Linux")
def test_a_branch_must_contain_the_commit_the_workflow_runs_on(tmp_path) -> None:
    def git(*args: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        command = ["git", "-C", str(tmp_path / "target"), *identity, *args]
        return subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()

    (tmp_path / "target").mkdir()
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "old")
    git("branch", "work")
    git("commit", "-q", "--allow-empty", "-m", "new")
    main = git("rev-parse", "HEAD")
    env = {
        "TARGET": "",
        "BRANCH": "work",
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_SHA": main,
        "GITHUB_REF_NAME": "main",
        "GITHUB_RUN_ATTEMPT": "1",
    }
    script = _script("target", "Resolve the base commit")
    git("update-ref", "refs/remotes/origin/work", "work")
    behind = _bash(script, tmp_path, **env)
    assert behind.returncode == 1 and "merge main into the branch first" in behind.stdout
    git("switch", "-q", "work")
    git("merge", "-q", "--no-ff", "-m", "merge", "main")
    git("update-ref", "refs/remotes/origin/work", "work")
    assert _bash(script, tmp_path, **env).returncode == 0
    head = git("rev-parse", "work")
    assert f"commit={main}\nhead={head}\n" in (tmp_path / "output").read_text()
    again = _bash(script, tmp_path, **{**env, "GITHUB_RUN_ATTEMPT": "2"})
    assert again.returncode == 1 and "Start a new run" in again.stdout


def test_artifacts_are_downloaded_before_apmx_is_fetched() -> None:
    for name, job in _workflow("run.yml")["jobs"].items():
        steps = job["steps"]
        own = [n for n, step in enumerate(steps) if (step.get("with") or {}).get("path") == "apmx"]
        assert name == "target" or own, name
        for number, step in enumerate(steps):
            if str(step.get("uses", "")).startswith("actions/download-artifact@"):
                assert number < own[0], name


def test_a_checked_branch_is_signed_only_after_the_signer_read_git_itself() -> None:
    (attest,) = [
        step["with"]
        for step in _workflow("run.yml")["jobs"]["attest"]["steps"]
        if step.get("id") == "attest"
    ]
    # Not from the check job: this workflow's own commit, and the target job's.
    assert attest["base"] == "${{ github.sha }}"
    assert attest["head"] == "${{ needs.target.outputs.head }}"
    assert "inputs.branch != ''" in attest["repository"]
    fetch = _script("attest", "Fetch the branch's commits")
    assert "--bare" in fetch and "checkout" not in fetch


def _secrets(job: dict) -> set[str]:
    return set(re.findall(r"secrets\.([\w-]+)", str(job)))


def test_target_credentials_never_reach_the_agent() -> None:
    """Platform mode: the target credential lives only in jobs that run no agent and no candidate code."""
    run = _workflow("run.yml")
    jobs = run["jobs"]
    declared = (run.get("on") or run[True])["workflow_call"]["secrets"]
    assert set(declared) == {"agent-token", "target-app-private-key", "target-token"}
    assert {name: _secrets(job) for name, job in jobs.items()} == {
        "target": {"target-app-private-key", "target-token"},
        "produce": {"agent-token"},
        "check": set(),
        "attest": set(),
        "deliver": {"target-app-private-key", "target-token"},
    }
    # The agent's job gets the target tree as an artifact: no target checkout, no token.
    produce = jobs["produce"]
    assert produce["needs"] == "target" and produce["permissions"] == {"contents": "read"}
    for step in produce["steps"]:
        uses = str(step.get("uses", ""))
        if uses.startswith("actions/checkout@"):
            assert "token" not in step["with"] and step["with"]["persist-credentials"] is False
            assert step["with"].get("repository") in (None, "${{ job.workflow_repository }}")
    assert "target-repository" not in str(produce.get("env", {}))
    assert "run_stage.py credentials" in str(produce["steps"])
    # The target job fetches without persisting credentials and runs no apmx and no agent.
    target = jobs["target"]
    (checkout,) = [
        s for s in target["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")
    ]
    assert checkout["with"]["persist-credentials"] is False
    assert "tar --exclude=./.git" in str(target["steps"])
    for name in ("target", "deliver"):
        steps = str(jobs[name]["steps"])
        assert "apmx " not in steps.replace("apmx/", "") and "copilot" not in steps.lower()
        assert "setup" not in steps and "requirements" not in steps
        assert jobs[name]["permissions"] == {"contents": "read"}
    # App tokens are minted per job and scoped to the one target repository.
    minted = {
        name: step["with"]
        for name in ("target", "deliver")
        for step in jobs[name]["steps"]
        if str(step.get("uses", "")).startswith("actions/create-github-app-token@")
    }
    assert minted["target"]["permission-contents"] == "read"
    assert "permission-pull-requests" not in minted["target"]
    assert minted["deliver"]["permission-contents"] == "write"
    assert minted["deliver"]["permission-pull-requests"] == "write"
    for values in minted.values():
        assert values["repositories"] == "${{ steps.split.outputs.name }}"
        assert not any(key.startswith("permission-workflows") for key in values)
    deliver = jobs["deliver"]
    assert deliver["needs"] == ["target", "check", "attest"]
    assert "inputs.target-repository != ''" in deliver["if"]
    assert "run_deliver.py deliver" in str(deliver["steps"])


def _job_text(name: str) -> str:
    """The raw run.yml text of one job (env, with: and run: included)."""
    text = (ROOT / ".github/workflows/run.yml").read_text()
    start = text.index(f"\n  {name}:\n")
    following = re.search(r"\n  [\w-]+:\n", text[start + 1 :])
    return text[start : start + 1 + following.start()] if following else text[start:]


def test_produce_and_check_never_reference_target_secrets() -> None:
    """The agent's job and the replay job hold no App key and no target token, anywhere."""
    for name in ("produce", "check"):
        text = _job_text(name)
        assert "secrets.target-" not in text and "target-app-private-key" not in text, name
        assert "create-github-app-token" not in text and "target-token" not in text, name
    assert "secrets.agent-token" in _job_text("produce")
    assert "secrets.agent-token" not in _job_text("check")
    # Each secret is referenced only by the steps that use it.
    jobs = _workflow("run.yml")["jobs"]
    users = {
        name: [
            step.get("uses", step.get("name", "")).split("@")[0]
            for step in job["steps"]
            if "secrets." in str(step)
        ]
        for name, job in jobs.items()
    }
    assert users == {
        "target": ["actions/create-github-app-token", "actions/checkout"],
        "produce": ["Run the factory (agent; untrusted outputs)"],
        "check": [],
        "attest": [],
        "deliver": [
            "actions/create-github-app-token",
            "Push the delivered files and open or update the pull request (runs no candidate code)",
        ],
    }


def test_deliver_never_executes_candidate_code() -> None:
    """Deliver checks out only apmx's own scripts, installs nothing and runs only run_deliver.py."""
    deliver = _workflow("run.yml")["jobs"]["deliver"]
    actions = {str(step["uses"]).split("@")[0] for step in deliver["steps"] if "uses" in step}
    assert actions == {
        "actions/checkout",
        "actions/create-github-app-token",
        "actions/download-artifact",
        "actions/upload-artifact",
    }
    for step in deliver["steps"]:
        if str(step.get("uses", "")).startswith("actions/checkout@"):
            assert step["with"]["repository"] == "${{ job.workflow_repository }}"
            assert step["with"]["ref"] == "${{ job.workflow_sha }}"
    runs = [step["run"] for step in deliver["steps"] if "run" in step]
    assert len(runs) == 3 and runs[0].lstrip().startswith('cd "$RUNNER_TEMP/delivery"')
    assert runs[1].lstrip().startswith("{ echo")
    assert runs[2].strip().startswith("python3 apmx/scripts/run_deliver.py deliver")
    for word in ("pip", "npm", "uv ", "make", "setup", "apmx check", "apmx audit", "bash ", "sh "):
        assert word not in " ".join(runs), word


def test_workflows_pin_every_third_party_action() -> None:
    for path in [*(ROOT / ".github/workflows").glob("*.yml"), *ACTIONS.glob("*/action.yml")]:
        document = load_yaml_str(path.read_text())
        steps = [
            step for job in (document.get("jobs") or {}).values() for step in job.get("steps", [])
        ] + list((document.get("runs") or {}).get("steps", []))
        for step in steps:
            uses = step.get("uses")
            if uses and not uses.startswith("./"):
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", uses), (path.name, uses)


def test_published_action_refs_and_defaults_name_one_release() -> None:
    """Documented setup/attest/run.yml refs and their defaults name the same release.

    That is this version, or the newest release while main carries a development number.
    """
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    setup = load_yaml_str((ACTIONS / "setup/action.yml").read_text())
    version = setup["inputs"]["version"]["default"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    assert version == project or ".dev" in project
    documents = [
        ROOT / "README.md",
        *(ROOT / "docs").glob("*.md"),
        *(ROOT / "examples/accept-factory-prs").iterdir(),
        *(ROOT / "examples/factory-platform").iterdir(),
        *(
            path
            for path in (ROOT / "site/src").rglob("*")
            if path.suffix in {".md", ".mdx", ".astro"}
        ),
    ]
    assert any(path.parts[-4:-1] == ("content", "docs", "docs") for path in documents)
    refs = set()
    for path in documents:
        # Recorded audit output ("signed by <workflow>@<ref>") names the signer of a past
        # delivery, not a ref to use, so it may name an earlier release.
        refs.update(
            re.findall(
                r"(?<!signed by )"
                r"danielmeppiel/apmx/\.github/(?:actions/\w+|workflows/run\.yml)@([\w./-]*\w)",
                path.read_text(),
            )
        )
    assert refs and refs <= {f"v{version}", f"refs/tags/v{version}"}


def _predicate():
    spec = importlib.util.spec_from_file_location("apmx_predicate", ACTIONS / "attest/predicate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GOLDEN = ROOT / "tests/unit/contracts/golden/receipt-v2/receipt.intoto.jsonl"


def test_the_bundle_attestation_carries_every_line_in_order() -> None:
    from apmx.audit import verifier

    predicate = _predicate()
    receipt, _ = verifier.inspect(GOLDEN)
    carried = predicate.bundle_predicate(GOLDEN)["lines"]
    assert [verifier.line_digest(verifier.normalized(item)) for item in carried] == (
        receipt.facts["lineDigests"]
    )
    assert predicate.BUNDLE_TYPE == verifier.BUNDLE_TYPE
    attest = (ACTIONS / "attest/action.yml").read_text()
    assert attest.count("actions/attest@") == 2 and verifier.BUNDLE_TYPE in attest


def test_summary_is_a_slsa_vsa_binding_every_line(tmp_path) -> None:
    from datetime import datetime

    from apmx.audit import verifier

    predicate = _predicate()
    receipt, failure = verifier.inspect(GOLDEN)
    assert failure is None
    report = {"facts": receipt.facts}
    claims = {
        "job_workflow_ref": "acme/platform/.github/workflows/run.yml@refs/tags/v1",
        "job_workflow_sha": "c" * 40,
    }
    document = predicate.summary(
        GOLDEN,
        prefix=predicate.prefix_of("app"),
        verifier=predicate.verifier_id(claims),
        resource=predicate.resource_uri({"GITHUB_REPOSITORY": "acme/shop", "GITHUB_SHA": "a" * 40}),
        report=report,
        now=datetime(2026, 10, 21, tzinfo=UTC),
    )
    body = document["predicate"]
    assert document["predicateType"] == "https://slsa.dev/verification_summary/v1"
    assert body["verifier"]["id"] == (
        "https://github.com/acme/platform/.github/workflows/run.yml@" + "c" * 40
    )
    assert body["verificationResult"] == "PASSED" and body["verifiedLevels"] == []
    assert body["policy"]["digest"]["sha256"] == receipt.definition_sha256
    assert [item["digest"]["sha256"] for item in body["inputAttestations"]] == (
        receipt.facts["lineDigests"]
    )
    assert document["subject"][0]["name"] == "app/docs/checkout.md"
    combined = verifier.bundle_bytes([*receipt.statements, verifier.normalized(document)])
    bundle = tmp_path / "receipt.intoto.jsonl"
    bundle.write_bytes(combined)
    parsed, failure = verifier.inspect(bundle)
    assert failure is None, failure
    assert parsed.facts["subjectPrefix"] == "app/"
    with pytest.raises(ValueError, match="unsafe"):
        predicate.prefix_of("../x")
    with pytest.raises(ValueError, match="no job workflow"):
        predicate.verifier_id({"job_workflow_ref": "x", "job_workflow_sha": "y"})
