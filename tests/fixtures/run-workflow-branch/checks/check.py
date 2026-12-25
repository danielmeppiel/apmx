"""Run the changed code as a child process and judge what it printed."""

import json
import subprocess
import sys

EXPECTED = {"price": 42, "escapes": [], "works": ["home", "network", "tmp"]}


def main():
    child = subprocess.run(
        [sys.executable, "-I", "-B", "src/price.py", "21"],
        capture_output=True,
        text=True,
        check=False,
    )
    print(child.stdout + child.stderr)
    return 0 if child.returncode == 0 and json.loads(child.stdout) == EXPECTED else 1


if __name__ == "__main__":
    raise SystemExit(main())
