"""Draft creation, exact-asset download, and explicit verified publication.

Only workflow jobs explicitly holding contents:write may create/publish. Failed
verification leaves a draft for inspection; this helper never deletes or reuses
an existing release. SHA-256 checks are integrity checks, not publisher signing.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

from scripts.release import (
    TARGETS,
    VERSION,
    archive_name,
    digest,
    extract_archive,
    make_manifest,
    output_values,
    verify_archive,
)

REPOSITORY = "danielmeppiel/apmx"
PUBLIC_WORKFLOW = ".github/workflows/native-notice-release.yml"
VERIFICATION_ARTIFACT = "verified-native-draft"
VERIFICATION_FILE = "verified-draft.json"
VERIFICATION_SCHEMA = "apmx-verified-native-draft/1"
# Release jobs sparse-check out scripts/ only; tests bind this to src/apmx/apm-backend.json.
APM_BACKEND_VERSION = "0.33.0"


def gh_json(*args: str):
    return json.loads(subprocess.check_output(["gh", *args], text=True, encoding="utf-8"))


def check_repository(repository: str, *, public_release: bool = False) -> None:
    if repository != REPOSITORY:
        raise ValueError("Release promotion is restricted to the standalone repository")
    metadata = gh_json("api", f"repos/{repository}")
    if public_release:
        if (
            metadata.get("private") is not False
            or metadata.get("full_name") != REPOSITORY
            or metadata.get("fork") is not False
            or metadata.get("default_branch") != "main"
        ):
            raise ValueError("Explicit public promotion requires the standalone non-fork main repository")
    elif metadata["private"] is not True:
        raise ValueError("Refusing to publish outside a private repository")


def check_candidate(repository: str, version: str, commit: str) -> None:
    if not re.fullmatch(VERSION, version) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Invalid candidate version or commit")
    reference = gh_json("api", f"repos/{repository}/git/ref/tags/v{version}")["object"]
    for _ in range(4):
        if reference["type"] == "commit":
            if reference["sha"] != commit:
                raise ValueError("Release tag moved away from the verified candidate")
            return
        if reference["type"] != "tag":
            break
        reference = gh_json("api", f"repos/{repository}/git/tags/{reference['sha']}")["object"]
    raise ValueError("Tag does not resolve to the candidate commit")


def expected_names(version: str) -> set[str]:
    names = {archive_name(version, target) for target in TARGETS}
    return names | {name + ".sha256" for name in names} | {"release-manifest.json"}


def asset_fingerprint(assets: list[dict]) -> str:
    identities = [
        {key: asset.get(key) for key in ("id", "name", "size", "updated_at", "digest")}
        for asset in assets
    ]
    serialized = json.dumps(sorted(identities, key=lambda row: row["name"]), sort_keys=True).encode()
    return hashlib.sha256(serialized).hexdigest()


def inspect_draft(
    repository: str, release_id: int, version: str, commit: str, expected_assets: str | None = None,
    *, public_release: bool = False,
) -> tuple[dict, list[dict]]:
    release = gh_json("api", f"repos/{repository}/releases/{release_id}")
    assets = gh_json("api", f"repos/{repository}/releases/{release_id}/assets?per_page=100")
    if (
        release["draft"] is not True
        or release["tag_name"] != f"v{version}"
        or release["target_commitish"] != commit
        or release["id"] != release_id
    ):
        raise ValueError("Release is not the expected private draft candidate")
    if public_release and release.get("prerelease") is not True:
        raise ValueError("Public experimental candidate must remain a prerelease")
    if len(assets) != 11 or {asset["name"] for asset in assets} != expected_names(version):
        raise ValueError("Draft assets differ from the exact five-platform candidate set")
    if any(asset["state"] != "uploaded" or asset["size"] <= 0 for asset in assets):
        raise ValueError("Draft asset upload is incomplete")
    if expected_assets and asset_fingerprint(assets) != expected_assets:
        raise ValueError("Draft assets were replaced or changed after candidate creation")
    return release, assets


NOTES_0_9_0 = """\
## Changes in v0.9.0: Agents on your team, branches checked by GitHub

**0.8.0 and earlier have security gaps. Everyone should update.** The section *Security* \
below says what they are and what to do.

An agent can now work as a member of your team: in a Git worktree that stays, with a \
sandboxed shell, and you can write to it while it works. GitHub can check a branch that \
already holds the work and sign the result, without running an agent. An organization's \
policy now always applies.

### What you can do now

**Let an agent work in your team (`--member`).** It compiles, tests and commits in its own \
worktree. Your mail reaches it while it works, and it can report and ask. The contract \
doesn't change. Copilot on macOS and Linux.

```sh
git -C ~/shop worktree add ~/work/ana -b apmx/ana origin/main
cd ~/work/ana
apmx ./factory --member ~/team/ana/member.md --allow-host-access --allow-unproven-inputs
```

```markdown
---
name: ana
manager: lead
inboxes:
  lead: ~/team/lead.db
---
You are ana. You report to lead. Ask lead about anything that changes the payment interface.
```

A result on the member's machine is a draft. For proof, push the branch and let GitHub check \
it. See [Work as a member of a team]({docs}/member.md).

**Let GitHub check a branch.** Start this workflow from the branch the work goes to. It \
repeats the factory's checks on the branch's commits and signs. The gate then accepts the \
branch's own pull request.

```yaml
on:
  workflow_dispatch:
    inputs:
      branch: { type: string, required: true }
jobs:
  factory:
    uses: danielmeppiel/apmx/.github/workflows/run.yml@v0.9.0
    with:
      factory: path/to/factory
      branch: ${{ inputs.branch }}
    permissions: { contents: read, id-token: write, attestations: write }
```

See [Check a branch]({docs}/audit.md#check-a-branch).

Copilot agents can also use subagents and search files, with no setting. For a member, APMX \
records every tool call that Copilot's hooks report.

### What breaks, and what to change

| What changed | What to do |
| --- | --- |
| `run.yml` has no `apmx-version`, `apmx-ref` and `harness`. It runs apmx from its own commit, and \
always Copilot, whose CLI now has a fixed version, 1.0.129. | Remove these inputs. Run OpenCode on your \
own machine. Newer models may need a newer `run.yml`. |
| The policy pins the commit of `run.yml`. | Set `workflow_sha` to `git rev-parse v0.9.0^{commit}`. |
| The gate accepts a signature only if the signing workflow was called from the pull \
request's base branch. | Start the workflow from that branch. For a signer in another \
repository, add `ref: refs/heads/main` to its entry in `apm-policy.yml`. |
| apmx 0.8.0 can't read a policy with `ref`. | Change the policy and the gate's `setup` \
action to 0.9.0 in one pull request. With a policy for a whole organization, update the \
gates first. In between, the gate refuses deliveries. |
| GitHub blocks `pull_request_target` in public repositories since 2 December 2026, so a gate \
on that event never starts. | See *The gate in a public repository* below. |
| A gate on `pull_request_target` needs the event type `edited` and only the default branch. | \
`types: [opened, synchronize, reopened, edited]` and `branches: [main]` |
| A change to contracts, checks, `apm-policy.yml`, `apm.yml`, `.github/`, or folders of agent \
tools and editors gets no signature. | A person changes them in a separate pull request. |
| A pull request that leaves out a delivered change, or has an unchecked file mode, fails. | \
Deliver all of it, or run the factory again. |
| In `run.yml`, a check has no `sudo`, no Docker and an empty `HOME`. | Set the variable that \
tells your build tool where its set-up is. A check that needs Docker can't run there. |
| No check sees variables with `TOKEN`, `SECRET`, `PASSWORD` or `KEY` in their name. | Write \
checks that need no login. |
| With `request`, the receipt must record the text. | List `request-file` in the contract's `needs`. |
| Your Copilot plug-ins are off during a run. | Import skills through the contract. Tool servers and hooks from plug-ins aren't available. |
| An organization's policy always applies. A repository's `apm-policy.yml` and `--policy` can only \
make it stricter, also without `extends: org`. | Loosen rules in the \
organization's policy. If it lists `signers`, each repository's list must share one with it. |
| A policy that can't be read stops the audit; only 'not found' counts as none. | \
If your policy is private, give each gate a token that can read it, and [let a public one point to \
it]({docs}/audit.md#when-the-organizations-policy-cant-be-seen). |

### The gate in a public repository

While the gate can't start, any other job of the same name satisfies the \
required check, even one that the pull request brings. So act at once. Private and internal \
repositories aren't affected.

- **An organization with GitHub Enterprise Cloud:** an owner requires the gate workflow by a \
ruleset. [Steps]({docs}/audit.md#a-required-workflow-for-an-organization). We have only read about \
this way, not tried it.
- **Everyone else:** a repository administrator allows the event for this one file with an Actions \
policy. [Steps]({docs}/audit.md#your-own-gate-file-allowed-by-an-actions-policy). This is tested.

**A gate file of your own doesn't hold against someone who can push a branch, including an agent.** \
It guards against mistakes and forks. [The guide]({docs}/audit.md#a-pr-cannot-rewrite-its-own-gate) \
says what would hold.

### Security: 0.8.0 and earlier are affected

You are affected if you use `run.yml` or accept pull requests with `apmx audit`. Both exist \
since 0.6.0. The third point concerns organizations with a policy of their own.

1. **The gate didn't check which branch called the signing workflow.** Whoever could push a \
branch in the repository that holds the attestations could get other files accepted. An \
approved fingerprint (definition digest) and a pinned workflow commit didn't prevent it.
2. **`run.yml` and the release workflows used a version of `actions/download-artifact` with a \
known path traversal** ([GHSA-6jrj-vc65-c983](https://github.com/advisories/GHSA-6jrj-vc65-c983)). \
A prepared artifact could write files outside its folder.
3. **A repository's own policy file replaced the organization's unless \
it said `extends: org`.** Whoever could change that file on the base branch could so leave out the \
organization's rules. With `extends: org`, `enforcement: off` could switch off its factory rules.

An ordinary run could also get changes to control files signed, such as checks or workflows.

What to do:

- Update `run.yml` and the gate to 0.9.0, and remove `apmx-version`, `apmx-ref` and `harness`.
- Add `ref` for signers in other repositories.
- If your organization has a policy, look for repositories with an `apm-policy.yml` that doesn't \
extend it. Deliveries there were judged without the organization's rules.
- Protect the branch that may call the signing workflow. Whoever can push to it can still \
have anything signed.
- Treat every branch that untrusted people or agents could push as the risk. If there were \
any while you used 0.8.0 or earlier, look at the deliveries merged since then. The Identity row \
of `apmx audit` links the run that signed, and the run names its branch.
- If your own workflows use `actions/download-artifact` v4, update it too, for example to v8.0.1.

We know of no misuse, but we haven't searched for it, so this is no proof.

### What is proven, and what isn't

Real runs on GitHub. GitHub deletes their logs after some months.

| Shown | Run |
| --- | --- |
| **The whole way, with a coordinator that is itself an agent:** one member with one helper moved \
a small billing program to whole pence. A rule changed by mail while it worked. 8 of 8 checks \
passed at the first attempt, GitHub repeated them and signed 35 files. A copy with one changed \
line was refused. A later look still found a change for one kind of invoice that no check had tried \
and nobody had listed: [what checks don't tell you](https://danielmeppiel.github.io/apmx/docs/agent-contracts/#what-checks-dont-tell-you) | [checked and signed](https://github.com/danielmeppiel/contoso-payments/actions/runs/51817881658), \
[accepted](https://github.com/danielmeppiel/contoso-payments/pull/17), \
[refused](https://github.com/danielmeppiel/contoso-payments/pull/18). No person approved the checks; \
an agent did. Nothing was rejected in that run, so it doesn't show how a rejection is handled. \
Signing and gate ran an earlier commit of 0.9.0. The agents worked on a Mac; their logs aren't public |
| The gate in a public repository, with the Actions policy: a signed delivery is accepted. An \
ordinary change is refused, also one with its own `audit` job that always passes, and the same from \
a branch named like a commit | [accepted](https://github.com/danielmeppiel/contoso-payments/actions/runs/51818736522), \
[ordinary](https://github.com/danielmeppiel/contoso-payments/actions/runs/51818727407), \
[own job](https://github.com/danielmeppiel/contoso-payments/actions/runs/51818714046), \
[branch name](https://github.com/danielmeppiel/contoso-payments/actions/runs/51818801000). They show \
GitHub's trigger and merge rule; the gate itself was 0.8.0 |
| A branch is checked, signed and accepted. With a file left out it is refused. Eight ways out \
of a check work without containment, none with it. The signing job refuses a list with other bytes, a file less or a file more | \
[self-test](https://github.com/danielmeppiel/apmx/actions/runs/51817890263), without an agent |
| Called from the base branch: accepted. From another branch: refused | \
[accepted](https://github.com/danielmeppiel/contoso-payments/actions/runs/51789616017), \
[refused](https://github.com/danielmeppiel/contoso-payments/actions/runs/51789620277) |
| A member builds, tests and commits, goes on after a rejection and after `kill -9`, and can't \
change APMX's files or find a planted secret from its shell | Copilot 1.0.129 on Linux: \
[work and crash](https://github.com/danielmeppiel/contoso-payments/actions/runs/51797822322), \
[files and fence](https://github.com/danielmeppiel/contoso-payments/actions/runs/51798522620); \
at an earlier commit on [macOS 15](https://github.com/danielmeppiel/contoso-payments/actions/runs/51792890137) |
| Mail reaches a working member, and a question waits for its answer | \
[Linux](https://github.com/danielmeppiel/contoso-payments/actions/runs/51781065724); at an earlier \
commit on [macOS 15](https://github.com/danielmeppiel/contoso-payments/actions/runs/51779729798) |
| A subagent's brief, model and end match Copilot's own log. A subagent can't do what the main \
agent may not | [Linux](https://github.com/danielmeppiel/contoso-payments/actions/runs/51772061170): \
28 checks passed. The run is red because the model didn't try 3 others |
| APMX records the tool calls that Copilot's live output leaves out: 66 instead of 32 | \
[Linux](https://github.com/danielmeppiel/contoso-payments/actions/runs/51794719514) |
| A member and its helper have none of the tools that reach your account, by their own lists | \
[Linux and macOS](https://github.com/danielmeppiel/contoso-payments/actions/runs/51812887592), the \
jobs `member` |
| APM's organization rules fail a receipt, also with a lenient file in the repository | \
[Linux](https://github.com/danielmeppiel/apmx/actions/runs/51821581651), with a pull request event \
made by hand |

**Not possible yet:** members on Windows, several contracts for one member, and binary files, \
links, submodules or changed file modes in a member's or a branch's change.

GitHub signs at most 1,024 changed files; larger changes come in the next version. Until then the \
signing job fails for them and the gate refuses. Split the change.

**Not proven:**

- A member with Copilot's stored login. The runs used a token variable.
- Large repositories. APMX takes at most 10,000 files and 128 MiB, and we haven't tried it near that.
- `run.yml` called by a release tag in this form, and its agent's job with a real model in this version.
- An organization's policy with a `factories` section, a private one with its public pointer, and pull \
requests from forks.
- A gate that a ruleset requires, and one that signs its result.
- The stop after a late source edit (`export_stale`), with the real Copilot.
- Checks with build tools that keep their set-up in `HOME`.

See the [v0.9.0 changelog]({repository}/blob/v0.9.0/CHANGELOG.md).

""".replace("{docs}", f"https://github.com/{REPOSITORY}/blob/v0.9.0/docs").replace(
    "{repository}", f"https://github.com/{REPOSITORY}"
)


NOTES_0_9_1 = """\
## Changes in v0.9.1: Good work keeps its receipt

In 0.9.0, a run could pass every check and still end without a receipt (exit 23), or the gate \
could refuse its signed work. Four causes are fixed. **Update the gate first, then `run.yml`:** \
the gate of 0.9.0 refuses some of the new receipts. No factory's fingerprint changes.

| You were hit if | What happened |
| --- | --- |
| a check's command names `checks/acceptance.py`, `checks/documentation.py`, \
`checks/documented_checkout.py`, `checks/documents.py` or `checks/regression.py` | no receipt |
| a check's command has a lone apostrophe, for example in the comment `# don't stop` | no receipt |
| your factory or project uses two packages from the same repository at the same commit, for \
example skills in the factory's own repository | no receipt, also in `run.yml` |
| a contract imports a skill whose folder has another name, a package with several skills, or a \
package by its path | the audit and the gate refuse the work: `reinstalled skill ... does not \
match` |

**The note for 0.9.0 listed these as known faults and told you to rename files or folders, or to \
change commands. None of that is needed any more.** If you did it, leave it: changing it back \
changes the factory's fingerprint.

Work of the last kind that `run.yml` of 0.9.0 has signed isn't lost. The new gate accepts it.

### Get a lost receipt back

You don't have to run the agent or the checks again. This is only for runs of 0.9.0 that ended \
with exit 23 for one of the first three reasons, and only while the run's folder is there. Run it \
in the project. You need Git and [uv](https://docs.astral.sh/uv/getting-started/installation/):

```sh
# Only needed if the factory or the project uses APM packages: takes APM from the installed apmx 0.9.0.
export APMX_APM_BACKEND="$(dirname "$(realpath "$(command -v apmx)")")/libexec/apm/apm"
RECORD="$(realpath .apm/runs/RUN/record.json)"
git clone --branch v0.9.1 https://github.com/danielmeppiel/apmx ../apmx-0.9.1 &&
cd ../apmx-0.9.1 &&
uv run --frozen --python 3.12 python -c 'import sys; from pathlib import Path; from apmx.contracts.evidence import export_package; record = Path(sys.argv[1]); print(export_package(record, record.parent))' "$RECORD"
```

`RUN` is the folder in the run's `Outputs` line. If that line names `.apm/chains/...`, take the \
`record.json` there. For a single contract with a `budget`, take the one in \
`.apm/controllers/...`.

- **The receipt is unsigned,** like every local one. After a run in `run.yml` the folder is gone, \
so start that run again.
- It covers the files kept from the run, not the project's files as they are now. It names 0.9.1 \
as the builder's version, although 0.9.0 did the run.
- If a check's report was cut off, the receipt makes no claims about single tests.
- [Tried on Linux]({repository}/actions/runs/52001265561) for all three reasons, with a stand-in \
for the agent and a commit from before this release. The command with the tag `v0.9.1` hasn't been \
tried yet. macOS and Windows haven't been tried.

### Also new

- **See a factory's fingerprint before its first run.** `apmx FACTORY --plan` ends with it. So a \
person can read a factory, approve it and only then run it. If the number isn't fixed yet, for \
example because a package is named by a tag, the preview says why. [How to approve a \
factory]({site}/docs/manage-policy/#approve-a-factory-before-its-first-run).
- **No receipt if the factory changed while it ran.** If the fingerprint of the finished work \
isn't the one from the start of the run, the run ends with exit 23 and `fingerprint_changed`. \
Start it again.
- **The audit warns when evidence is missing.** If files in `evidence/` are gone, `apmx audit` \
names the first ones. Before, the row stayed green. The verdict and the exit code stay the same, \
but the SARIF output has a new warning. Missing files of rejected attempts count too, and the \
signing step refuses such a receipt. So always copy the whole run folder.
- **A member is told when it must merge first.** After crossed merges, a member's branch and its \
target can have several last commits in common. 0.9.0 could then make a wrong patch on the \
member's machine. Now APMX tells the agent to merge the newest target branch.
- **The guide says more about checks:** what a crashing check does, that an agent can read them, \
and how to keep the work from changing them, for example with pytest. [Read \
it]({site}/docs/agent-contracts/).

### What to do

Coming from 0.8.0 or earlier? Those versions have security gaps. Follow the steps in the [note for \
0.9.0]({repository}/releases/tag/v0.9.0), but with this version's number, commit and digest.

From 0.9.0, in this order. If all of it is in one repository, one pull request is enough.

1. **Gate workflow:** `danielmeppiel/apmx/.github/actions/setup@v0.9.1`. If you set `version` and \
`sha256`, change both. The digest for each machine is in its `.sha256` file below.
2. **`apm-policy.yml`, under `signers`:** add an entry with this version's commit as \
`workflow_sha`: `{commit}`. If `workflow` ends in `@refs/tags/v0.9.0`, write `v0.9.1` in the new \
entry. Keep the old entry while pull requests signed by 0.9.0 are open. If your organization's \
policy lists signers, its owner makes the same change there.
3. **Factory workflow:** call `danielmeppiel/apmx/.github/workflows/run.yml@v0.9.1`. If it is in \
another repository, change it only after steps 1 and 2 are merged.

The gate refuses these pull requests, as it refuses every change made by a person. So an \
administrator reads and merges them.

**`factories.allow` stays as it is.** We ran the same factories with the published 0.9.0 and with \
this version, and [the numbers were equal]({repository}/actions/runs/51991503998): a package, a \
package in a project with packages of its own, a folder with a skill, and our demo factory with \
five contracts. On Linux, with a stand-in for the agent.

### Not fixed

- The audit still refuses a factory in a folder whose own `apm.yml` names a package with \
instructions.
- A package in a local folder that is needed directly and by another package still gets no receipt.
- A contract that imports a skill and also the bundle that contains it is still refused.

### Not proven

- There was no new run with a real agent for this version. Tests use a stand-in.
- `run.yml` called by the tag `v0.9.1`.
- The same fingerprint on Windows, for a package that Git writes with other line endings there.

What the [note for 0.9.0]({repository}/releases/tag/v0.9.0) lists as not possible or not proven \
still holds, except for what is named above. GitHub signs at most 1,024 changed files; larger \
changes come in a later version.

See the [v0.9.1 changelog]({repository}/blob/v0.9.1/CHANGELOG.md).

""".replace("{site}", "https://danielmeppiel.github.io/apmx").replace(
    "{repository}", f"https://github.com/{REPOSITORY}"
)


def release_notes(version: str, commit: str) -> str:
    current_results = tuple(map(int, version.split("."))) >= (0, 4, 0)
    record_notes = (
        "Leaf records use `apm-contract-run/0.3` and factory records use "
        "`apmx-contract-chain/0.2`, separating execution from native assurance. "
        "Historical records are not rewritten and cannot authorize new handoffs.\n\n"
        if current_results else
        "Scalar contracts and single-contract invocations remain supported. Scalar run "
        "records retain `apm-contract-run/0.1`; multiple-output inventories use "
        "`apm-contract-run/0.2`. Existing saved runs are not rewritten.\n\n"
    )
    execution_notes = (
        "Complete validated and finalized execution yields COMPLETE (0), not isolation "
        "or certification. Incomplete work remains UNPROVEN (21); rejection 20; halt 22."
        if current_results else
        "Passing native checks yield UNPROVEN (21), rejection 20, operational halt 22."
    )
    patch_notes = (
        "## Changes in v0.3.1\n\n"
        "Correct the factory smoke fixture's native path comparison on Windows, "
        "without broadening the allowed `factory/.apm` writes or changing application behavior. "
        "The v0.3.0 preparation stopped before draft creation after this fixture false alarm; "
        "its source tag and CI evidence remain unchanged. These v0.3.1 archives are fresh builds, "
        "not relabeled v0.3.0 artifacts.\n\n"
    ) if version == "0.3.1" else ""
    if version == "0.3.2":
        patch_notes = (
            "## Changes in v0.3.2\n\n"
            "Use the declared target's path-component ordering for native inventories, "
            "rather than the verifier host's ordering. Keep exact whole-inventory equality, "
            "record multiplicity, case-sensitive path identity and every hash/format/symlink field. "
            "Stored manifests are never reordered or rewritten.\n\n"
            "All five v0.3.1 native builds and smoke matrices passed, but Linux draft staging "
            "stopped before release creation on a Windows inventory-order false alarm. "
            "This is separate from the v0.3.0 factory smoke fixture path comparison corrected "
            "in v0.3.1. The v0.3.0 and v0.3.1 tags and archive evidence remain unchanged. "
            "These v0.3.2 archives are fresh builds, not repacked or relabeled earlier artifacts.\n\n"
        )
    if version == "0.4.1":
        patch_notes = (
            "## Changes in v0.4.1\n\n"
            "Align the hermetic native smoke actor with the current Copilot event and "
            "presentation protocol, proving truthful public progress, completion and tool "
            "observations from the retained transcript without requiring successful leaf "
            "narration before native completion. Make the presentation regression portable "
            "across LF and CRLF output streams without weakening byte-identical transcript "
            "or finalization checks.\n\n"
            "No GitHub release or native assets were published for v0.4.0. Its immutable "
            "public source tag remains unchanged and records the failed release-preparation "
            "candidate. The v0.4.1 preparation also stopped before publication, so its "
            "immutable public tag records source only and no v0.4.1 archives exist.\n\n"
        )
    if version == "0.4.2":
        patch_notes = (
            "## Changes in v0.4.2\n\n"
            "Make the Windows logger presentation tests assert dim styling on actual "
            "elapsed-time metadata instead of a platform-dependent trailing line position. "
            "Use path-safe labels for native, LF and CRLF output variants while preserving "
            "exact newline translation, byte-identical transcript and finalization coverage.\n\n"
            "No GitHub release or native assets were published for v0.4.1. Its immutable "
            "public source tag remains unchanged and records the failed release-preparation "
            "candidate. These v0.4.2 archives are fresh builds and do not reuse, repack or "
            "relabel v0.4.1 assets. The earlier v0.4.0 tag and failed-candidate record also "
            "remain unchanged.\n\n"
        )
    if version == "0.5.0":
        patch_notes = (
            "## Changes in v0.5.0\n\n"
            "- Run a five-stage source factory that captures the consumer project implicitly "
            "and delivers checked code and documentation patches without per-file workspace "
            "declarations.\n"
            "- Opt in to bounded repair with fixed inputs and checks, a shared deadline and "
            "retained rejected attempts; contracts without a budget remain single-attempt.\n"
            "- Run the same source factory through the native OpenCode 1.2.24 profile as well "
            "as native Copilot.\n"
            "- Every COMPLETE run delivers an unsigned receipt (CycloneDX 1.5, in-toto/SLSA "
            "and Test Result evidence) under `receipt/`, formerly `evidence/`. Receipt export "
            "failure returns command exit 23 without changing the recorded COMPLETE outcome.\n"
            "- Verify a receipt with `apmx audit <receipt-dir>`, delegated to the bundled APM. "
            "`audit` is now a reserved word; run a directory named audit as `./audit`.\n"
            f"- Bundle official APM {APM_BACKEND_VERSION}, which fails preparation before any "
            "producer launches when a packaged contract's publisher ref is unavailable or "
            "incompatible with a consumer pin.\n"
            "- Default run output and `--plan` are compact: long check excerpts and harness "
            "stderr lines are condensed, and full details remain under `--verbose` and in the "
            "retained transcript.\n"
            "- The five-stage software-factory example can repair out-of-profile patches and "
            "documentation link mistakes within declared build and documentation budgets.\n"
            "- Ctrl+C during a POSIX agent run is a cooperative stop that still confirms "
            "cleanup only once the process group is gone.\n"
            "- apmx's internal Git operations no longer start Git's background maintenance, "
            "which could change a captured `.git` while it was copied and halt the run.\n\n"
            f"See the [v0.5.0 changelog](https://github.com/{REPOSITORY}/blob/v{version}/"
            "CHANGELOG.md).\n\n"
        )
    if version == "0.6.0":
        patch_notes = (
            "## Changes in v0.6.0: Accept factory PRs by proof\n\n"
            "Review a factory once, then accept its pull requests with one `apmx audit` "
            "workflow step instead of re-reading every generated diff "
            "(`examples/accept-factory-prs`).\n\n"
            "- `apmx audit` needs no flags: locally it audits the newest COMPLETE run; in a "
            "GitHub pull request it audits the receipt the PR adds and binds every changed file "
            "to a receipt output by SHA-256. `--format sarif` emits SARIF 2.1.0.\n"
            "- One policy file for APM and apmx: `apmx audit` discovers the same "
            "`apm-policy.yml` as `apm audit` (read from the PR base in a PR) and owns one "
            "`factories` section: approved definition digests, revoked capability content, "
            "required signatures and allowed signer workflows. Its rules gate with exit 1; an "
            "unreadable policy is INCOMPLETE (exit 2).\n"
            "- The Identity row verifies the receipt's GitHub artifact attestation with "
            "`gh attestation verify` and rejects unsigned receipts under `require_signed`.\n"
            "- `apmx check PRODUCER_RECEIPT [FACTORY]` reruns a factory's checks on a "
            "producer's output bytes with no agent and writes the receipt of record. "
            "`check` is now a reserved word.\n"
            "- The reusable `.github/workflows/run.yml` runs produce (agent), check (no agent) "
            "and attest (OIDC, no candidate code) as separate jobs. The `setup` action "
            "installs this release only after verifying its SHA-256; the `attest` action "
            "signs a VALID receipt. Reference them at `@v0.6.0` or its commit SHA.\n"
            "- `run.yml` runs a pinned factory package (`factory: owner/repo#ref`) against the "
            "caller's workspace, and `apmx check --from PACKAGE_REF` re-checks it; a ref that "
            "moves between jobs withdraws the receipt. Its `checks-requirements` input installs "
            "a factory's hash-pinned check tools for the produce and check jobs.\n"
            "- A PR may apply a factory's patch instead of committing the `.diff`: `apmx audit` "
            "applies it to the merge-base with strict `git apply`, and every touched file at "
            "head must match.\n"
            "- `apmx --from OWNER/REPO#REF --plan` previews a package that is not installed, "
            "resolving it in a private temporary workspace without installing anything or "
            "calling a model.\n"
            "- `scripts/demo.py prepare --factory-ref OWNER/REPO#TAG` prepares the demo kit "
            "against a pinned factory package, so it shows the same definition digest as a "
            "signed CI receipt.\n"
            "- Native Windows retries transient antivirus or indexer locks on the bundled "
            "APM pin and backend with bounded backoff instead of halting.\n\n"
            f"See the [v0.6.0 changelog](https://github.com/{REPOSITORY}/blob/v{version}/"
            "CHANGELOG.md).\n\n"
        )
    if version == "0.7.0":
        patch_notes = (
            "## Changes in v0.7.0: One receipt bundle, code-only PRs, central factories\n\n"
            "Receipts are one standard in-toto bundle; PRs carry only code; run factories "
            "centrally across repos.\n\n"
            "- **Breaking:** every COMPLETE run writes one `receipt.intoto.jsonl` (SLSA "
            "Provenance v1, in-toto Test Results and the CycloneDX 1.5 inventory, one DSSE "
            "envelope per line) plus content-addressed `evidence/sha256/<hex>`. It replaces the "
            "v1 `receipt/` folder, which is no longer read.\n"
            "- PRs carry code only. `run.yml` signs a SLSA Verification Summary over the "
            "delivered files and attests the receipt bundle beside it; `apmx audit` looks the "
            "PR's changed files up by SHA-256 in the signer's attestation store and refuses a "
            "PR built on a stale base.\n"
            "- Run factories centrally: `run.yml` takes `target-repository`, `target-ref`, a "
            "GitHub App (`target-app-client-id`, `target-app-private-key`) or `target-token`, "
            "and `deliver: pull-request|branch|bundle`. The agent's job never receives a target "
            "credential (`examples/factory-platform`).\n"
            "- Pin a signer to immutable code with `factories.signers[].workflow_sha`; the "
            "signing certificate's commit or annotated tag object both match.\n"
            "- `apmx audit --explain` and `--export abom`; stages record harness, harness "
            "version and models (recorded, not yet enforced).\n"
            "- Reference the actions and `run.yml` at `@v0.7.0` or its commit SHA.\n\n"
            f"See the [v0.7.0 changelog](https://github.com/{REPOSITORY}/blob/v{version}/"
            "CHANGELOG.md).\n\n"
        )
    if version == "0.7.1":
        patch_notes = (
            "## Changes in v0.7.1: A PR cannot rewrite its own gate\n\n"
            "Green means accepted by proof, and nothing else.\n\n"
            "- **Security:** the gate templates now run on `pull_request_target`, so the base "
            "branch's copy runs and a PR cannot edit or delete its own `audit` workflow (on "
            "`pull_request` it could, and the required check turned green). The PR head is "
            "checked out as bytes without credentials and nothing from it runs. Update your "
            "`audit.yml` the same way.\n"
            "- In a pull request, `apmx audit` never reads policy from the PR's working tree, "
            "runs APM's policy discovery in an empty project and refuses a `--policy` file "
            "inside the checkout.\n"
            "- A PR that carries no factory attestation fails with `Not a factory delivery`: "
            "the check only passes factory deliveries; merge other PRs through your normal "
            "review process (for example a ruleset bypass for maintainers).\n"
            "- Reference the actions and `run.yml` at `@v0.7.1` or its commit SHA.\n\n"
            f"See the [v0.7.1 changelog](https://github.com/{REPOSITORY}/blob/v{version}/"
            "CHANGELOG.md).\n\n"
        )
    if version == "0.8.0":
        patch_notes = (
            "## Changes in v0.8.0: Audit rows name what they check\n\n"
            "- **Breaking:** the `apmx audit` row `Ingredients` is now `Dependencies` in "
            "terminal output, JSON and SARIF (`apmx-audit/dependencies`) and `--explain "
            "dependencies`; `--explain ingredients` is gone, with no alias.\n"
            "- **Breaking:** the separate `Standards` row is removed. The same schema "
            "validation (in-toto Statement v1, SLSA Provenance v1, in-toto Test Result, "
            "CycloneDX 1.5, SLSA VSA v1) runs inside `Integrity`, so a schema failure is an "
            "`Integrity` failure with the same message. Rows are now Policy, Integrity, "
            "Factory, Checks, Dependencies, Revocation, Outputs, Identity.\n"
            "- The audit JSON schema is `apmx-audit/2`; update anything that parses rows by "
            "name.\n"
            "- Reference the actions and `run.yml` at `@v0.8.0` or its commit SHA, and re-pin "
            "`factories.signers[].workflow_sha` to `git rev-parse v0.8.0^{commit}`.\n\n"
            f"See the [v0.8.0 changelog](https://github.com/{REPOSITORY}/blob/v{version}/"
            "CHANGELOG.md).\n\n"
        )
    if version == "0.9.0":
        patch_notes = NOTES_0_9_0
    if version == "0.9.1":
        patch_notes = NOTES_0_9_1.replace("{commit}", commit)
    if not patch_notes and version != "0.3.0":
        raise ValueError(f"v{version} has no release note of its own in scripts/promotion.py")
    # Old news: later notes would mix it with what this release breaks.
    old_notes = (
        "## What's new since v0.2.0\n\n"
        "- Run a factory directory without writing orchestration: APMX derives execution "
        "order from the contracts' declared file dependencies.\n"
        "- Deliver multiple output files together. Handoffs require every declared file, "
        "complete passing checks and an intact recorded inventory; the aggregate artifact "
        "view retains admitted outputs and the original required inputs/checks.\n"
        "- Export real patches from private source edits with the bounded artifact tools, "
        "without changing the original checkout.\n"
        "- Discover selected imported skills through native Copilot skill discovery, "
        "with clearer package-preparation progress and bounded terminal evidence.\n"
        "- Try the software-factory example with optional Gherkin/Behave acceptance checks "
        "and separate regression checks. Its standalone checker now supports deeply nested "
        "Windows file paths with child-only Git configuration.\n\n"
        "## Compatibility and migration\n\n"
        "**BREAKING: imported skill metadata.** Previously accepted imported skills can "
        "now fail admission without a nonempty `name` and `description` in `SKILL.md`. "
        "Names must be 1-64 lowercase letters/digits separated by single hyphens, with "
        "no leading or trailing hyphen. Selected context names must not collide "
        "case-insensitively; unsupported activation metadata is rejected.\n\n"
        "Update the authored source package (for example, `name: handoff-style` with "
        "`description: Write concise handoffs.`), then select its updated revision through "
        "the normal dependency workflow, keeping `apm.yml` and its lock coherent. "
        "Do not patch generated `apm_modules` copies or edit lock digests by hand. "
        f"[Migration guide](https://github.com/{REPOSITORY}/blob/v{version}/"
        "docs/install.md#migrating-from-v020-to-v030).\n\n"
        if tuple(map(int, version.split("."))) < (0, 9, 0) else "## Running and records\n\n"
    )
    return (
        f"Standalone apmx {version}; candidate commit `{commit}`.\n\n{patch_notes}{old_notes}"
        f"{record_notes}"
        "Factory execution asks for consent interactively. Automation must pass "
        "`--allow-host-access --allow-unproven-inputs`; these flags do not admit failed "
        "or incomplete handoffs. Native execution is not a sandbox. "
        f"{execution_notes}\n\n"
        "## Installation and assurance limits\n\n"
        "Five native onedir archives include the runtime, LICENSE, NOTICE, release metadata, "
        f"and the pinned official APM {APM_BACKEND_VERSION} backend with its complete runtime under libexec/apm. "
        "Extract the complete archive; do not move the executable out of its runtime directory.\n\n"
        "Git, Copilot CLI, and contract-declared checker tools are external prerequisites. "
        "The CI actor is an explicitly hermetic Copilot JSONL protocol fixture, NOT live inference. "
        f"{execution_notes}\n\n"
        "No trusted publisher signature or Apple notarization is provided. macOS may carry "
        "PyInstaller's local ad-hoc signature; it is not publisher identity. "
        "Checksums prove byte integrity, not publisher authentication. "
        "Do not disable platform security to run these binaries.\n"
    )


def check_public_bundle(bundle: Path, version: str, commit: str) -> None:
    metadata = json.loads((bundle / "RELEASE.json").read_text(encoding="utf-8"))
    if metadata.get("version") != version or metadata.get("source_commit") != commit:
        raise ValueError("Native archive does not identify the reviewed source candidate")


def create_draft(
    repository: str, assets: Path, version: str, commit: str, *, public_release: bool = False,
) -> None:
    check_repository(repository, public_release=public_release)
    check_candidate(repository, version, commit)
    manifest = make_manifest(assets, version, commit)
    if public_release:
        for target in TARGETS:
            with tempfile.TemporaryDirectory(prefix="apmx-notice-preflight-") as temporary:
                bundle = extract_archive(
                    assets / archive_name(version, target), Path(temporary) / "extracted",
                )
                check_public_bundle(bundle, version, commit)
    notes = release_notes(version, commit)
    if public_release:
        notes = "**EXPERIMENTAL prerelease.** Native notices and exact downloaded bytes are gated; this is not production certification.\n\n" + notes
    with tempfile.TemporaryDirectory(prefix="apmx-release-notes-") as temporary:
        path = Path(temporary) / "notes.txt"
        path.write_text(notes, encoding="utf-8")
        subprocess.run(
            [
                "gh", "release", "create", f"v{version}", "--repo", repository,
                "--draft", "--verify-tag", "--target", commit, "--title", f"apmx {version}",
                "--notes-file", str(path),
                *(["--prerelease", "--latest=false"] if public_release else []),
                *[str(assets / name) for name in sorted(expected_names(version))],
            ],
            check=True,
        )
    drafts = gh_json("api", "--paginate", "--slurp", f"repos/{repository}/releases?per_page=100")
    matches = [item for page in drafts for item in page if item["tag_name"] == f"v{version}"]
    if len(matches) != 1:
        raise ValueError("Could not identify the newly created draft release")
    release_id = matches[0]["id"]
    _, uploaded = inspect_draft(
        repository, release_id, version, commit, public_release=public_release,
    )
    output_values(
        release_id=str(release_id), manifest_sha=digest(manifest),
        assets_fingerprint=asset_fingerprint(uploaded),
    )


def download_asset(repository: str, asset: dict, destination: Path) -> None:
    with destination.open("xb") as stream:
        subprocess.run(
            [
                "gh", "api", f"repos/{repository}/releases/assets/{asset['id']}",
                "--header", "Accept: application/octet-stream",
            ],
            stdout=stream, check=True,
        )
    if destination.stat().st_size != asset["size"]:
        raise ValueError("Downloaded asset size differs from candidate metadata")


def download_candidate(args) -> None:
    check_repository(args.repository, public_release=args.public_release)
    check_candidate(args.repository, args.version, args.commit)
    _, assets = inspect_draft(
        args.repository, args.release_id, args.version, args.commit, args.assets_fingerprint,
        public_release=args.public_release,
    )
    if args.destination.exists():
        raise ValueError("Asset download requires a fresh destination")
    args.destination.mkdir(parents=True)
    lookup = {asset["name"]: asset for asset in assets}
    filename = archive_name(args.version, args.target)
    for name in ("release-manifest.json", filename, filename + ".sha256"):
        download_asset(args.repository, lookup[name], args.destination / name)
    manifest_path = args.destination / "release-manifest.json"
    if digest(manifest_path) != args.manifest_sha:
        raise ValueError("Downloaded manifest differs from the build-anchored candidate")
    manifest = json.loads(manifest_path.read_bytes())
    if (
        manifest["schema"] != "apmx-release/1"
        or manifest["commit"] != args.commit
        or manifest["version"] != args.version
        or set(manifest["archives"]) != {archive_name(args.version, target) for target in TARGETS}
    ):
        raise ValueError("Downloaded manifest identifies a different candidate")
    archive = args.destination / filename
    verify_archive(archive, manifest["archives"][filename])
    bundle = extract_archive(archive, args.destination / "extracted")
    if args.public_release:
        check_public_bundle(bundle, args.version, args.commit)
    inspect_draft(
        args.repository, args.release_id, args.version, args.commit, args.assets_fingerprint,
        public_release=args.public_release,
    )
    output_values(bundle=str(bundle), archive_sha=digest(archive))


def write_verification(args) -> None:
    if (
        not args.public_release
        or args.repository != REPOSITORY
        or os.environ.get("GITHUB_REPOSITORY") != REPOSITORY
        or os.environ.get("GITHUB_SHA") != args.commit
        or os.environ.get("GITHUB_REF") != "refs/heads/main"
        or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or os.environ.get("GITHUB_WORKFLOW_REF") != f"{REPOSITORY}/{PUBLIC_WORKFLOW}@refs/heads/main"
    ):
        raise ValueError("Verification receipt requires the trusted public preparation workflow")
    if (
        not re.fullmatch(VERSION, args.version)
        or not re.fullmatch(r"[0-9a-f]{40}", args.commit)
        or args.release_id <= 0
        or not re.fullmatch(r"[0-9a-f]{64}", args.manifest_sha)
        or not re.fullmatch(r"[0-9a-f]{64}", args.assets_fingerprint)
    ):
        raise ValueError("Invalid verified candidate identity")
    run_id = int(os.environ["GITHUB_RUN_ID"])
    attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    if run_id <= 0 or attempt <= 0:
        raise ValueError("Invalid preparation workflow run identity")
    receipt = {
        "schema": VERIFICATION_SCHEMA, "repository": args.repository,
        "version": args.version, "commit": args.commit, "release_id": args.release_id,
        "manifest_sha": args.manifest_sha, "assets_fingerprint": args.assets_fingerprint,
        "workflow": PUBLIC_WORKFLOW, "run_id": run_id, "run_attempt": attempt,
    }
    with args.receipt.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    output_values(
        receipt=str(args.receipt), release_id=str(args.release_id),
        assets_fingerprint=args.assets_fingerprint, manifest_sha=args.manifest_sha,
    )


def check_verified_receipt(args) -> dict:
    run_id = args.verified_run_id
    if type(run_id) is not int or run_id <= 0:
        raise ValueError("Public publication requires a verified preparation run")
    run = gh_json("api", f"repos/{args.repository}/actions/runs/{run_id}")
    if (
        run.get("id") != run_id or run.get("status") != "completed"
        or run.get("conclusion") != "success" or run.get("event") != "workflow_dispatch"
        or run.get("path") != PUBLIC_WORKFLOW or run.get("head_sha") != args.commit
        or run.get("head_branch") != "main"
        or run.get("repository", {}).get("full_name") != REPOSITORY
        or run.get("head_repository", {}).get("full_name") != REPOSITORY
        or type(run.get("run_attempt")) is not int or run["run_attempt"] <= 0
    ):
        raise ValueError("Preparation run is not the successful trusted source workflow")
    pages = gh_json(
        "api", "--paginate", "--slurp",
        f"repos/{args.repository}/actions/runs/{run_id}/jobs?filter=all&per_page=100",
    )
    if not isinstance(pages, list) or not pages or any(
        not isinstance(page, dict) or not isinstance(page.get("jobs"), list) for page in pages
    ):
        raise ValueError("Incomplete preparation job evidence")
    jobs = [job for page in pages for job in page["jobs"]]
    if any(page.get("total_count") != len(jobs) for page in pages) or any(
        not isinstance(job, dict) for job in jobs
    ):
        raise ValueError("Incomplete preparation job evidence")
    for target in TARGETS:
        matches = [job for job in jobs if job.get("name") == f"Downloaded {target}"]
        if not matches or any(
            type(job.get("id")) is not int or job["id"] <= 0
            or job.get("run_id") != run_id or job.get("head_sha") != args.commit
            or type(job.get("run_attempt")) is not int
            or not 1 <= job["run_attempt"] <= run["run_attempt"]
            for job in matches
        ):
            raise ValueError(f"Missing or invalid downloaded-byte verification identity: {target}")
        latest_attempt = max(job["run_attempt"] for job in matches)
        latest = [job for job in matches if job["run_attempt"] == latest_attempt]
        if (
            len(latest) != 1 or latest[0].get("status") != "completed"
            or latest[0].get("conclusion") != "success"
        ):
            raise ValueError(f"Missing successful downloaded-byte verification: {target}")
    artifacts = gh_json("api", f"repos/{args.repository}/actions/runs/{run_id}/artifacts?per_page=100")
    if artifacts.get("total_count") != len(artifacts.get("artifacts", [])):
        raise ValueError("Incomplete verification artifact evidence")
    matches = [
        item for item in artifacts["artifacts"] if item.get("name") == VERIFICATION_ARTIFACT
    ]
    if len(matches) != 1:
        raise ValueError("Expected exactly one verified draft receipt")
    artifact = matches[0]
    if (
        artifact.get("expired") is not False
        or type(artifact.get("id")) is not int or artifact["id"] <= 0
        or type(artifact.get("size_in_bytes")) is not int
        or not 0 < artifact["size_in_bytes"] <= 65536
        or not isinstance(artifact.get("digest"), str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", artifact.get("digest", ""))
        or artifact.get("workflow_run", {}).get("id") != run_id
        or artifact.get("workflow_run", {}).get("head_sha") != args.commit
    ):
        raise ValueError("Invalid or expired verified draft receipt artifact")
    payload = subprocess.check_output(
        ["gh", "api", f"repos/{args.repository}/actions/artifacts/{artifact['id']}/zip"],
    )
    if (
        len(payload) != artifact["size_in_bytes"]
        or "sha256:" + hashlib.sha256(payload).hexdigest() != artifact["digest"]
    ):
        raise ValueError("Verified draft receipt transfer/hash mismatch")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        entries = archive.infolist()
        if len(entries) != 1 or entries[0].filename != VERIFICATION_FILE or entries[0].file_size > 16384:
            raise ValueError("Invalid verified draft receipt archive")
        receipt = json.loads(archive.read(VERIFICATION_FILE))
    if not isinstance(receipt, dict) or not isinstance(receipt.get("manifest_sha"), str) or not re.fullmatch(
        r"[0-9a-f]{64}", receipt.get("manifest_sha", ""),
    ):
        raise ValueError("Invalid verified draft manifest anchor")
    expected = {
        "schema": VERIFICATION_SCHEMA, "repository": args.repository,
        "version": args.version, "commit": args.commit, "release_id": args.release_id,
        "manifest_sha": receipt["manifest_sha"], "assets_fingerprint": args.assets_fingerprint,
        "workflow": PUBLIC_WORKFLOW, "run_id": run_id, "run_attempt": run["run_attempt"],
    }
    if receipt != expected:
        raise ValueError("Verified draft receipt identifies a different candidate or attempt")
    return receipt


def publish(args) -> None:
    check_repository(args.repository, public_release=args.public_release)
    check_candidate(args.repository, args.version, args.commit)
    if args.public_release:
        check_verified_receipt(args)
    inspect_draft(
        args.repository, args.release_id, args.version, args.commit, args.assets_fingerprint,
        public_release=args.public_release,
    )
    subprocess.run(
        [
            "gh", "api", "--method", "PATCH",
            f"repos/{args.repository}/releases/{args.release_id}", "-F", "draft=false",
            *(["-f", "make_latest=false"] if args.public_release else []),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    release = gh_json("api", f"repos/{args.repository}/releases/{args.release_id}")
    if release["draft"] is not False or (args.public_release and release.get("prerelease") is not True):
        raise ValueError("GitHub did not publish the verified draft")
    output_values(release_url=release["html_url"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("draft", "download", "record", "publish"))
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", REPOSITORY))
    parser.add_argument("--version", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--assets", type=Path)
    parser.add_argument("--release-id", type=int)
    parser.add_argument("--manifest-sha")
    parser.add_argument("--assets-fingerprint")
    parser.add_argument("--target", choices=TARGETS)
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--public-release", action="store_true")
    parser.add_argument("--verified-run-id", type=int)
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    if args.command == "draft":
        if args.assets is None:
            parser.error("--assets is required")
        create_draft(
            args.repository, args.assets.resolve(), args.version, args.commit,
            public_release=args.public_release,
        )
    else:
        if args.release_id is None or args.assets_fingerprint is None:
            parser.error("--release-id and --assets-fingerprint are required")
        if args.command == "record":
            if args.receipt is None or args.manifest_sha is None:
                parser.error("--receipt and --manifest-sha are required")
            write_verification(args)
        elif args.command == "download":
            if args.manifest_sha is None or args.target is None or args.destination is None:
                parser.error("--manifest-sha, --target, and --destination are required")
            download_candidate(args)
        else:
            publish(args)


if __name__ == "__main__":
    main()
