"""What a check can reach: no secret by name and, in run.yml's check job, only its own folder.

A check runs code an agent wrote, as the user apmx runs as. On GitHub's Linux
machines that user has sudo without a password and Docker's socket, so tested
code could rewrite its own result. With ``APMX_CONTAIN_CHECKS`` set, bubblewrap
runs each check with everything read-only except its folder and an empty /tmp
and HOME, its own processes only, no /run and no way to gain privileges. The
network stays. A check that can't be contained doesn't run, so it can't pass.
"""

import os
import re
from pathlib import Path

from .check_command import check_argv
from .models import ProcessRequest

ENV_CONTAIN = "APMX_CONTAIN_CHECKS"
ENV_PATH = "APMX_CHECKS_PATH"
# Git's settings by variable go together: without their KEY names Git refuses to
# start, and their values can hold a login.
_SECRET = re.compile(
    r"TOKEN|SECRET|PASSWORD|KEY|^GIT_CONFIG_(COUNT|VALUE|PARAMETERS)", re.IGNORECASE
)


def _bubblewrap(root: Path) -> tuple[str, ...]:
    names = os.path.realpath("/etc/resolv.conf")  # systemd keeps it under /run
    return (
        *("/usr/bin/bwrap", "--unshare-pid", "--die-with-parent"),
        *("--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"),
        *("--tmpfs", "/run", "--ro-bind-try", names, names),
        *("--tmpfs", "/tmp", "--dir", "/tmp/home", "--setenv", "HOME", "/tmp/home"),
        *("--bind", str(root), str(root), "--chdir", str(root), "--"),
    )


def contained(argv: tuple[str, ...], root: Path) -> tuple[tuple[str, ...], dict[str, str]]:
    """The command and environment to run ``argv`` in ``root`` with, on every platform."""
    env = {name: value for name, value in os.environ.items() if not _SECRET.search(name)}
    if env.pop(ENV_CONTAIN, None):
        argv = (*_bubblewrap(root), *argv)
        # The runner image points these at the real HOME, which is read-only here.
        env = {name: value for name, value in env.items() if not name.startswith("XDG_")}
    return argv, env


def check_request(command: str, root: Path, timeout_seconds: float) -> ProcessRequest:
    """The process of one check in ``root``. Only checks see run.yml's virtualenv for them."""
    argv, env = contained(check_argv(command), root)
    if first := env.pop(ENV_PATH, None):
        env["PATH"] = os.pathsep.join((first, env.get("PATH", os.defpath)))
    return ProcessRequest(argv, root, timeout_seconds, env)
