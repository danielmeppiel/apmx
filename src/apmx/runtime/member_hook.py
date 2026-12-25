"""What Copilot starts for a member: APMX's hook after a tool call and at the end, and `post`.

Runs for every tool call of the agent and its subagents, so it looks at two files first and
loads the rest of the program only when there is something to do.
"""

import json
import os
import sys


def look(inbox: str) -> list:
    """Time and size of the inbox. Any write by any program changes one of them."""
    found = []
    for name in (inbox, f"{inbox}-wal"):
        try:
            info = os.stat(name)
            found.append([info.st_mtime_ns, info.st_size])
        except FileNotFoundError:
            found.append(None)
    return found


def _nothing_new(config: dict) -> bool:
    try:
        with open(os.path.join(config["state"], "looked"), encoding="ascii") as source:
            before = json.load(source)
    except (FileNotFoundError, ValueError):
        return False
    unshown = os.listdir(os.path.join(config["state"], "unshown"))
    return not unshown and before == look(config["inbox"])


def main(arguments: list[str]) -> int:
    mode, path = arguments
    with open(path, encoding="utf-8") as source:
        config = json.load(source)
    if mode != "serve":
        raw = sys.stdin.buffer.read()
        if mode == "tool":
            seen = os.path.join(config["state"], "ran-tool")
            if not os.path.exists(seen):
                open(seen, "wb").close()
            if _nothing_new(config):
                return 0
        event = json.loads(raw)
        if event.get("sessionId") != config["session"] or event.get("agentId"):
            return 0  # a subagent: mail is for the main agent only
        config["again"] = event.get("stop_hook_active") is True
    from apmx.runtime.member_agent import run

    return run(mode, config)


if __name__ == "__main__":
    # Copilot starts this file by its path, with an interpreter that ignores PYTHONPATH.
    root = os.path.abspath(__file__)
    for _ in range(3):
        root = os.path.dirname(root)
    sys.path.append(root)
    raise SystemExit(main(sys.argv[1:]))
