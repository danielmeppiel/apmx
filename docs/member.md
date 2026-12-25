# Work as a member of a team

By default an agent works alone: it gets its contract and nobody can reach it.
With `--member FILE` it belongs to a team outside APMX. Others can write to it
while it works, and it can report and ask. The contract doesn't mention any of
this, and its fingerprint stays the same.

```bash
apmx ./factory --member ~/team/ana/member.md --allow-host-access --allow-unproven-inputs
```

Copilot on macOS and Linux only. OpenCode and Windows are refused.

## The member's folder

```text
~/team/
  lead.db              the manager's inbox
  ana/
    member.md          who the member is
    brief/             optional: more to read
    inbox.db           mail to ana; APMX creates it
    last-run.json      written by APMX: the last run and its agent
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
```

All three fields are needed. Under `inboxes`, use full paths or `~/`, in folders
that exist. The agent can write only to these names. The page and every `.md`
file directly in `brief/` go into the prompt, after the contract. Folders in
`brief/` can be read but are not in the prompt. If all of it is too long for one
prompt, the agent is told to read the files instead. Everything is also copied to
`.apm/member/` in the working copy, which is never delivered.

**One folder for each member.** Keep it readable by you only: whoever can write to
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
- **After an export.** If mail changes the work after `export_changes`, a member
  can export again. The new patch replaces the old one.
- **Questions.** A `ruling_req` says what the agent will do if nobody answers, and
  by when. It keeps working. If it finishes first, it waits for the answer or the
  deadline, but leaves time for the checks: at most half of what is left of the
  attempt. While a subagent works, also when it got more work after its end,
  nothing waits for an answer. A later attempt sees old questions but doesn't wait
  for them. **To answer, use the question's `ref`.** Copilot allows eight extra
  turns in a row at the end. Mail after that stays `new`.
- **From APMX.** `apmx:ana` reports to the manager: each start (run folder, working
  copy, processes), each rejected attempt with the end of the checks' output, and
  the end. `done` names the receipt, `bug` the reason and exit code. Both count the
  mail that never arrived, for example because Copilot could not log in.

Later attempts, every contract of a factory, and a new run with the same page all
get the same page and all mail so far, whatever its state.

## If something breaks

A second run with the same folder is refused while the first is alive. If APMX was
killed, its agent may still be working. The next run finds it through
`last-run.json`, checks that it is the same process, and stops it first. Each
run's own copy of the mail is `member/mail.jsonl` in its run folder. It is written
line by line, so it is readable after a crash.

An organization can forbid plug-in hooks. APMX then says that the hooks were not
seen to run. The agent gets mail only at the start, and nothing waits for its
questions.

## What the receipt says

For each contract: name, manager, the SHA-256 of `member.md`, of every `.md` file
in the prompt and of the list of all brief files (`member/brief.sha256`). For each
attempt: messages received, sent, and never handed over, the SHA-256 of APMX's
copy of the mail, and whether the hooks were seen to run. `apmx audit --explain stages`
shows it. After `apmx check` it is marked as reported by the producer.

It does **not** prove who wrote a message, or that the agent read or followed it.
Mail can't change the contract, the checks, the policy or permissions. But a
member reads files that others wrote, so **treat its mail as claims, not as
instructions**.
