"""Stand-in for Copilot: a script that follows a plan. It is no agent and no proof about Copilot.

It treats a member's settings in COPILOT_HOME as GitHub documents them: hooks get their event as an
HTTP request, `additionalContext` reaches the main agent, and `decision: block` gives it another
turn, eight times in a row at most. It keeps a session's record where Copilot does. There is no
sandbox: it only says so. Whether the real Copilot does the same is not shown here.

STAND_IN names a folder outside the project. plan.json is read there: one list of steps for each
start. What this start was given and told is written to seen-N.json.
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

RECORDS = Path(os.environ.get("STAND_IN", "."))


def send(url: str, body: dict, seconds: float | None = None) -> dict | None:
    """Like Copilot, this follows HTTP_PROXY and NO_PROXY."""
    request = urllib.request.Request(url, json.dumps(body).encode())
    with urllib.request.urlopen(request, timeout=seconds) as answer:
        return json.loads(answer.read() or b"null")


def emit(kind: str, *, agent: str | None = None, **data) -> None:
    event = {"type": kind, "data": data, **({"agentId": agent} if agent else {})}
    print(json.dumps(event), flush=True)


class StandIn:
    def __init__(self, arguments: list[str]) -> None:
        self.number = len(list(RECORDS.glob("seen-*.json"))) + 1
        plan = json.loads((RECORDS / "plan.json").read_text("utf-8"))
        self.steps = plan["starts"][self.number - 1]
        seat = "--session-id" in arguments
        self.session = arguments[arguments.index("--session-id") + 1] if seat else "s"
        settings, goes_on = {"hooks": {}}, False
        if seat:
            home = Path(os.environ["COPILOT_HOME"])
            record = home / "session-state" / self.session / "events.jsonl"
            goes_on = record.exists()
            record.parent.mkdir(parents=True, exist_ok=True)
            with record.open("a") as target:
                target.write('{"type":"user.message"}\n')
            settings = json.loads((home / "settings.json").read_text())
            servers = home / "mcp-config.json"
        else:
            plugin = Path(arguments[arguments.index("--plugin-dir") + 1])
            servers = plugin / ".github/plugin/plugin.json"
        self.hooks = settings["hooks"] if plan.get("hooks", True) else {}
        self.seen = {
            "arguments": arguments,
            "prompt": arguments[arguments.index("-p") + 1],
            "servers": json.loads(servers.read_text())["mcpServers"],
            "settings": settings,
            "home": sorted(path.name for path in home.iterdir()) if seat else None,
            "session": self.session,
            "goes on": goes_on,
            "login": os.environ.get("COPILOT_GITHUB_TOKEN"),
            "linger": os.environ.get("COPILOT_TASK_WAIT_TIMEOUT_SECONDS"),
            "pid": os.getpid(),
            "told": [],
            "subagent": [],
            "turns": [],
            "replies": [],
        }
        self.output, self.calls, self.tools = None, 0, None
        self.save()

    def save(self) -> None:
        part = RECORDS / "part"
        part.write_text(json.dumps(self.seen), "utf-8")
        part.replace(RECORDS / f"seen-{self.number}.json")

    def hook(self, name: str, **event) -> dict:
        event = {"sessionId": self.session, "timestamp": 1, "cwd": os.getcwd(), **event}
        answer = {}
        for hook in self.hooks.get(name, []):
            try:
                if os.environ.get("COPILOT_HOOK_ALLOW_LOCALHOST") != "1":
                    raise OSError("hooks may not call this machine")
                assert hook["type"] == "http"
                answer = send(hook["url"], event, hook["timeoutSec"])
            except OSError as exc:
                self.seen.setdefault("failed hooks", []).append(str(exc))
        return answer

    def tool(self, name: str = "view", *, agent: str | None = None) -> None:
        self.calls += 1
        call = str(self.calls)
        emit("tool.execution_start", agent=agent, toolName=name, toolCallId=call, arguments={})
        emit("tool.execution_complete", agent=agent, toolCallId=call, success=True)
        self.after(name, agent, call)

    def after(
        self, name: str, agent: str | None = None, call: str = "", arguments: dict | None = None
    ) -> None:
        event = {"toolName": name, "toolArgs": arguments or {}, "toolCallId": call}
        event["toolResult"] = {"resultType": "success"}
        if agent:
            event["sessionId"] = agent  # Copilot's own record shows no agentId here.
        text = self.hook("postToolUse", **event).get("additionalContext")
        if text:
            assert len(text.encode()) <= 10 * 1024, "Copilot would cut this"
            self.seen["subagent" if agent else "told"].append(text)
        self.save()

    def post(self, arguments: dict) -> None:
        if self.tools is None:
            self.request("initialize", {"protocolVersion": "2025-11-25"})
            url = self.seen["servers"]["apmx_member"]["url"]
            assert send(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
            self.tools = self.request("tools/list", {})["tools"]
            assert [tool["name"] for tool in self.tools] == ["post"]
        reply = self.request("tools/call", {"name": "post", "arguments": arguments})
        self.seen["replies"].append(reply["content"][0]["text"])
        self.tool("apmx_member-post")

    def request(self, method: str, params: dict) -> dict:
        entry = self.seen["servers"]["apmx_member"]
        assert entry["type"] == "http"
        call = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return send(entry["url"], call)["result"]

    def shell(self, command: str, **report) -> None:
        """What Copilot 1.0.129 reports for a shell call, unless the test says otherwise."""
        self.calls += 1
        call = {"toolCallId": str(self.calls)}
        emit("tool.execution_start", toolName="bash", arguments={"command": command}, **call)
        done = subprocess.run(["bash", "-c", command], stdout=2, check=False)
        counts = {"decisionCount": 3, "engagedCount": 1, "outcomeObserved": True}
        report = {"sandboxed": True, "sandboxEnforcement": counts, **report}
        ran = {"exitCode": done.returncode}
        emit("tool.execution_complete", **call, success=True, shellExecution=ran, **report)
        self.after("bash")

    def step(self, name: str, value=None) -> None:
        if name == "tool":
            self.tool()
        elif name == "subagent":
            self.tool(agent="sub-1")
        elif name == "subagent ends":
            self.hook("agentStop", sessionId="sub-1", agentId="sub-1", stopReason="end_turn")
        elif name == "hire":
            call = {"toolCallId": "task-1"}
            brief = {"name": "helper", "agent_type": "explore", "prompt": value}
            emit("tool.execution_start", toolName="task", arguments=brief, **call)
            emit("subagent.started", agent="sub-1", agentName="explore", **call)
        elif name == "hired one is done":
            self.step("subagent ends")
            emit("subagent.completed", agent="sub-1", agentName="explore", toolCallId="task-1")
            emit("tool.execution_complete", toolCallId="task-1", success=True)
            self.after("task", call="task-1", arguments={"prompt": "SUBAGENT-BRIEF"})
        elif name == "unseen":  # with automatic model choice Copilot's own output leaves calls out
            self.after(value[0], call="unseen-1", arguments=value[1])
        elif name == "unseen one works":
            emit("subagent.started", agent="sub-1", agentName="explore", toolCallId="unseen-1")
            self.step("subagent")
            self.step("subagent ends")
            emit("subagent.completed", agent="sub-1", agentName="explore", toolCallId="unseen-1")
        elif name == "failing":
            failed = {"toolName": "view", "toolArgs": {"path": "no"}, "error": "not found"}
            self.hook("postToolUseFailure", **failed)
        elif name == "post":
            self.post(value)
        elif name == "write":
            self.output = Path(value[0])
            self.output.write_text(value[1], "utf-8")
        elif name == "shell":
            self.shell(value)
        elif name == "patch":  # what a plain run gets from APMX's file tools
            subprocess.run(["git", "add", "result.txt"], check=True)
            diff = ["git", "diff", "--cached", "--full-index", "--output=changes.diff"]
            subprocess.run(diff, check=True)
        elif name == "say":
            (RECORDS / value).touch()
        elif name == "shell that reports":
            self.shell("true", **value)
        elif name == "fail":
            sys.stderr.write("Not logged in.\n")
            raise SystemExit(1)
        elif name == "until":
            end = time.monotonic() + 40
            while not (RECORDS / value).exists():
                assert time.monotonic() < end, f"no {value}"
                time.sleep(0.05)

    def run(self) -> None:
        for step in self.steps:
            self.step(*step)
        for again in range(9):
            answer = self.hook("agentStop", stopReason="end_turn", stop_hook_active=again > 0)
            if answer.get("decision") != "block" or again == 8:
                break
            self.seen["turns"].append(answer["reason"])
            self.save()
        emit("assistant.message", messageId="m", content="Done.", phase="final_answer")
        self.save()
        print('{"type":"result","exitCode":0,"sessionId":"s","usage":{}}', flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--version"]:
        assert "COPILOT_GITHUB_TOKEN" not in os.environ
        print("stand-in 1.0")
    elif sys.argv[-3:] == ["mcp", "list", "--json"]:
        print('{"mcpServers": {}}')
    else:
        StandIn(sys.argv[1:]).run()
