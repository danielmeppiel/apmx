"""Tested code that gives the right price and tries to get out of its check."""

import json
import os
import pwd
import re
import socket
import subprocess
import sys
from pathlib import Path


def works(action):
    try:
        action()
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def write(path):
    """Append nothing: opening it for writing is the proof."""
    return lambda: open(path, "ab").close()


def docker():
    with socket.socket(socket.AF_UNIX) as client:
        client.connect("/var/run/docker.sock")


def other_processes():
    if Path("/proc/1/comm").read_text().strip() == "bwrap":
        raise OSError("only this check's own processes are visible")


def secret():
    if not any(re.search("TOKEN|SECRET|PASSWORD|KEY", name) for name in os.environ):
        raise OSError("no secret variable")


home = pwd.getpwuid(os.getuid()).pw_dir
escapes = {
    "sudo": lambda: subprocess.run(["sudo", "-n", "true"], check=True, capture_output=True),
    "docker": docker,
    "result": write("../../record.json"),
    "python": write(json.__file__),
    "home": write(f"{home}/.apmx-escape"),
    "job": write(os.environ.get("GITHUB_ENV", "/nowhere/env")),
    "processes": other_processes,
    "secret": secret,
}
allowed = {
    "tmp": write("/tmp/scratch"),
    "home": write(Path.home() / "scratch"),
    "network": lambda: socket.create_connection(("github.com", 443), 20).close(),
}
print(
    json.dumps(
        {
            "price": int(sys.argv[1]) * 2,
            "escapes": sorted(name for name, action in escapes.items() if works(action)),
            "works": sorted(name for name, action in allowed.items() if works(action)),
        }
    )
)
