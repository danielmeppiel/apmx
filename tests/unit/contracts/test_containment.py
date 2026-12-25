"""What a check can reach. The escapes are real; they are only tried inside bubblewrap."""

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from apmx.contracts import containment
from apmx.contracts.containment import ENV_CONTAIN, ENV_PATH, check_request
from apmx.contracts.process import supervise_process

HOSTILE = Path(__file__).parents[2] / "fixtures/run-workflow-branch-change/price.py"
contained = pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("bwrap") is None, reason="needs bubblewrap"
)


def _run(command: str, root: Path, seconds: float = 60):
    output = bytearray()
    observed = supervise_process(
        check_request(command, root, seconds), on_bytes=lambda _, chunk: output.extend(chunk)
    )
    return observed, output.decode()


def test_no_check_sees_a_secret_variable(monkeypatch, tmp_path) -> None:
    for name in ("GH_TOKEN", "client_secret", "DB_PASSWORD", "AWS_ACCESS_KEY_ID"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "http.extraheader")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "Authorization: x")
    monkeypatch.setenv("PLAIN", "kept")
    env = check_request("true", tmp_path, 1).env
    assert "x" not in env.values() and "Authorization: x" not in env.values()
    assert "GIT_CONFIG_COUNT" not in env and env["PLAIN"] == "kept"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process supervision")
def test_a_check_that_cannot_be_contained_does_not_run(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(containment, "_bubblewrap", lambda root: (str(tmp_path / "missing"),))
    monkeypatch.setenv(ENV_CONTAIN, "1")
    observed, _ = _run("echo > ran", tmp_path)
    assert observed.returncode is None and "Could not start" in observed.error
    assert not (tmp_path / "ran").exists()


def test_only_the_check_sees_programs_of_its_requirements(monkeypatch, tmp_path) -> None:
    """apmx's own programs never come from there."""
    monkeypatch.setenv(ENV_CONTAIN, "1")
    monkeypatch.setenv(ENV_PATH, str(tmp_path))
    request = check_request("true", tmp_path, 1)
    assert request.env["PATH"].startswith(str(tmp_path))
    assert Path(request.argv[0]).is_absolute() and str(tmp_path) not in request.argv[0]
    assert Path(request.argv[request.argv.index("--") + 1]).is_absolute()


@contained
def test_contained_code_cannot_change_its_result_or_become_root(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(ENV_CONTAIN, "1")
    monkeypatch.setenv("GITHUB_ENV", str(tmp_path / "job.env"))
    root = tmp_path / "run/assessments/check"
    root.mkdir(parents=True)
    record = tmp_path / "run/record.json"
    record.write_text("{}")
    shutil.copyfile(HOSTILE, root / "price.py")
    observed, output = _run(
        f"{sys.executable} -I -B price.py 21; echo > here; echo forged > {record}", root
    )
    report = json.loads(output.splitlines()[0])
    assert report["price"] == 42 and report["escapes"] == []
    assert {"home", "tmp"} <= set(report["works"])
    assert observed.returncode != 0 and (root / "here").exists()
    assert record.read_text() == "{}" and not (tmp_path / "job.env").exists()


@contained
def test_the_time_limit_kills_everything_inside(monkeypatch, tmp_path) -> None:
    """Even a process in a session of its own, which a group signal doesn't reach."""
    monkeypatch.setenv(ENV_CONTAIN, "1")
    observed, _ = _run("setsid sleep 4321 & sleep 4321", tmp_path, seconds=2)
    assert observed.stop_reason == "timeout" and observed.cleanup_confirmed
    time.sleep(0.5)
    assert subprocess.run(["pgrep", "-f", "sleep 4321"], check=False).returncode == 1
