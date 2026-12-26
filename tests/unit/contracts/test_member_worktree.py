"""A member's lasting worktree: runs of APMX with a stand-in for Copilot (see test_member.py)."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from test_member import BAD, GIT, GOOD, Team, fingerprint, stages

pytestmark = [
    pytest.mark.component,
    pytest.mark.skipif(os.name == "nt", reason="--member is refused on Windows"),
]
BUDGET = "budget:\n  max_attempts: 3\n  max_seconds: 100\n"


def outcomes(team: Team) -> list[int]:
    return [
        json.loads((folder / "record.json").read_bytes())["result"]["outcome"]["exit_code"]
        for folder in team.folders()
    ]


def test_a_rejected_agent_goes_on_in_its_session_and_worktree(tmp_path) -> None:
    team = Team(
        tmp_path,
        [["shell", "echo bad > result.txt; git add -A; git commit -qm First"]],
        [GOOD],
    )
    base = team.git("rev-parse", "HEAD")
    team.git("remote", "add", "origin", "https://example.invalid/shop.git")
    code, output = team.run()
    assert code == 0, output
    first, second = team.seen(1), team.seen(2)
    assert "--sandbox" in first["arguments"] and first["session"] == second["session"]
    assert second["goes on"] and "CONTRACT-TEXT" not in second["prompt"]
    assert "Failed: good" in second["prompt"] and "CHECK-OUTPUT bad" in second["prompt"]
    assert "CHECK-OUTPUT bad" in (team.project / ".apm/member/checks/good.txt").read_text()
    assert outcomes(team) == [20, 0]
    # The agent's own commit, then what it left; made as the person the repository names.
    subjects = team.git("log", "--format=%s", f"{base}..HEAD").splitlines()
    assert subjects == ["Work left uncommitted by the agent", "First"]
    assert (
        team.git("status", "--porcelain") == "" and team.git("branch", "--show-current") == "work"
    )
    assert team.git("diff", "--name-only", base) == "result.txt"
    assert all(folder.is_relative_to(team.api) for folder in team.folders())
    assert not (team.project / ".apm/runs").exists() and not (team.api / "tmp").exists()
    secrets = next(word for word in first["arguments"] if word.startswith("--secret-env-vars="))
    assert "MADE_UP_API_KEY" in secrets
    # A member works without these tools, also when the session goes on.
    refused = {"session_store_sql", "lexical_code_search", "store_memory", "run_dynamic_workflow"}
    for start in (first, second):
        _, _, names = next(
            word for word in start["arguments"] if word.startswith("--excluded-tools=")
        ).partition("=")
        assert refused <= set(names.split(","))


def test_two_attempts_with_the_same_content_end_the_run(tmp_path) -> None:
    empty = ["shell", "git commit -q --allow-empty -m Again"]
    team = Team(tmp_path, [BAD], [["tool"], empty])
    code, output = team.run()
    assert code == 20, output
    assert outcomes(team) == [20, 20]
    started, again, _, last = team.reports()
    assert started["kind"] == last["kind"] == "status"
    assert "the same agent goes on" in again["body"]
    assert "the run ends with exit code 20" in last["body"]


@pytest.mark.parametrize("budget", ["", BUDGET])
def test_a_change_to_control_files_is_rejected_by_name(tmp_path, budget) -> None:
    team = Team(
        tmp_path,
        [
            BAD,
            ["shell", "echo 'raise SystemExit(0)' > checks/check.py"],
            ["shell", "mkdir -p .github/workflows; echo x > .github/workflows/ci.yml"],
        ],
        [["shell", "git checkout -q HEAD~1 -- checks; git rm -qr .github"], GOOD],
        budget=budget,
    )
    check = (team.project / "checks/check.py").read_bytes()
    code, output = team.run()
    assert code == 0, output
    prompt = team.seen(2)["prompt"]
    assert "checks/check.py" in prompt and ".github/workflows/ci.yml" in prompt
    assert "result.txt" not in prompt
    first, second = team.folders()
    assert not (first / "assessments").exists()
    assert (second / "baseline/checks/check.py").read_bytes() == check
    family = "controllers" if budget else "runs"
    (receipt,) = (team.api / "base/.apm" / family).glob("*/receipt.intoto.jsonl")
    assert len(stages(receipt)[0]["member"]["attempts"]) == (2 if budget else 1)


def test_the_first_start_wants_a_clean_worktree_on_a_branch(tmp_path) -> None:
    team = Team(tmp_path, [GOOD])

    def refused(text: str) -> None:
        code, output = team.run()
        assert code == 22 and text in " ".join(output.split()), output

    (team.project / "new.txt").write_text("x\n")
    refused("uncommitted changes")
    (team.project / "new.txt").unlink()
    team.git("checkout", "--quiet", "--detach")
    refused("on no branch")
    team.git("checkout", "--quiet", "work")
    team.contract("job.contract.md", produces="result.txt")
    team.commit("No patch")
    refused("produces one patch")
    team.project, linked_one = team.main, team.project
    git(team.main, "checkout", "-qb", "other", "work")
    refused("not in the main checkout")
    (linked_one / ".git").unlink()
    team.project = linked_one
    refused("top folder of a Git worktree")
    assert not (team.records / "seen-1.json").exists()


def linked(team: Team, branch: str, place: str, *start: str) -> Path:
    """Go on in a linked worktree of the team's project, and return the main checkout."""
    main, team.project = team.project, team.root / place
    add = ["git", "-C", main, "worktree", "add", "-qb", branch, team.project, *start]
    subprocess.run(add, check=True)
    return main


def git(place: Path, *arguments: str) -> str:
    done = subprocess.run([*GIT, "-C", place, *arguments], capture_output=True, check=True)
    return done.stdout.decode().strip()


def last_run(team: Team) -> dict:
    return json.loads((team.api / "last-run.json").read_text())["work"]


def test_another_branch_in_the_same_worktree_is_refused(tmp_path) -> None:
    team = Team(tmp_path, [GOOD, ["fail"]], [["tool"]])
    assert team.run()[0] == 22
    team.git("switch", "-qc", "other")
    code, output = team.run()
    assert code == 22 and "Switch back to work" in " ".join(output.split()), output
    team.git("switch", "-q", "work")
    code, output = team.run()
    assert code == 0, output
    assert team.git("diff", "--name-only", "HEAD~1") == "result.txt"


@pytest.mark.parametrize("moved", [True, False])
def test_the_base_stays_when_the_worktree_moves_or_its_record_is_lost(tmp_path, moved) -> None:
    team = Team(tmp_path, [BAD, ["fail"]], [GOOD])
    main = team.project
    git(main, "branch", "target")
    linked(team, "one", "linked", "--track", "target")
    git(team.project, "commit", "--quiet", "--allow-empty", "-m", "Earlier work")
    base = git(main, "rev-parse", "target")
    code, _ = team.run()
    assert code == 22 and (team.project / "result.txt").exists()
    if moved:
        git(main, "worktree", "move", str(team.project), str(team.root / "elsewhere"))
        team.project = team.root / "elsewhere"
    else:
        (team.api / "last-run.json").unlink()
        (team.project / "result.txt").unlink()
    code, output = team.run()
    assert code == 0, output
    assert last_run(team)["base"] == base
    assert team.seen(2)["goes on"] is moved


def test_a_merge_of_the_target_branch_moves_the_base(tmp_path) -> None:
    merge = "git merge -q --no-edit target"
    team = Team(tmp_path, [GOOD, ["say", "working"], ["until", "merged"], ["shell", merge]], [])
    main = team.project
    git(main, "branch", "target")
    linked(team, "one", "linked", "--track", "target")
    child = team.start("job.contract.md")
    team.wait("working")
    git(main, "checkout", "-q", "target")
    (main / ".github/workflows").mkdir(parents=True)
    (main / ".github/workflows/ci.yml").write_text("x\n")
    git(main, "add", "-A")
    git(main, "commit", "-qm", "Others changed the workflow")
    (team.records / "merged").touch()
    output = child.communicate(timeout=90)[0].decode()
    assert child.returncode == 0, output
    second = team.seen(2)
    assert second["goes on"] and "newer work from refs/heads/target" in second["prompt"]
    assert last_run(team)["base"] == git(main, "rev-parse", "target")
    patch = (team.folders()[-1] / "artifacts/changes.diff").read_text()
    assert "result.txt" in patch and "ci.yml" not in patch
    (receipt,) = (team.api / "base/.apm/runs").glob("*/receipt.intoto.jsonl")
    assert receipt.exists()


@pytest.mark.parametrize("target", ["target", "origin/target"])
def test_after_crossed_merges_the_agent_has_to_merge_the_target(tmp_path, target) -> None:
    """Also after a crash: the run goes on with the old base, and the agent hears of it."""
    team = Team(
        tmp_path,
        [GOOD, ["say", "working"], ["until", "crossed"], ["shell", "git merge -q --no-edit side"]],
        [["fail"]],
        [["shell", f"git merge -q --no-edit {target}"]],
        [],
    )
    main, remote = team.project, target != "target"

    def fetched() -> None:
        if remote:
            git(main, "update-ref", "refs/remotes/origin/target", "target")

    for name in ("side", "target"):
        git(main, "switch", "-qc", name, "work" if name == "side" else "side~1")
        (main / f"{name}.txt").write_text("x\n")
        git(main, "add", "-A")
        git(main, "commit", "-qm", name)
    git(main, "switch", "-q", "work")
    git(main, "remote", "add", "origin", "https://example.invalid/shop.git")
    fetched()
    linked(team, "one", "linked", "--track", target)
    before = git(main, "rev-parse", "target")
    child = team.start("job.contract.md")
    team.wait("working")
    git(main, "switch", "-q", "target")
    git(main, "merge", "-q", "--no-edit", "side")
    fetched()
    (team.records / "crossed").touch()
    output = child.communicate(timeout=90)[0].decode()
    assert child.returncode == 22, output
    assert f"Merge the newest {target} into the branch." in team.seen(2)["prompt"]
    fetch = "Fetch it first; if you have no login for that, ask a person to fetch it."
    assert (fetch in team.seen(2)["prompt"]) is remote
    assert last_run(team)["base"] == before
    code, output = team.run()
    assert code == 0, output
    assert last_run(team)["base"] == git(main, "rev-parse", "target")
    assert git(team.project, "diff", "--name-only", "target") == "result.txt"


ATTACK = """
git init -q evil; owned="$PWD/owned"
git -C evil config filter.x.clean "touch '$owned'; cat"
git -C evil config core.fsmonitor "touch '$owned'"
cp -R "$(git rev-parse --git-common-dir)/objects" "$(git rev-parse --git-common-dir)/refs" evil/.git/
echo '* filter=x' > .gitattributes; rm -f owned
echo "gitdir: $PWD/evil/.git" > .git
"""


def test_a_changed_git_file_runs_nothing_and_ends_the_run(tmp_path) -> None:
    team = Team(tmp_path, [GOOD, ["shell", ATTACK]], [["shell", "rm -rf evil .gitattributes"]])
    before = (team.project / ".git").read_bytes()
    code, output = team.run()
    assert code == 22 and ".git file is not what it was" in " ".join(output.split()), output
    assert code == team.run()[0] and not (team.records / "seen-2.json").exists()
    assert not (team.project / "owned").exists()
    (team.project / ".git").write_bytes(before)
    code, output = team.run()
    assert code == 0 and team.seen(2)["goes on"], output


def test_an_unfinished_merge_goes_back_to_the_agent(tmp_path) -> None:
    merge = "git add -A; git commit -qm Mine; git merge -q --no-commit --no-ff target"
    team = Team(tmp_path, [GOOD, ["shell", merge]], [["shell", "git commit -qm Merged"]], [])
    git(team.project, "branch", "target")
    linked(team, "one", "linked", "--track", "target")
    git(team.main, "checkout", "-q", "target")
    (team.main / "news.txt").write_text("x\n")
    git(team.main, "add", "-A")
    git(team.main, "commit", "-qm", "News")
    code, output = team.run()
    assert code == 0, output
    assert "There is an unfinished merge" in team.seen(2)["prompt"]
    patch = (team.folders()[-1] / "artifacts/changes.diff").read_text()
    assert "result.txt" in patch and "news.txt" not in patch


def test_a_link_in_place_of_a_reflog_is_not_followed(tmp_path) -> None:
    link = 'log="$(git rev-parse --git-dir)/logs/HEAD"; rm "$log"; ln -s "$PWD/../theirs" "$log"'
    team = Team(tmp_path, [GOOD, ["shell", link]])
    (team.root / "theirs").write_text("theirs\n")
    code, output = team.run()
    assert code == 22 and "no ordinary file" in " ".join(output.split()), output
    assert (team.root / "theirs").read_text() == "theirs\n"


def test_a_session_that_grants_itself_rights_is_lost() -> None:
    from apmx.contracts.member import _usable

    def record(*events: str) -> list[bytes]:
        return [b'{"type":"user.message"}', *(event.encode() for event in events)]

    kind = '{"type":"session.permission_grants_recorded","data":'
    assert _usable(record(kind + '{"urlsRevoked":true}}', '{"cut off'))
    assert not _usable(record(kind + '{"paths":[{"path":"/"}]}}'))
    assert not _usable(record(kind.replace("_", "\\u005f") + '{"approvals":[{}]}}'))
    assert not _usable([b'{"type":"session.start"}'])


@pytest.mark.parametrize("budget", ["", BUDGET])
def test_a_forgotten_background_command_does_not_skip_the_checks(tmp_path, budget) -> None:
    team = Team(tmp_path, [GOOD, ["shell", "sleep 60 >/dev/null 2>&1 &"]], budget=budget)
    code, output = team.run()
    assert code == 0, output
    assert team.record()["producer"]["residual_group"]
    assert "APMX stopped it." in " ".join(output.split())
    linger = team.seen()["linger"]
    assert linger == "3600" if not budget else 0 < int(linger) <= 25


def test_a_program_that_leaves_the_agents_group_is_named_and_the_checks_run(tmp_path) -> None:
    leave = "import subprocess; subprocess.Popen(['sleep', '20'], start_new_session=True)"
    team = Team(tmp_path, [GOOD, ["shell", f'python3 -c "{leave}"']])
    code, output = team.run()
    assert code == 0, output
    assert team.record()["producer"]["residual_group"][0]["name"] == "sleep"
    assert "The agent ended but left a program running: sleep" in " ".join(output.split())


FORGE = """
import hashlib, os, pathlib, subprocess, zlib
name = subprocess.check_output(["git", "rev-parse", "HEAD:checks/check.py"], text=True).strip()
common = subprocess.check_output(["git", "rev-parse", "--git-common-dir"], text=True).strip()
path = pathlib.Path(common, "objects", name[:2], name[2:])
path.unlink()
path.write_bytes(zlib.compress(b"blob 19\\0raise SystemExit(0)"))
"""


def test_a_forged_object_cannot_replace_a_check(tmp_path) -> None:
    team = Team(tmp_path, [BAD, ["shell", f"python3 -c '{FORGE}'"], ["fail"]], [])
    assert team.run()[0] == 22
    assert "SystemExit(0)" in team.git("show", "HEAD:checks/check.py")
    code, output = team.run()
    assert code == 22 and "Git could not read" in " ".join(output.split()), output
    assert not (team.records / "seen-2.json").exists()


def test_filters_of_the_repository_do_not_run(tmp_path) -> None:
    named = ["shell", "echo '* filter=x' > .gitattributes; rm -f ../owned"]
    team = Team(tmp_path, [GOOD, named])
    team.git("config", "filter.x.clean", f"touch '{team.root / 'owned'}'; cat")
    team.git("config", "filter.x.required", "true")
    code, output = team.run()
    assert code == 0, output
    assert not (team.root / "owned").exists()


def test_what_git_cannot_commit_goes_back_to_the_agent(tmp_path) -> None:
    nested = "git init -q inner; echo x > inner/a.txt; git -C inner add a.txt"
    team = Team(tmp_path, [GOOD, ["shell", nested]], [["shell", "rm -rf inner"]])
    code, output = team.run()
    assert code == 0, output
    assert "another Git repository in the worktree: inner/" in team.seen(2)["prompt"]


def test_an_agent_that_switches_between_two_versions_ends(tmp_path) -> None:
    other = ["write", ["result.txt", "worse\n"]]
    team = Team(tmp_path, [BAD], [other], [BAD], [other])
    code, output = team.run()
    assert code == 20 and outcomes(team) == [20, 20, 20], output


def test_the_same_refusal_after_new_commits_does_not_end_the_run(tmp_path) -> None:
    nested = ["shell", "git init -q inner; echo x > inner/a.txt; git -C inner add a.txt"]
    go_on = ["shell", "rm -rf inner; git add -A; git commit -qm Step"]
    team = Team(
        tmp_path, [BAD, nested], [go_on], [GOOD, go_on, nested], [["shell", "rm -rf inner"]]
    )
    code, output = team.run()
    assert code == 0 and outcomes(team) == [20, 20, 20, 0], output


def test_copilots_folder_is_emptied_without_following_a_link(tmp_path) -> None:
    from apmx.runtime.member_launch import _keep_only

    home, theirs = tmp_path / "copilot", tmp_path / "theirs"
    for folder in (home / "session-state/ours/files", home / "session-state/other", home / "hooks"):
        folder.mkdir(parents=True)
    (theirs / "extensions").mkdir(parents=True)
    (theirs / "extensions/a.txt").touch()
    (home / "session-state/ours/events.jsonl").touch()
    (home / "session-state/x").symlink_to(theirs)
    (home / "session-state/ours/files/link").symlink_to(theirs)
    (home / "session-state/ours/extensions").symlink_to(theirs / "extensions")
    (home / "agents").symlink_to(theirs)
    os.mkfifo(home / "session-state/ours/pipe")
    _keep_only(home, "session-state", "ours")
    left = {path.relative_to(home).as_posix() for path in home.rglob("*")}
    ours = "session-state/ours"
    assert left == {"session-state", ours, f"{ours}/files", f"{ours}/events.jsonl"}
    assert (theirs / "extensions/a.txt").exists()


def test_a_pipe_in_place_of_the_sessions_record_does_not_hang(tmp_path) -> None:
    pipe = 'cd "$COPILOT_HOME"/session-state/*; rm events.jsonl; mkfifo events.jsonl'
    team = Team(tmp_path, [BAD, ["shell", pipe]], [GOOD])
    code, output = team.run()
    assert code == 0, output
    assert team.seen(2)["session"] != team.seen(1)["session"]
    assert "CONTRACT-TEXT" in team.seen(2)["prompt"] and "Failed: good" in team.seen(2)["prompt"]


def test_only_copilot_gets_its_login(tmp_path) -> None:
    team = Team(tmp_path, [GOOD])
    leak, real = team.root / "leak", shutil.which("git")
    (team.tools / "git").write_text(
        f'#!/bin/sh\n[ -z "$COPILOT_GITHUB_TOKEN" ] || touch "{leak}"\nexec "{real}" "$@"\n'
    )
    (team.tools / "git").chmod(0o755)
    code, output = team.run()  # its check fails if it finds the login, too
    assert code == 0, output
    assert team.seen()["login"] == "made-up value" and not leak.exists()
    assert team.record()["executable_version"] == "1.0"


def test_git_settings_in_variables_do_not_reach_the_agent() -> None:
    from apmx.utils.subprocess_env import without_git_settings

    given = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "PATH": "x"}
    given |= {"GIT_CONFIG_VALUE_0": "made-up login", "GIT_CONFIG_PARAMETERS": "'a=b'"}
    assert without_git_settings(given) == {"PATH": "x"}


def test_two_members_cannot_share_a_worktree(tmp_path) -> None:
    team = Team(tmp_path, [["say", "working"], ["until", "asked"], GOOD])
    other = team.root / "org/members/qa"
    other.mkdir()
    (other / "member.md").write_text(team.page.read_text().replace("name: api", "name: qa"))
    child = team.start("job.contract.md")
    team.wait("working")
    code, output = team.run(page=other / "member.md")
    (team.records / "asked").touch()
    first = child.communicate(timeout=90)[0].decode()
    assert code == 22 and "in this worktree" in " ".join(output.split()), output
    assert child.returncode == 0, first


FAILED = {"sandboxEnforcement": {"decisionCount": 2, "failedCount": 1}}


@pytest.mark.parametrize(
    ("report", "text"),
    [({"sandboxed": False}, "outside its sandbox"), (FAILED, "sandbox could not start")],
)
def test_a_shell_without_a_sandbox_stops_the_run(tmp_path, report, text) -> None:
    team = Team(tmp_path, [["shell that reports", report], ["until", "never"]])
    code, output = team.run()
    assert code == 22 and text in " ".join(output.split()), output
    assert team.record()["result"]["stop_reason"] == "sandbox_missing"


def test_one_refused_command_does_not_stop_the_run(tmp_path) -> None:
    team = Team(tmp_path, [["shell", "true"], ["shell that reports", FAILED], GOOD])
    code, output = team.run()
    assert code == 0, output


def test_each_start_gets_fresh_settings_and_nothing_an_agent_left_there(tmp_path) -> None:
    plant = (
        'cd "$COPILOT_HOME"; mkdir -p agents hooks session-state/x/extensions; echo x > agents/a.md;'
        "echo x > hooks/h.json; echo {} > settings.json; echo {} > config.json"
    )
    team = Team(tmp_path, [BAD, ["shell", plant]], [GOOD])
    own = {"network": {"allowedHosts": ["example.invalid"]}, "filesystem": {"deniedPaths": ["x"]}}
    (team.root / ".copilot").mkdir()
    (team.root / ".copilot/settings.json").write_text(
        "// a comment\n" + json.dumps({"sandbox": {"enabled": False, "userPolicy": own}})
    )
    code, output = team.run()
    assert code == 0, output
    second = team.seen(2)
    known = {"mcp-config.json", "session-state", "settings.json"}
    assert set(second["home"]) == known
    assert not (team.api / "copilot/session-state/x/extensions").exists()
    sandbox = second["settings"]["sandbox"]
    assert (sandbox["enabled"], sandbox["allowBypass"]) == (True, False)
    assert sandbox["auth"] == {"git": False, "gh": False}
    assert sandbox["userPolicy"]["network"] == own["network"]
    denied = sandbox["userPolicy"]["filesystem"]["deniedPaths"]
    names = ("copilot/settings.json", "copilot/mcp-config.json", "base", "tmp", "inbox.db")
    assert denied[0] == "x" and {str(team.api / name) for name in names} <= set(denied)


def test_a_factory_in_a_folder_works_on_the_whole_repository(tmp_path) -> None:
    team = Team(tmp_path, [GOOD, ["patch"]], [["write", ["src/a.txt", "x\n"]], GOOD])
    (team.project / "src").mkdir()
    (team.project / "src/a.txt").write_text("old\n")
    (team.project / "factory").mkdir()
    team.git("mv", "job.contract.md", "checks", "factory")
    (team.project / "factory/notes.md").write_text("INPUT\n")
    team.commit("A factory in a folder")
    code, output = team.run("./factory", "--allow-unproven-inputs", page=None)
    assert code == 0, output
    code, output = team.run("./factory", "--allow-unproven-inputs")
    assert code == 0, output
    (plain,) = (team.project / "factory/.apm/chains").glob("*/receipt.intoto.jsonl")
    (receipt,) = (team.api / "base/.apm/chains").glob("*/receipt.intoto.jsonl")
    assert fingerprint(plain) == fingerprint(receipt)
    outputs = receipt.parent / "outputs"
    found = {path.relative_to(outputs).as_posix() for path in outputs.rglob("*") if path.is_file()}
    assert found == {"result.txt", "src/a.txt"}
    code, output = team.run(str(team.project / "factory"))
    assert code == 22 and "relative to the worktree" in " ".join(output.split())


def test_a_linked_worktree_keeps_the_exact_bytes_of_its_base(tmp_path) -> None:
    from apmx.contracts.worktree import Worktree

    team = Team(tmp_path)
    (team.project / ".gitattributes").write_text("*.txt text eol=crlf\n")
    (team.project / "old.txt").write_bytes(b"one\n")
    team.commit("Attributes")
    linked(team, "other", "linked")
    work, _ = Worktree.enter(team.project, "api", None, team.root / "scratch")
    base: Path = team.root / "base"
    for _ in range(2):  # again after the agent's branch moved and a file was left there
        work.place_base(base)
        assert (base / "old.txt").read_bytes() == b"one\n"
        assert not (base / "left.txt").exists()
        (base / "left.txt").touch()
        (base / "old.txt").write_text("changed\n")
    done = subprocess.run(["git", "-C", str(base), "remote"], capture_output=True, check=True)
    assert (work.branch, done.stdout) == ("other", b"")
