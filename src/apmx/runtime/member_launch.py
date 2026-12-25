"""How Copilot starts for a member: a normal shell in Copilot's sandbox, and a folder of its own."""

import json
import math
import os
import re
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from ..contracts.models import BaselineSnapshot, ContractError, LeafPlan, ProcessRequest
from ..utils.subprocess_env import secret_names, without_git_settings
from .contract_prompt import contract_prompt
from .copilot_runtime import copilot_environment

if TYPE_CHECKING:
    from ..contracts.member import Seat

# How long Copilot stays after the main agent's last answer. It waits for subagents, but also for
# any background command the agent forgot, so this must have an end.
LINGER_SECONDS = 3600

# The first five belong to the person's account: past sessions, code on GitHub, memories.
# The work needs none of these; `task` covers subagents.
EXCLUDED_TOOLS = (
    "session_store_sql",
    "lexical_code_search",
    "semantic_code_search",
    "store_memory",
    "vote_memory",
    "image_generation",
    "run_dynamic_workflow",
    "dynamic_workflows_manage",
)


def _own_policy(env: Mapping[str, str]) -> dict:
    """The user's own sandbox rules: more folders for a build, or fewer hosts."""
    path = Path(env.get("COPILOT_HOME") or Path.home() / ".copilot") / "settings.json"
    if not path.exists():
        return {}
    try:
        text = re.sub(r"(?m)^\s*//.*$", "", path.read_text("utf-8"))
        policy = json.loads(text).get("sandbox", {}).get("userPolicy", {})
        if not isinstance(policy, dict) or not isinstance(policy.get("filesystem", {}), dict):
            raise TypeError("userPolicy is no object")
        return policy
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        raise ContractError(
            f"The sandbox rules in {path} can't be read: {exc}", code="member_refused"
        ) from exc


def _keep_only(place: Path, *names: str) -> None:
    """Empty a folder but for this one path in it, made of real folders and files.

    On Linux the agent's shell can write Copilot's folder. What it left could bring hooks, agents,
    plug-ins or tool servers. A link is removed and never followed.
    """
    with os.scandir(place) as found:
        entries = list(found)
    for entry in entries:
        folder = entry.is_dir(follow_symlinks=False)
        real = folder or not names and entry.is_file(follow_symlinks=False)
        if real and (not names or entry.name == names[0]):
            if folder:
                _keep_only(Path(entry.path), *names[1:])
        elif folder:
            shutil.rmtree(entry.path)
        else:
            os.unlink(entry.path)


def prepare_home(seat: "Seat", snapshot: BaselineSnapshot) -> Path:
    """Write Copilot's settings afresh and remove whatever else could change how it works."""
    from ..contracts.member import LAST_RUN, save

    folder = seat.member.folder
    home = folder / "copilot"
    home.mkdir(mode=0o700, exist_ok=True)
    _keep_only(home, "session-state", seat.session)
    shutil.rmtree(home / "session-state" / seat.session / "extensions", ignore_errors=True)
    for entry in snapshot.files:
        if entry.relative_path.startswith(".agents/skills/"):
            target = home / entry.relative_path.removeprefix(".agents/")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(snapshot.root / entry.relative_path, target)
    settings, servers = home / "settings.json", home / "mcp-config.json"
    save(servers, {"mcpServers": seat.servers})
    own = ("member.md", "brief", "inbox.db", LAST_RUN, "base", "tmp")
    kept = [*(folder / name for name in own), *map(Path, seat.page.inboxes.values())]
    denied = [settings, servers, *(path.resolve() for path in kept if path.exists())]
    policy = _own_policy(seat.member.environment)
    files = policy.get("filesystem", {})
    # Copilot replaces variables in these paths.
    paths = [*files.get("deniedPaths", []), *(str(path).replace("$", "$$") for path in denied)]
    sandbox = {
        "enabled": True,
        "allowBypass": False,
        "auth": {"git": False, "gh": False},
        "userPolicy": {**policy, "filesystem": {**files, "deniedPaths": paths}},
    }
    save(settings, {"sandbox": sandbox, "hooks": seat.hooks})
    return home


def launch(
    plan: LeafPlan, snapshot: BaselineSnapshot, seat: "Seat", *, timeout_seconds: float
) -> ProcessRequest:
    home = prepare_home(seat, snapshot)
    logs = seat.run / "copilot-logs"
    logs.mkdir()
    env = copilot_environment(without_git_settings(seat.member.environment))
    env.update(seat.member.work.author)
    env["COPILOT_HOME"] = str(home)
    env["COPILOT_HOOK_ALLOW_LOCALHOST"] = "1"
    env["COPILOT_DISABLE_RESUME_AUTO_CD"] = "1"
    linger = math.ceil(min(timeout_seconds / 4, LINGER_SECONDS))  # a budget is for the checks, too
    env["COPILOT_TASK_WAIT_TIMEOUT_SECONDS"] = str(linger)
    # A proxy can't reach this machine's own address.
    upper, lower = env.get("NO_PROXY"), env.get("no_proxy")
    for name, given in (("NO_PROXY", upper or lower), ("no_proxy", lower or upper)):
        if given != "*":
            env[name] = f"{given},127.0.0.1" if given else "127.0.0.1"
    secrets = secret_names(env)
    argv = [
        str(plan.executable),
        "-p",
        seat.prompt(contract_prompt(plan, snapshot, member=True)),
        "--sandbox",
        "--session-id",
        seat.session,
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
        "--log-dir",
        str(logs),
        "--allow-all-tools",
        "--allow-all-urls",
        "--disable-builtin-mcps",
        f"--excluded-tools={','.join(EXCLUDED_TOOLS)}",
        *([f"--secret-env-vars={','.join(secrets)}"] if secrets else []),
        *(("--model", plan.model) if plan.model is not None else ()),
    ]
    return ProcessRequest(
        argv=tuple(argv),
        cwd=snapshot.producer,
        timeout_seconds=timeout_seconds,
        env=env,
        log_directory=logs,
        control_observations={
            "sandbox": "Copilot's own, required; a fence, not a separate machine"
        },
    )
