"""Stand-in for Copilot: a script that follows a plan. It is no agent and no proof about Copilot.

It treats APMX's private plug-in as GitHub documents it: hooks from `hooks.json` get their event
as an HTTP request, `additionalContext` reaches the main agent, and `decision: block` gives it
another turn, eight times in a row at most. Whether the real Copilot does the same is not shown
here.

STAND_IN names a folder outside the project. plan.json is read there: one list of steps for each
start. What this start was given and told is written to seen-N.json.
"""

import json
import os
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
        self.plugin = Path(arguments[arguments.index("--plugin-dir") + 1])
        hooks = self.plugin / "hooks.json"
        use = plan.get("hooks", True) and hooks.exists()
        self.hooks = json.loads(hooks.read_text())["hooks"] if use else {}
        self.seen = {
            "arguments": arguments,
            "prompt": arguments[arguments.index("-p") + 1],
            "servers": json.loads((self.plugin / ".github/plugin/plugin.json").read_text())[
                "mcpServers"
            ],
            "hooks": hooks.exists(),
            "pid": os.getpid(),
            "only our plug-in": os.environ.get("COPILOT_PLUGIN_DIR_ONLY"),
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
        self.after(name, agent)

    def after(self, name: str, agent: str | None = None) -> None:
        event = {"toolName": name, "toolArgs": {}, "toolResult": {"resultType": "success"}}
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
            self.after("task")
        elif name == "post":
            self.post(value)
        elif name == "write":
            self.output = Path(value[0])
            self.output.write_text(value[1], "utf-8")
        elif name == "say":
            (RECORDS / value).touch()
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
        print("stand-in 1.0")
    elif sys.argv[-3:] == ["mcp", "list", "--json"]:
        print('{"mcpServers": {}}')
    else:
        StandIn(sys.argv[1:]).run()
