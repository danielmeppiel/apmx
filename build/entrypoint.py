"""The frozen distribution has one independent console entrypoint."""

import sys

if __name__ == "__main__":
    if sys.argv[1:2] == ["--member-hook"]:
        # Copilot starts this for every tool call of a member: load nothing else first.
        from apmx.runtime.member_hook import main as hook

        raise SystemExit(hook(sys.argv[2:]))
    from apmx.cli import main

    main()
