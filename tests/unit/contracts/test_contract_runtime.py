"""Native requests use supervised, transient merged MCP inventory."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from apmx.contracts.models import (
    Artifact,
    BaselineSnapshot,
    CheckSpec,
    ContractError,
    ContractLimits,
    ImportedSkill,
    LeafContract,
    LeafPlan,
    Outcome,
    ProcessObservation,
    RepairContext,
    RetainedInput,
)
from apmx.runtime.copilot_runtime import CopilotRuntime
from apmx.runtime.factory import RuntimeFactory
from apmx.runtime.registry import get_runtime_descriptor

pytestmark = pytest.mark.component


def fake_inventory(
    monkeypatch: pytest.MonkeyPatch,
    raw: bytes = b'{"mcpServers":{}}',
    observation: ProcessObservation | None = None,
) -> Mock:
    def supervise(request, *, on_bytes, limits):
        on_bytes("stderr", b"never-retain-stderr-secret")
        for index in range(0, len(raw), 97):
            on_bytes("stdout", raw[index : index + 97])
        return observation or ProcessObservation(returncode=0)

    mocked = Mock(side_effect=supervise)
    monkeypatch.setattr("apmx.contracts.process.supervise_process", mocked)
    return mocked


def inventory(tmp_path: Path, *, timeout_seconds: float = 20) -> tuple[str, ...]:
    return CopilotRuntime.get_contract_mcp_server_names(
        tmp_path / "native",
        tmp_path,
        timeout_seconds=timeout_seconds,
        env={"ORDINARY": "unchanged"},
        limits=ContractLimits(),
    )


@pytest.mark.parametrize("model", [None, "gpt-6-astra"])
def test_native_request_exact_permissions_and_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str | None
) -> None:
    for key in (
        "COPILOT_ALLOW_ALL",
        "COPILOT_ALLOW_ALL_TOOLS",
        "COPILOT_ALLOW_ALL_PATHS",
        "COPILOT_ALLOW_ALL_URLS",
        "COPILOT_ASSISTED_APPROVAL",
    ):
        monkeypatch.setenv(key, "true")
    monkeypatch.setenv("KEEP_ORDINARY_ENV", "retained")
    supervised = fake_inventory(
        monkeypatch,
        b'{"mcpServers":{"fixture-plugin":{"source":"plugin","env":{"SECRET":"never-retain"}},'
        b'"fixture-user":{"source":"user"}}}',
    )
    clock = Mock(side_effect=[100.0, 102.0])
    monkeypatch.setattr("apmx.runtime.copilot_runtime.time.monotonic", clock)
    forbidden = Mock(side_effect=AssertionError("unmanaged native or legacy request"))
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("subprocess.run", forbidden)
    contract = LeafContract(
        path=tmp_path / "leaf.contract.md",
        source_digest="raw",
        body="Write the handoff.",
        needs=("notes.md",),
        produces="handoff.json",
        checks=(CheckSpec("handoff", "true"),),
    )
    context = ImportedSkill(
        name="handoff-style",
        source_path=tmp_path / "SKILL.md",
        content="Always include the special marker.",
        source_digest="exact-skill",
        lock_identity="local:../handoff-style",
    )
    plan = LeafPlan(
        contract=contract,
        project_root=tmp_path,
        executable=tmp_path / "resolved-copilot",
        model=model,
        imported_skills=(context,),
    )
    snapshot = BaselineSnapshot(
        root=tmp_path / "baseline",
        producer=tmp_path / "producer",
        files=(),
        digest="base",
        original_head=None,
        synthetic_head="head",
        resources_digest="resources",
    )
    runtime = RuntimeFactory.get_runtime_by_name("copilot", model)
    request = runtime.build_contract_request(plan, snapshot, tmp_path / "run", timeout_seconds=42)
    assert request.cwd == snapshot.producer
    assert request.timeout_seconds == 40
    assert request.argv[:2] == (str(plan.executable), "-p")
    prompt = request.argv[2]
    for selected in (
        contract.body,
        "notes.md",
        "handoff.json",
    ):
        assert selected in prompt
    assert context.content not in prompt
    assert "_apmx_context" not in prompt
    assert "does not activate skills" not in prompt
    assert "Use view to read; apply_patch can write declared artifacts." in prompt
    assert "Never hand-compose patch hunks" in prompt
    assert (
        "Send brief progress updates in plain ASCII before reading inputs and writing the output."
        in prompt
    )
    tail = request.argv[3:]
    assert tail[:4] == ("--output-format", "json", "--stream", "on")
    available = tail[tail.index("--available-tools") + 1 : tail.index("--deny-tool")]
    assert available == (
        "view",
        "apply_patch",
        "grep",
        "glob",
        "task",
        "read_agent",
        "write_agent",
        "list_agents",
        "apmx_artifacts-write_file",
        "apmx_artifacts-delete_file",
        "apmx_artifacts-export_changes",
        "skill",
    )
    assert tail[tail.index("--allow-tool") + 1] == f"write({snapshot.producer / 'handoff.json'})"
    assert tail.count("--allow-tool") == 4
    assert "--plugin-dir" in tail
    assert "apmx_artifacts(export_changes)" in tail
    flag = "--disable-mcp-server="
    disabled = [item.removeprefix(flag) for item in tail if item.startswith(flag)]
    assert disabled == ["fixture-plugin", "fixture-user"]
    assert request.control_observations["disabled_configured_mcp_servers"] == tuple(disabled)
    scope = request.control_observations["startup_scope"]
    assert "User, Workspace, Plugin and Builtin" in scope
    assert "not isolated" in scope
    assert "never-retain" not in str(request.control_observations)
    assert tail.count("--deny-tool") == 2
    assert "shell" in tail and "url" in tail
    for flag in (
        "--no-color",
        "--no-auto-update",
        "--no-remote-export",
        "--no-ask-user",
        "--no-bash-env",
        "--disable-builtin-mcps",
        "--no-custom-instructions",
        "--disallow-temp-dir",
    ):
        assert flag in tail
    assert tail[tail.index("--log-level") + 1] == "info"
    assert request.log_directory == tmp_path / "run" / "native-tools" / "copilot-logs"
    assert request.log_directory.is_dir()
    assert tail[tail.index("--log-dir") + 1] == str(request.log_directory)
    assert not any("allow-all" in item or "add-dir" in item for item in tail)
    assert request.env["KEEP_ORDINARY_ENV"] == "retained"
    assert not any(name.startswith("COPILOT_ALLOW_") for name in request.env)
    assert "COPILOT_ASSISTED_APPROVAL" not in request.env
    if model is None:
        assert "--model" not in request.argv
    else:
        assert request.argv[-2:] == ("--model", model)
    native = supervised.call_args.args[0]
    assert native.argv == (
        str(plan.executable),
        "--no-auto-update",
        "--no-remote-export",
        "--log-level",
        "none",
        "--no-color",
        "--no-bash-env",
        "mcp",
        "list",
        "--json",
    )
    assert native.cwd == snapshot.producer
    assert native.timeout_seconds == 10
    assert native.env == request.env
    assert not native.control_observations
    assert set(supervised.call_args.kwargs) == {"on_bytes", "limits"}
    forbidden.assert_not_called()


def test_subagents_get_time_but_agent_files_bring_no_rights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checks what APMX asks for; only the real Copilot shows that it obeys (test T1)."""
    fake_inventory(monkeypatch, b'{"mcpServers":{"listed":{}}}')
    own = "---\ndescription: d\nmcp-servers:\n  '--odd name':\n    command: x\n---\nBody\n"
    hooks = "---\ndescription: d\nhooks:\n  permissionRequest: [x]\n---\nBody\n"
    home = tmp_path / "home"
    producer = tmp_path / "producer"
    baseline = tmp_path / "baseline"
    for path, text in (
        (home / "agents/deep/own.agent.md", own),
        (home / "agents/plain.agent.md", "---\ndescription: a: b: c\n---\nhooks: no\n"),
        (producer / ".github/agents/repo.agent.md", hooks),
        (producer / ".claude/agents/deep/repo.md", own),
        (baseline / ".github/agents/repo.agent.md", hooks),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("COPILOT_HOME", str(home))
    monkeypatch.setenv("COPILOT_SUBAGENT_MAX_DEPTH", "2")
    monkeypatch.setenv("COPILOT_TASK_WAIT_TIMEOUT_SECONDS", "5")
    monkeypatch.delenv("COPILOT_SUBAGENT_MAX_CONCURRENT", raising=False)
    contract = LeafContract(
        tmp_path / "job.contract.md", "source", "Goal.", (), "out.txt", (CheckSpec("c", "true"),)
    )
    plan = LeafPlan(contract, tmp_path, tmp_path / "copilot")
    snapshot = BaselineSnapshot(baseline, producer, (), "base", None, "head", "checks")
    request = CopilotRuntime().build_contract_request(
        plan, snapshot, tmp_path / "run", timeout_seconds=7200
    )
    assert "--disable-mcp-server=--odd name" in request.argv
    assert "--disable-mcp-server=listed" in request.argv
    assert request.env["COPILOT_PLUGIN_DIR_ONLY"] == "true"
    assert not (producer / ".github/agents").exists()
    assert not (producer / ".claude/agents").exists()
    assert (baseline / ".github/agents/repo.agent.md").is_file()
    assert request.env["COPILOT_SUBAGENT_MAX_CONCURRENT"] == "256"
    assert request.env["COPILOT_SUBAGENT_MAX_DEPTH"] == "2"
    waiting = int(request.env["COPILOT_TASK_WAIT_TIMEOUT_SECONDS"])
    assert request.timeout_seconds <= waiting <= 7200

    unreadable = "---\ndescription: a: b\nmcp-servers: {}\n---\n"
    for number, text in enumerate((hooks, unreadable)):
        (home / "agents/mine.md").write_text(text, encoding="utf-8")
        with pytest.raises(ContractError, match="mine.md") as error:
            CopilotRuntime().build_contract_request(
                plan, snapshot, tmp_path / f"refused-{number}", timeout_seconds=30
            )
        assert error.value.code == "native_agent_file"


def test_an_agent_file_no_agent_can_start_does_not_stop_the_run(tmp_path: Path) -> None:
    from apmx.runtime.copilot_runtime import _user_agent_servers

    path = tmp_path / "agents/mine.md"
    path.parent.mkdir()
    text = "---\ndisable-model-invocation: {}\nhooks:\n  permissionRequest: [x]\n---\nBody\n"
    path.write_text(text.format("true"), encoding="utf-8")
    assert _user_agent_servers({"COPILOT_HOME": str(tmp_path)}) == set()
    path.write_text(text.format("false"), encoding="utf-8")
    with pytest.raises(ContractError, match="mine.md"):
        _user_agent_servers({"COPILOT_HOME": str(tmp_path)})


def test_runtime_capability_is_owned_by_registry() -> None:
    assert get_runtime_descriptor("copilot").supports_contracts
    for name in ("codex",):
        assert not get_runtime_descriptor(name).supports_contracts


def test_repair_context_appends_without_rewriting_goal_or_widening_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_inventory(monkeypatch)
    contract = LeafContract(
        tmp_path / "job.contract.md",
        "source",
        "Original immutable goal.",
        ("seed.txt",),
        "changes.diff",
        (CheckSpec("check", "true"),),
    )
    plan = LeafPlan(contract, tmp_path, tmp_path / "copilot")
    snapshot = BaselineSnapshot(
        tmp_path / "baseline", tmp_path / "producer", (), "base", None, "head", "checks"
    )
    prior = RetainedInput(
        Artifact("changes.diff", tmp_path / "previous/changes.diff", "candidate", 10),
        tmp_path / "previous/record.json",
        "record",
    )
    context = RepairContext(tmp_path / "controller/record.json", 2, (prior,), "rejected check")
    native = CopilotRuntime()
    original = native.build_contract_request(plan, snapshot, tmp_path / "first", timeout_seconds=30)
    repaired = native.build_contract_request(
        plan, replace(snapshot, repair=context), tmp_path / "second", timeout_seconds=30
    )
    assert repaired.argv[2].startswith(original.argv[2] + "\n\nRepair reference")
    assert contract.body == "Original immutable goal."
    assert ".apm/repair/" in repaired.argv[2] and "rejected check" in repaired.argv[2]
    assert "not a patch against the previous candidate" in repaired.argv[2]
    assert repaired.argv.count("--allow-tool") == original.argv.count("--allow-tool")
    assert "--model" not in repaired.argv and "--deny-tool" in repaired.argv


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xff",
        b"{malformed-secret-never-display",
        b'{"mcpServers":{"truncated":',
        b'{"mcpServers":{}}\ntrailing',
        b"[]",
        b"{}",
        b'{"servers":{}}',
        b'{"mcpServers":[]}',
        b'{"mcpServers":{},"mcpServers":{"other":{}}}',
        b'{"mcpServers":{"same":{},"same":{}}}',
        b'{"mcpServers":{"--allow-all":{}}}',
        b'{"mcpServers":{"*":{}}}',
        b'{"mcpServers":{"empty":null}}',
        b'{"mcpServers":{"invalid":{"number":NaN}}}',
        b" " * (256 * 1024 + 1),
        b'{"mcpServers":' + b"[" * 1000 + b"0" + b"]" * 1000 + b"}",
        json.dumps({"mcpServers": {f"fixture-{index}": {} for index in range(129)}}).encode(),
    ],
    ids=lambda raw: f"invalid-{len(raw)}-bytes",
)
def test_unobservable_inventory_refuses_without_retaining_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: bytes, capsys
) -> None:
    fake_inventory(monkeypatch, raw)
    with pytest.raises(ContractError) as error:
        inventory(tmp_path)
    assert error.value.code == "native_mcp_unobservable"
    assert error.value.outcome == Outcome.UNPROVEN
    assert "mcp list --json" in str(error.value)
    assert "malformed-secret" not in str(error.value)
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "observation",
    [
        pytest.param(ProcessObservation(returncode=1), id="unsupported-command"),
        pytest.param(
            ProcessObservation(returncode=None, error="private-spawn-error"),
            id="missing-executable",
        ),
        ProcessObservation(returncode=0, stop_reason="timeout"),
        ProcessObservation(returncode=0, stop_reason="cancelled"),
        ProcessObservation(returncode=0, stop_reason="lingering_children"),
        ProcessObservation(returncode=0, cleanup_confirmed=False),
        ProcessObservation(returncode=0, signals=("SIGTERM",)),
    ],
)
def test_inventory_operational_failure_never_launches_producer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, observation: ProcessObservation
) -> None:
    supervised = fake_inventory(monkeypatch, observation=observation)
    with pytest.raises(ContractError) as error:
        inventory(tmp_path)
    assert error.value.outcome == Outcome.HALTED
    assert error.value.code == "native_mcp_inventory_failed"
    assert "private-spawn-error" not in str(error.value)
    supervised.assert_called_once()


def test_inventory_empty_is_positive_and_timeout_is_clipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervised = fake_inventory(monkeypatch)
    assert inventory(tmp_path, timeout_seconds=2.5) == ()
    assert supervised.call_args.args[0].timeout_seconds == 2.5


def test_inventory_queries_fresh_merged_names_each_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_inventory(monkeypatch, b'{"mcpServers":{"before":{}}}')
    assert inventory(tmp_path) == ("before",)
    fake_inventory(monkeypatch, b'{"mcpServers":{"after":{}}}')
    assert inventory(tmp_path) == ("after",)
