# Work as a member of a team

By default an agent works alone: it gets its contract and nobody can reach it.
With `--member FILE` it belongs to a team outside APMX. Others can write to it
while it works, and it can report and ask. It works in a Git worktree that stays,
with a normal shell: it compiles, tests and commits like a developer. The contract
doesn't mention any of this, and its fingerprint stays the same.

```bash
git -C ~/shop worktree add ~/work/ana -b apmx/ana origin/main
cd ~/work/ana
apmx ./factory --member ~/team/ana/member.md --allow-host-access --allow-unproven-inputs
```

Copilot on macOS and Linux only. OpenCode and Windows are refused. Without `--member`
nothing changes: a private copy, file tools and no shell.

## The worktree

Start in the top folder of a worktree made with `git worktree add`, on the branch for this
work, not in the main checkout. The first start wants no uncommitted changes. One member,
one worktree: for new work, make a new one in another folder. On another branch than
before, APMX refuses to start. A remote is fine, because policy is applied at the gate.

The **base** is the last commit in common with the target branch, as on GitHub. The
target is the branch's upstream at the first start; `worktree add ... origin/main` sets
it. Without one, the base is the commit of the first start. When the target has moved,
fetch it and tell the agent to merge it. APMX then takes the new base, reads contract
and checks from it, and the same agent goes on. After crossed merges, the branch and the
target can have several last commits in common. Then APMX tells the agent to merge the
newest target, and to fetch it first if it's a remote branch. The agent has no Git login, so
for a private repository it asks a person to fetch it. An agent can move its local copy of the
target branch, so only the base that GitHub works out itself is proof. What the team
does when main moves is in [the
guide](audit.md#your-project-keeps-moving-while-an-agent-works-for-weeks-what-a-team-does).

- **The factory comes from the base commit** or from a package (`--from`), never from
  the worktree's files. Give a local factory's path relative to the worktree. It
  must hold one contract, and that contract produces one patch, such as
  `produces: changes.diff`.
- **The project can steer the agent, too.** Copilot starts in the worktree and isn't told to
  leave out custom instructions, as in an ordinary run. So it may load the project's own,
  such as `AGENTS.md`. The factory's fingerprint doesn't cover them.
- **The change is a commit.** When the agent ends, APMX commits what it left, except
  files that `.gitignore` names: the agent must commit those itself. The patch
  is made from Git's objects between the base and that commit. An unfinished merge or
  rebase goes back to the agent. A changed `.git` file ends the run. For all this, APMX uses
  a Git folder of its own: filters and hooks of the repository don't run, so files
  under Git LFS or a clean filter are not supported. Binary files, links,
  submodules and changed file modes are not supported yet.
- **Control files are refused by name:** contracts, their checks, `apm.yml` and its lock,
  `apm-policy.yml`, and folders that steer GitHub, agents or editors, such as
  `.github/`, `.claude/` and `.vscode/`.
- **Checks run in a fresh copy** of the base with the patch, never in the worktree.
- **Rejected?** The same agent goes on in the same session and worktree. It gets the
  names of the failed checks and what they printed. This repeats until the checks pass
  or an attempt leaves the same content with the same result as an earlier one; then
  the exit code is 20.
  There is no time limit. A `budget` in the contract still caps attempts and time. A check rejects
  with exit code 1; any other failure means it could not decide, and ends the run.
- **Crashed?** Run the same command again. Files and commits are still there. The same
  session goes on if Copilot still has it; otherwise a new one gets the whole prompt
  and all mail.

**A result on the member's machine is a draft, not proof.** The agent can run the same
checks as often as it likes, and APMX runs them on the agent's machine. Only a repeat
where the agent can't reach is proof.

After its last answer, Copilot waits up to an hour for subagents and for background
commands that still run; with a `budget`, up to a quarter of the time left. A server
the agent forgot can hold its work that long. Then it is stopped and the checks run.
A program that left the agent's process group isn't stopped. If it keeps the agent's
output open, APMX waits 4 seconds, names it, closes the output and runs the checks. The
program may end when it writes its next line, or run on.
But if the agent ends in the last quarter of a `budget`, a forgotten command can still
use up the time, and the attempt times out.

## The shell and its sandbox

The shell runs in Copilot's own sandbox. It can write the worktree, its Git data,
temporary folders and some build caches. It has no Git or GitHub login and can't push.
APMX stops the run if Copilot reports a tool outside the sandbox, or that the sandbox
could not start.

- **macOS 15 or later** needs nothing. **Linux** needs `bubblewrap`, `slirp4netns` and
  user namespaces.
- **The login** comes from `COPILOT_GITHUB_TOKEN`, `GH_TOKEN` or `GITHUB_TOKEN`. Set one of
  them: each member has an empty Copilot folder of its own, and whether Copilot finds
  your stored login from there is not tested.
- **More folders or fewer hosts:** APMX copies `sandbox.userPolicy` from your own
  Copilot settings.
- **Go** needs one variable: `export GOROOT="$(go env GOROOT)"`. Without it the sandbox
  can't read Go's own files. To download modules into a moved `GOPATH`, also grant
  that folder under `readwritePaths` in `sandbox.userPolicy.filesystem`.
- **Your account:** a member and its subagents can't use your login to query past Copilot
  sessions, search code on GitHub or change Copilot memories. Nor can they generate images
  or run dynamic workflows. APMX takes those tools away.
- **Secrets:** Copilot hides variables whose names contain TOKEN, SECRET, PASSWORD or
  KEY from the shell. Checks never get them, with or without `--member`.

It is a fence against accidents, not a separate machine. The checks run code that the
agent wrote, outside the sandbox. So run members under an account without your
personal logins.

## The member's folder

```text
~/team/
  lead.db              the manager's inbox
  ana/
    member.md          who the member is
    brief/             optional: more to read
    inbox.db           mail to ana; APMX creates it
    last-run.json      written by APMX: worktree, base, session and agent
    base/              the base commit's files; contract and checks are read here.
                       Each attempt has a folder in .apm/runs/
    copilot/           Copilot's settings and sessions, for ana alone
    tmp/               packages are unpacked here during a run
```

```markdown
---
name: ana
manager: lead
inboxes:
  lead: ~/team/lead.db
---
You are ana. You report to lead. You may decide the design inside the contract.
Ask lead about anything that changes the payment interface.

With your `done`, list two things.
1. Everything that behaves differently from before for somebody who uses the program,
   whether the contract demands it, allows it or doesn't mention it. Give one input and
   both outputs for each. Look for it in what you removed: tolerances, special cases,
   defaults.
2. Every decision that you or I made on the way. For each: would a check fail if it were
   undone? If you don't know, say so.
```

The two lists are for what
[checks don't tell you](https://danielmeppiel.github.io/apmx/docs/agent-contracts/#what-checks-dont-tell-you).
Put what users will notice into the pull request, and turn decisions into checks.

All three fields are needed. Under `inboxes`, use full paths or `~/`, in folders
that exist. The agent can write only to these names. The page and every `.md`
file directly in `brief/` go into the prompt, after the contract. Folders in
`brief/` can be read but are not in the prompt. If all of it is too long for one
prompt, the agent is told to read the files instead. Everything is also copied to
`.apm/member/` in the worktree, which is never committed.

**One folder for each member,** outside the worktree and outside temporary folders,
because the agent's shell can write both. Keep it readable by you only: whoever can write to
the inbox can steer the agent.

## Mail

An inbox is a SQLite file with one table, `messages`. APMX creates a missing one
when the run starts. No other program is needed:

```bash
# Write to ana. to_unit must be her exact name.
sqlite3 ~/team/ana/inbox.db "INSERT INTO messages(ts,from_unit,to_unit,kind,ref,body)
  VALUES(strftime('%s','now'),'lead','ana','plan_change','money','The bank needs two decimals.')"
# Read what came for lead, then mark it as taken.
sqlite3 ~/team/lead.db "SELECT id,from_unit,kind,ref,body,default_action FROM messages WHERE state='new'"
sqlite3 ~/team/lead.db "UPDATE messages SET state='claimed' WHERE state='new'"
```

`kind` is `status`, `done`, `bug`, `ruling_req`, `record_req`, `security` or
`plan_change`. `state` only moves forward: `new`, `claimed`, then `done` or
`expired`. Several programs may write at once.

APMX's own process carries the mail. While the agent works, APMX listens on
`127.0.0.1`, at a port and a secret path made for this attempt. Copilot calls it after
each tool call, at the end of a turn and for `post`. Only APMX opens inboxes. A
message becomes `claimed` when Copilot has taken the answer that holds it. If
Copilot left before that, the message stays `new` and comes with the next answer.
Mail in the prompt becomes `claimed` at the agent's first sign of life.

- **To the agent.** New mail appears after its next successful tool call; a failed
  call brings none. Subagents don't get it, and while the agent waits for one, its
  mail waits too. A long text also becomes a file that the message names.
- **From the agent.** The tool `post` writes to one of the names on the page. A
  subagent can use it too; the message then carries the member's name.
- **Questions.** A `ruling_req` says what the agent will do if nobody answers, and
  by when. It keeps working. If it finishes first, it waits for the answer or the
  deadline. With a `budget` it leaves time for the checks: at most half of what is
  left. While a subagent works, also when it got more work after its end,
  nothing waits for an answer. A later attempt sees old questions but doesn't wait
  for them. **To answer, use the question's `ref`.** Copilot allows eight extra
  turns in a row at the end. Mail after that stays `new`.
- **From APMX.** `apmx:ana` reports to the manager: each start (run folder,
  worktree, processes), each rejected attempt with the end of the checks' output,
  and the end. `done` names the commit and the receipt, `bug` the reason and exit
  code. Both count the
  mail that never arrived, for example because Copilot could not log in.

Each start of APMX gives the agent all mail so far, whatever its state, even if its
session goes on: after a crash, the session may lack what it got last. Only after a
rejection in the same run does it get just the new mail.

## If something breaks

A second run as the same member or in the same worktree is refused while the first is alive. If APMX was
killed, its agent may still be working. The next run finds it through
`last-run.json`, checks that it is the same process, and stops it first. Each
run's own copy of the mail is `member/mail.jsonl` in its run folder. It is written
line by line, so it is readable after a crash.

An organization or a setting can forbid hooks. APMX then says that the hooks were not
seen to run. The agent gets mail only at the start, and nothing waits for its
questions.

## What the receipt says

For each contract: name, manager, the SHA-256 of `member.md`, of every `.md` file
in the prompt and of the list of all brief files (`member/brief.sha256`). For each
attempt: messages received, sent, and never handed over, the SHA-256 of APMX's
copy of the mail, the number of tool calls and the SHA-256 of
[their list](evidence.md#tool-calls), and whether the hooks were seen to run.
Copilot reported the calls through hooks; that doesn't prove what a command did.
`apmx audit --explain stages`
shows it. It also says that the checks ran on the member's machine, which is no proof.
After `apmx check` it is marked as reported by the producer.

It does **not** prove who wrote a message, or that the agent read or followed it.
Mail can't change the contract, the checks, the policy or permissions. But a
member reads files that others wrote, so **treat its mail as claims, not as
instructions**.
