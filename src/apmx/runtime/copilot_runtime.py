"""Native Copilot contract protocol; no APM runtime installation."""

import glob
import json
import math
import os
import re
import shutil
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from ..contracts.models import BaselineSnapshot, ContractLimits, LeafPlan, ProcessRequest
from .contract_prompt import contract_prompt

if TYPE_CHECKING:
    from ..contracts.member import Seat


def _user_agent_servers(env: Mapping[str, str]) -> set[str]:
    """MCP server names in the user's agent files; refuse files that could widen rights.

    `mcp list` doesn't show these servers, but a subagent of that type would start
    them. An agent file's permissionRequest hook could approve what APMX denies,
    and Copilot has no switch that hides one agent file or its hooks.
    """
    from yaml import YAMLError

    from ..contracts.models import ContractError, Outcome
    from ..utils.yaml_io import loads_frontmatter

    folder = Path(env.get("COPILOT_HOME") or Path.home() / ".copilot") / "agents"
    names: set[str] = set()
    # Unlike rglob, glob follows linked folders, as Copilot may.
    for name in glob.glob("**/*.md", root_dir=folder, recursive=True, include_hidden=True):
        try:
            text = (folder / name).read_text(encoding="utf-8-sig", errors="replace")
            fields = loads_frontmatter(text).metadata
        except OSError:
            continue
        except YAMLError:
            header = text.split("\n---", 1)[0]
            keys = re.findall(r"(?m)^[\"']?(mcp-servers|hooks)[\"']?\s*:", header)
            fields = dict.fromkeys(keys, "unreadable")
        if fields.get("disable-model-invocation") is True:
            continue
        servers = fields.get("mcp-servers") or {}
        if fields.get("hooks") or not (
            isinstance(servers, dict)
            and all(isinstance(key, str) and key and "\0" not in key for key in servers)
        ):
            raise ContractError(
                f"This Copilot agent file has hooks or unreadable tool servers: {folder / name}. "
                "A subagent could use them to get around this run's restrictions. Set "
                "'disable-model-invocation: true' in it, correct it, or move it away. "
                "No producer was launched.",
                code="native_agent_file",
                outcome=Outcome.UNPROVEN,
            )
        names.update(servers)
    return names


class CopilotRuntime:
    def build_contract_request(
        self,
        plan: "LeafPlan",
        snapshot: "BaselineSnapshot",
        run_directory: Path,
        *,
        timeout_seconds: float,
        seat: "Seat | None" = None,
    ) -> "ProcessRequest":
        """Acquire merged startup names and build a narrow producer request."""
        from ..contracts.models import ContractError, Outcome, ProcessRequest
        from ..core.tls_trust import build_child_tls_env
        from ..utils.path_security import ensure_path_within
        from .artifact_tools import NATIVE_TOOL_NAMES, SERVER, TOOLS, configure

        started = time.monotonic()
        outputs = tuple(
            ensure_path_within(snapshot.producer / name, snapshot.producer)
            for name in plan.contract.outputs
        )
        if any(character in str(output) for output in outputs for character in "*?[](){}\r\n\0"):
            raise ContractError(
                "Output location cannot be represented as an exact native write permission.",
                code="unsupported_output_location",
                outcome=Outcome.UNPROVEN,
            )
        argv = [
            str(plan.executable),
            "-p",
            seat.prompt(contract_prompt(plan, snapshot))
            if seat
            else contract_prompt(plan, snapshot),
            "--output-format",
            "json",
            "--stream",
            "on",
            "--no-color",
            "--no-auto-update",
            "--no-remote-export",
            "--no-ask-user",
            "--no-bash-env",
            "--log-level",
            "info",
            "--available-tools",
            "view",
            "apply_patch",
            "grep",
            "glob",
            "task",
            "read_agent",
            "write_agent",
            "list_agents",
            *NATIVE_TOOL_NAMES,
            *((seat.tool,) if seat else ()),
            *(("skill",) if any(item.kind == "skill" for item in plan.imported_skills) else ()),
            "--deny-tool",
            "shell",
            "--deny-tool",
            "url",
            "--disable-builtin-mcps",
            "--no-custom-instructions",
            "--disallow-temp-dir",
        ]
        env = dict(os.environ)
        # Remove broad approval by name only; never inspect credential values.
        for name in tuple(env):
            if name.startswith("COPILOT_ALLOW_") or name in {
                "COPILOT_ASSISTED_APPROVAL",
                "COPILOT_SKIP_PERMISSIONS",
                "COPILOT_YOLO",
            }:
                env.pop(name)
        env = build_child_tls_env(env)
        env.setdefault("COPILOT_SUBAGENT_MAX_CONCURRENT", "256")
        env.setdefault("COPILOT_SUBAGENT_MAX_DEPTH", "128")
        # Installed plug-ins could bring agents with their own tool servers and hooks.
        env["COPILOT_PLUGIN_DIR_ONLY"] = "true"
        # So could the repository's agent files; the baseline keeps them.
        for name in (".github/agents", ".claude/agents"):
            if (snapshot.producer / name).exists():
                shutil.rmtree(snapshot.producer / name)
        disabled_servers = self.get_contract_mcp_server_names(
            plan.executable,
            snapshot.producer,
            timeout_seconds=timeout_seconds,
            env=env,
            limits=plan.limits,
        )
        disabled_servers = tuple(sorted({*disabled_servers, *_user_agent_servers(env)}))
        private = {SERVER, seat.server} if seat else {SERVER}
        if private & {name.casefold() for name in disabled_servers}:
            raise ContractError(
                "A configured MCP server collides with the private artifact tool server.",
                code="native_tool_collision",
            )
        plugin = configure(plan, snapshot, run_directory)
        log_directory = run_directory / "native-tools" / "copilot-logs"
        log_directory.mkdir(mode=0o700)
        argv.extend(("--log-dir", str(log_directory)))
        argv.extend(("--plugin-dir", str(plugin)))
        for output in outputs:
            argv.extend(("--allow-tool", f"write({output})"))
        for name in TOOLS:
            argv.extend(("--allow-tool", f"{SERVER}({name})"))
        if seat:
            argv.extend(("--allow-tool", seat.permission))
            argv.extend(("--session-id", seat.session))
        for name in disabled_servers:
            argv.append(f"--disable-mcp-server={name}")
        if plan.model is not None:
            argv.extend(("--model", plan.model))
        remaining = timeout_seconds - (time.monotonic() - started)
        if remaining <= 0:
            raise ContractError(
                "The attempt watchdog expired during native MCP inventory.", code="attempt_deadline"
            )
        # `-p` otherwise abandons running subagents 600 s after the main agent's last answer.
        env["COPILOT_TASK_WAIT_TIMEOUT_SECONDS"] = str(math.ceil(remaining))
        if seat:
            seat.extend(plugin)
            env["COPILOT_HOOK_ALLOW_LOCALHOST"] = "1"
            # A proxy can't reach this machine's own address.
            upper, lower = env.get("NO_PROXY"), env.get("no_proxy")
            for name, given in (("NO_PROXY", upper or lower), ("no_proxy", lower or upper)):
                if given != "*":
                    env[name] = f"{given},127.0.0.1" if given else "127.0.0.1"
        return ProcessRequest(
            argv=tuple(argv),
            cwd=snapshot.producer,
            timeout_seconds=remaining,
            env=env,
            log_directory=log_directory,
            control_observations={
                "artifact_tools": {
                    "server": SERVER,
                    "tools": TOOLS,
                    "plugin": str(plugin),
                    "scope": "bounded private working files; explicit declared-artifact Git export; not isolation",
                },
                "disabled_configured_mcp_servers": disabled_servers,
                "startup_scope": (
                    "Native mcp list --json inventory: User, Workspace, Plugin and Builtin "
                    "MCP sources. Returned names are disabled for this invocation; "
                    "extensions and the host environment are not isolated."
                ),
            },
        )

    @staticmethod
    def get_contract_mcp_server_names(
        executable: Path,
        project_root: Path,
        *,
        timeout_seconds: float,
        env: Mapping[str, str],
        limits: "ContractLimits",
    ) -> tuple[str, ...]:
        """Acquire the native merged inventory under managed dispatch supervision.

        No model, prompt, config crawler or plan-time native probe is involved.
        Only names survive this call. JSON values and stderr never enter the
        event/log/record pipeline. The native inventory owns source merging;
        extensions and same-identity concurrent config changes remain outside
        any isolation guarantee.
        """
        from ..contracts import process
        from ..contracts.models import ContractError, Outcome, ProcessRequest

        maximum = 256 * 1024
        stdout = bytearray()
        oversized = False

        def receive(stream: str, chunk: bytes) -> None:
            nonlocal oversized
            if stream != "stdout" or oversized:
                return
            if len(stdout) + len(chunk) > maximum:
                oversized = True
                stdout.clear()
                return
            stdout.extend(chunk)

        def refuse(*, operational: bool = False) -> ContractError:
            return ContractError(
                "Native merged MCP inventory could not be established safely. "
                f"Check that the selected executable ({executable}) supports "
                "'mcp list --json' and completes without lingering children. "
                "No producer was launched.",
                code="native_mcp_inventory_failed" if operational else "native_mcp_unobservable",
                outcome=Outcome.HALTED if operational else Outcome.UNPROVEN,
            )

        def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
            value: dict[str, object] = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError("Duplicate configuration key.")
                value[key] = item
            return value

        def parse_names() -> tuple[str, ...] | None:
            """Discard values and decoder exceptions before any refusal escapes."""

            def reject_constant(value: str) -> None:
                raise ValueError("Non-JSON numeric constant.")

            try:
                document = json.loads(
                    stdout, object_pairs_hook=unique_object, parse_constant=reject_constant
                )
            except (ValueError, TypeError, RecursionError):
                return None
            if not isinstance(document, dict) or not isinstance(document.get("mcpServers"), dict):
                return None
            servers = document["mcpServers"]
            if len(servers) > 128 or any(
                not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:/@-]{0,255}", name)
                or not isinstance(value, dict)
                for name, value in servers.items()
            ):
                return None
            return tuple(sorted(servers))

        request = ProcessRequest(
            argv=(
                str(executable),
                "--no-auto-update",
                "--no-remote-export",
                "--log-level",
                "none",
                "--no-color",
                "--no-bash-env",
                "mcp",
                "list",
                "--json",
            ),
            cwd=project_root,
            timeout_seconds=min(10.0, timeout_seconds),
            env=env,
        )
        try:
            observation = process.supervise_process(request, on_bytes=receive, limits=limits)
            if (
                observation.returncode != 0
                or observation.error
                or observation.stop_reason
                or not observation.cleanup_confirmed
                or observation.signals
            ):
                raise refuse(operational=True)
            if oversized:
                raise refuse()
            names = parse_names()
            if names is None:
                raise refuse()
            return names
        finally:
            stdout.clear()
