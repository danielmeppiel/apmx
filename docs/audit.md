# Auditing a delivery: `apmx audit`

`apmx audit` answers one question. Someone handed you files a factory
produced: can you trust that this factory, with these dependencies, produced
them, and that its checks passed? It needs no flags:

```text
$ apmx audit
Receipt   .apm/chains/20261021T184925Z-67361d3ba1d4/receipt.intoto.jsonl   (newest COMPLETE run)   5 contracts   unsigned

[i] Policy        none found
                  no apm-policy.yml in shop
                  no git origin, so no organization policy
[!] Integrity     11 statements intact and well-formed; line digests computed; 31 of 32 evidence files missing
                  missing in evidence/: definition.json, docs/checkout.md (before the change), src/checkout.py (before the change) and 28 more
                  Nothing here contradicts the receipt, but the missing files can't be checked. Copy the whole run folder for that.
                  Without the factory's definition, the list of checks wasn't compared with it: a check could be left out.
[+] Factory       definition sha256:0bec0549b9af..  danielmeppiel/apmx-demo-factory#v1.0.0  5 contracts, 9 checks
[+] Checks        9/9 passed (in-toto test-result)
[+] Dependencies  2 APM dependencies   apm audit --ci: clean (content, lock, drift)
                  installed bytes match CycloneDX inventory and recorded hashes
[i] Revocation    no policy: nothing revoked to check
[+] Outputs       4 files bound: docs/checkout.md src/checkout.py src/pricing.py tests/test_free_shipping.py
[!] Identity      unsigned: proves content binding, not who ran it

[+] VALID   (content-bound; not authenticated)
```

That is the checked-in five-stage receipt
([`receipt-v3`](../tests/unit/contracts/golden/receipt-v3/receipt.intoto.jsonl)),
placed under `.apm/chains/<id>/` without its `outputs/`. Of its `evidence/`, only the
list of changes is checked in.

**Since v0.8.0**, the Standards checks are part of the Integrity
row, the Ingredients row is named Dependencies, `--explain ingredients` is
`--explain dependencies`, and `--format json` reports `apmx-audit/2` (v0.7.1:
`apmx-audit/1`). The rest of this page uses the v0.8.0 names; on v0.7.1,
read Dependencies as Ingredients.

Every COMPLETE run writes a [receipt](evidence.md) next to its record:
`receipt.intoto.jsonl`, `outputs/` and `evidence/` in `.apm/runs/<id>/`,
`.apm/chains/<id>/` or `.apm/controllers/<id>/`. REJECTED and HALTED runs have
no receipt. Each run's `Next` line prints the exact audit command.

## What it audits, without flags

| Where | What | Outputs | Policy |
| --- | --- | --- | --- |
| Your machine | The newest COMPLETE run's `receipt.intoto.jsonl` under `./.apm/` (run ids start with a UTC timestamp). | Its `outputs/` are re-hashed when present. | Discovered (below). |
| A GitHub pull request (`pull_request_target`, or `pull_request`) | The PR carries **code only**. The list of its changes is looked up by SHA-256 in the attestation store of `factories.signers` (below). Only a valid factory delivery passes. | The PR's own change is bound to the signed delivery. | Discovered; the repository file is read from the PR **base**. Nothing in the PR's working tree is read. |

Ambiguity is never guessed: no receipt is exit 2 with a message saying what to pass.

### Pull requests: the gate

**Green means accepted on trusted evidence, and nothing else.** The required
`audit` check is the merge signal, so it passes only a PR that is exactly a
valid factory delivery: auto-merge on this check merges only factory
deliveries that verify against your policy. It is not a guarantee that the
code is correct; that is as good as the checks your policy approved. Every
other PR fails it:

```text
[x] Identity      not a factory delivery: nothing signed in acme/factories is about exactly this change of 1 file

[x] Not a factory delivery: no attestation from factories.signers is about exactly this change. This check only passes factory deliveries; merge other PRs through your normal review process (e.g. a ruleset bypass for maintainers).
```

Merge human PRs through the repository's normal path: a ruleset or branch
protection bypass for maintainers, after their usual review. Or keep
factories delivering to dedicated repositories or branches that only they
write to. apmx posts no reviews or comments.

A factory PR (opened from `run.yml`'s `apmx-delivery`) contains only the
delivered files, no receipt folder. **One digest covers them all.** In a PR,
apmx reads the event's base and head commits and:

- refuses to guess if the two have several common ancestors: exit 2. Merge the
  newest base branch into yours and push. If they have none, start your branch from
  the base. A checkout too shallow to tell is exit 2
  too: use `fetch-depth: 0`;
- refuses a file that both sides changed since their common ancestor, because a
  merge would mix the two versions: exit 1. The way out is the same, then start the
  check again: after the merge the old signature no longer fits.

Then it:

1. writes the [list of changes](evidence.md#the-list-of-changes) from Git's
   objects for `merge-base..head`: every changed file with its mode and SHA-256,
   before and after. No file is written to disk. The factory's receipt holds the
   same list, so if a single file is added, left out or edited, or its mode
   changes, it's another list with another SHA-256;
2. asks GitHub for the attestations stored for that one digest (`gh api
   repos/<signer repo>/attestations/sha256:<digest>`). If no `factories.signers`
   repository has one (apmx's receipt bundle or a SLSA VSA), the PR is refused
   (exit 1), and step 6 looks for the reason. A lookup that fails (network, API,
   authentication) is INCOMPLETE, exit 2;
3. verifies them with `gh attestation verify <list> --bundle <bundles>
   --repo <signer repo> --signer-workflow <workflow> --predicate-type
   https://slsa.dev/verification_summary/v1 --cert-oidc-issuer
   https://token.actions.githubusercontent.com --deny-self-hosted-runners`,
   for each `factories.signers` entry (Sigstore signature, transparency log,
   certificate). The attestations are fetched unfiltered because GitHub's list
   API refuses the VSA predicate type as a filter. It requires a PASSED SLSA VSA
   from an allowed signer, at its `workflow_sha` when pinned, whose
   `verifier.id` names that workflow at the signing commit;
4. fetches the receipt bundle the same signer attested over the same list
   and keeps exactly the statements the VSA's `inputAttestations` name by
   digest, then runs every structural and policy row on them. If the same
   change was signed more than once, for example on two bases, apmx tries each
   summary with its own receipt and takes the first that fits this PR (step 5).
   If none fits, it reports why the newest doesn't;
5. **freshness:** merging the PR must leave every signed file exactly as it was
   checked. So the PR base may have changed none of them since, except to the same
   bytes. A recorded base `gitCommit` must be in the PR base's history. Otherwise:
   `built on a stale base: src/pricing.py is different at base 1a2b3c4d5e6f; merge
   the newest main into the branch and push it, then start the check again (run.yml
   with branch); the agent needn't work again`. If the factory delivers more than one
   patch, it has to run again instead;
6. **after a refusal**, apmx writes the same list for the PR's earlier commits, at
   most 20. If one of them is signed, it compares the PR as it is now with it:

   - if merging the PR still leaves exactly the signed files, and nothing else, it's
     accepted by that signature. That happens when main got some of the files with the
     same bytes, and the branch merged main;
   - otherwise the refusal stays, and names the files:

     ```text
     [x] Identity      not a factory delivery: nothing signed in acme/shop is about exactly this change of 20014 files
                       its commit 1e1199571cc9 is signed, but now: PR #7 changes notes.txt, which is not a delivered file (15 files too many, 1 file missing, 2 files different)
                       ... and 5 more too many
                       leaves out src/new.py, which the delivery changes
                       changes src/app.py, whose bytes differ from the delivered file (SHA-256)
     ```

   Only signed commits are used for this. After a squash or a force push the signed
   commit is gone; then the refusal has no names and says so.

**There is no limit on the number or size of files.** A PR can be hostile, so
apmx reads and hashes one file after the other and keeps little else in memory, and
nothing on disk, before a signature for the list exists. What such a PR can cost is time:
that's why the gate's job has `timeout-minutes: 15`. If your own project needs
longer, raise it.

Use `actions/checkout` with `fetch-depth: 0` so both commits are present; a
missing commit is exit 2. Nothing from the PR is executed or read as
configuration: apmx hashes the PR's bytes from Git objects, reads
`apm-policy.yml` from the base commit (never the working tree, even when the
base has none), looks up the policy of the organization that owns the PR's
**base** repository, runs the bundled APM for that in an empty project, refuses
a `--policy` file inside the checkout, and reinstalls dependencies from the
attested lock in a temporary project with `APM_NO_SCRIPTS=1`.

The gate needs `factories.signers`: without them there is nothing to look
attestations up from, and the result is INCOMPLETE (exit 2).

#### Moving from v0.9.1 or earlier

**The signatures have a new format.** Up to v0.9.1 every file was signed on its own;
now one signature covers the list of all changes. This version's gate doesn't find the
old signatures, and the gate of v0.9.1 or earlier doesn't find the new ones. That's why
the gate, `run.yml` and the policy move together, in **one pull request**, merged by
your usual review:

- in the factory's workflow and in `audit.yml`, the new version of `run.yml` and
  `setup`;
- in `audit.yml`, `timeout-minutes: 15` for the job `audit`: the templates up to v0.9.1
  don't have it, and without it a pull request can hold a runner for 6 hours;
- in `apm-policy.yml`, the signer's new `ref` or `workflow_sha`, and each factory's
  new fingerprint. A person can approve it again without a run: with the new version,
  it's the last line of `apmx FACTORY --plan`. [The
  steps](https://danielmeppiel.github.io/apmx/docs/manage-policy/#approve-a-factory-before-its-first-run)
  also say when there is none yet; then take the `definition-sha256` that a run prints.

Merge or close open deliveries first, or run their factories again afterwards. If
the signer is in another repository, change both together. In between, deliveries
are refused, never accepted by mistake. The receipt itself has a new format, too:
`apmx audit` of an old receipt says `Unsupported build type`, and so does an old
`apmx audit` of a new one. Use the version that wrote it.

```yaml
# .github/workflows/audit.yml in the receiving repository
on:
  pull_request_target:            # runs the default branch's copy of this file
    types: [opened, synchronize, reopened, edited]
    branches: [main]              # your default branch, the one you protect
permissions:
  contents: read
  attestations: read
jobs:
  audit:
    runs-on: ubuntu-latest
    timeout-minutes: 15             # a pull request can only cost time; end that
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.head.sha }}   # bytes to hash; never executed
          allow-unsafe-pr-checkout: true   # checkout asks for this for forks
          fetch-depth: 0
          persist-credentials: false
      - uses: danielmeppiel/apmx/.github/actions/setup@v0.9.1   # installs apmx 0.9.1
      - run: apmx audit
        env:
          GH_TOKEN: ${{ github.token }}   # gh attestation verify
```

### A PR cannot rewrite its own gate

A workflow on `pull_request` runs the **PR's own copy** of its file, so a PR can
edit it to `exit 0`, or delete it. Two set-ups avoid that. Pick one:

| Your repository | Set-up | Who can do it | Holds against people and agents who can push |
| --- | --- | --- | --- |
| In an organization with GitHub Enterprise Cloud | [A required workflow](#a-required-workflow-for-an-organization) | An organization owner | Yes, by GitHub's description |
| Any other, such as a personal public one | [Your own gate file, allowed by an Actions policy](#your-own-gate-file-allowed-by-an-actions-policy) | A repository administrator, on every plan | **No**, unless [the gate signs its result](#let-the-gate-sign-its-result) |

#### Your gate never starts?

Since 2 December 2026 GitHub blocks `pull_request_target` in **public**
repositories unless an Actions policy allows it. The run ends at once as
*Startup failure*, has no job, and says:

```text
GitHub restricts `pull_request_target` on public repositories by default. To allow the event trigger, configure an Actions policy.
```

The pull request then waits for the required check `audit`, which never comes.
Fix this at once: while the gate can't start, **any other** workflow whose job is
named `audit` satisfies the required check, even one the pull request brings.
Private and internal repositories aren't affected.

#### Your own gate file, allowed by an Actions policy

1. Put the file above on the default branch as `.github/workflows/audit.yml`.
   `pull_request_target` always runs the copy on the **default branch**,
   whatever branch the PR goes to.
2. For a public repository, open **Settings**, then **Actions**, **Policies**,
   and create a policy: enforcement **Active**, target only the workflow
   `.github/workflows/audit.yml`, and under *Restrict events* allow only
   `pull_request_target`. Or let an administrator run:

   ```sh
   gh api -X POST repos/OWNER/REPO/actions/policies --input - <<'JSON'
   {"name": "apmx gate", "enforcement": "active",
    "conditions": {"workflow_path": {"include": [".github/workflows/audit.yml"], "exclude": []}},
    "rules": [{"type": "restrict_action_events",
               "parameters": {"allowed_events": ["pull_request_target"]}}]}
   JSON
   ```

   An organization owner can create the same policy for many repositories. The
   policy goes by the file's name: on every branch, a workflow file with this name
   can start only on the events the policy lists.
3. Open a test pull request that changes any file. `audit` must run and fail with
   `Not a factory delivery`. If nothing runs, see above.
4. Create a branch ruleset for the default branch, with two rules:
   - **Require a pull request before merging.** No approval is needed. Without
     this rule, a commit whose own checks pass can be pushed directly. Under
     *Allowed merge methods* leave only **Merge** or **Squash**, not **Rebase**:
     that replays the commits one by one, and the gate checks only their result.
   - **Require status checks to pass:** `audit`, with **GitHub Actions** as its
     source. Turn on **Require branches to be up to date before merging**: the gate
     doesn't run again when the default branch moves on, and its answer holds only
     for the base it saw.

   Don't use a merge queue: the gate doesn't know its event, `merge_group`.

   For a private repository GitHub offers rulesets from the Pro and Team plans on.
5. Go back to the test pull request. GitHub must now mark `audit` as *Required*
   and refuse the merge. A red check alone doesn't show that. If you may bypass
   the ruleset, GitHub offers you that instead. Then close the pull request.

The job runs with the repository's own token, so it has read-only permissions,
checks the PR head out without credentials, and runs nothing but `apmx audit`:
no scripts, no package installs, nothing from the PR. That is why
`allow-unsafe-pr-checkout` is safe here. Don't add a step that runs the PR's
files.

**This set-up doesn't hold against anyone who can push a branch, including an
agent.** It guards against mistakes and against forks. GitHub accepts a check by
its name and the app that reported it, not by its workflow file, and every
workflow reports as *GitHub Actions*. So a branch can bring its own job named
`audit`. If the gate runs too, both must pass, and the pull request stays blocked
(measured below). But if the gate doesn't start, the other `audit` counts alone.
GitHub warns that the event [may not
start](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request_target)
for branches with certain names, such as those that look like a commit SHA; in
our one test it did. We conclude the same for the moments before the gate has
started, and haven't tried that.

The answer is a required workflow. Without GitHub Enterprise Cloud, let the gate
sign its result. Someone who works with an administrator's login can change any
of this, so never give an agent yours.

#### Let the gate sign its result

A ruleset can demand that a check comes from one particular GitHub App. Give the
gate an App of its own, and keep its key where only the default branch's
workflows can read it. A job in another branch can then copy the name, but not
the sender. If the gate doesn't start, the result is missing and GitHub refuses
the merge. All of this is available in personal public repositories on every
plan. **We have put it together from GitHub's documentation and haven't tried
it.**

1. Create a GitHub App with one permission, *Commit statuses: read and write*,
   and install it on this repository only. No other use, no webhook.
2. In **Settings**, **Environments**, create `apmx-gate`. Under *Deployment
   branches and tags* allow only the default branch. Store the App's private key
   there as the secret `APMX_GATE_KEY`, and its client ID as the variable
   `APMX_GATE_APP`. Never store the key as a repository secret: every branch
   can read those.
3. Let the job use the environment, and report its result as the App:

   ```yaml
   jobs:
     audit:
       runs-on: ubuntu-latest
       timeout-minutes: 15
       environment: apmx-gate
       steps:
         # checkout and setup as above
         - id: audit
           run: apmx audit
           env: { GH_TOKEN: "${{ github.token }}" }
         - id: app
           if: ${{ !cancelled() }}
           uses: actions/create-github-app-token@64ab729a6294000f5aa4a4bc0b73d1f32bc45510 # v3.3.0
           with:
             client-id: ${{ vars.APMX_GATE_APP }}
             private-key: ${{ secrets.APMX_GATE_KEY }}
             permission-statuses: write
         - if: ${{ !cancelled() }}
           env:
             GH_TOKEN: ${{ steps.app.outputs.token }}
             HEAD: ${{ github.event.pull_request.head.sha }}
             STATE: ${{ steps.audit.outcome == 'success' && 'success' || 'failure' }}
           run: gh api "repos/$GITHUB_REPOSITORY/statuses/$HEAD" -f context=apmx-gate -f state="$STATE"
   ```

4. In the ruleset, require `apmx-gate` instead of `audit`, and pick **your App**
   as its source. GitHub lists it once it has reported a result.
5. Test it twice: with a pull request as in step 5 above, and with one from a
   branch that brings its own job and status named `apmx-gate`. GitHub must
   refuse both.

Keep `branches:` in the workflow. A pull request to another branch is judged by
that branch's policy, and its result must not count for the default branch.

#### A required workflow for an organization

Put the gate in one central repository, and let an organization ruleset with
**Require workflows to pass before merging** name that file, pinned to a commit.
[`examples/factory-platform`](../examples/factory-platform) has the files and
the steps. GitHub takes the file from the central repository, never from the pull
request, so it can run on `pull_request`: no Actions policy is needed, also in
public repositories. The run is identified by its workflow file, not by a check
name, so a job of the same name doesn't count.

- The gate's repository must be at least as visible as the ones it guards. A
  public workflow runs in all of them, an internal one in internal and private
  ones, a private one **only in private ones**. To guard public repositories, put
  the gate into a public repository.
- Target only the default branch. A pass for one branch may still count after
  the pull request is switched to another.
- In the same ruleset, set the two rules of [step 4
  above](#your-own-gate-file-allowed-by-an-actions-policy) too: a pull request, merged
  with **Merge** or **Squash** only, and the check `audit` with **Require branches to
  be up to date before merging**. The workflow rule itself has no such option.
- GitHub ignores `types` and `branches` here. A new base branch doesn't start the
  gate again: push, or close and reopen the pull request.
- If the ruleset is missing, nothing says so: pull requests merge without a gate.
  Look at *Settings, Rules, Rulesets* of a repository to see that it applies.
- Whoever can change the ruleset, bypass it, or push to the central repository
  can still get around it. Repository administrators and forks can't.

#### Why not just `pull_request`

It needs no set-up, and it isn't a gate: a pull request that changes or deletes
the file decides its own result. `apmx audit` can't help. When it runs, it
already refuses a PR that changes this file, because no signed delivery contains
it; a PR that takes the step out doesn't run it.

#### What we measured, and what we only read

What was measured on `danielmeppiel/apmx-demo-shop` (branch protection
requiring the check `audit` from GitHub Actions, October 2026):

| PR | Check runs named `audit` on the PR head | Merge state |
| --- | --- | --- |
| Gate on `pull_request`; the PR adds a `pull_request` job named `audit` that exits 0 | gate failure, spoof success (also when the spoof ran last) | `BLOCKED` |
| Gate on `pull_request`; the PR also deletes its copy of `audit.yml` | spoof success only | `CLEAN`: **mergeable** |
| Gate on `pull_request_target`; the PR adds the spoof and rewrites its `audit.yml` to exit 0 | base gate failure, spoof success, rewritten copy success | `BLOCKED` |

On 25 December 2026, in a public repository **without** an Actions policy: the
gate on `pull_request_target` ended as *Startup failure* with the text above, and
a PR without other checks was `BLOCKED`. A PR that added a workflow with a job
named `audit` was `CLEAN`: **mergeable**.

The same day in the same repository, **with** the policy created by the command
above:

| PR | The gate | Merge state |
| --- | --- | --- |
| A signed delivery | [accepts it](https://github.com/danielmeppiel/contoso-payments/actions/runs/51818736522) | `CLEAN` |
| An ordinary change | [refuses it](https://github.com/danielmeppiel/contoso-payments/actions/runs/51818727407) | `BLOCKED` |
| Brings its own job `audit` that always passes | [refuses it](https://github.com/danielmeppiel/contoso-payments/actions/runs/51818714046); GitHub shows both results | `BLOCKED` |
| The same, from a branch named `981cfd2`, like a short commit SHA | [starts and refuses it](https://github.com/danielmeppiel/contoso-payments/actions/runs/51818801000) | `BLOCKED` |

GitHub refused to create a branch named with 40 hex digits.

Only read in GitHub's documentation, not tried by us: the [required
workflow](https://docs.github.com/en/enterprise-cloud@latest/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#require-workflows-to-pass-before-merging)
on `pull_request`, a [check from one
App](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#require-status-checks-to-pass-before-merging)
with its key in an
[environment](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments),
and pull requests from forks with `allow-unsafe-pr-checkout`. The [Actions
policy](https://docs.github.com/en/actions/how-tos/administer/control-workflow-execution)
was created with the command, not by clicking through the settings. GitHub doesn't say whether
its default block stays in force for your other files once you have a policy for
one; assume it doesn't, and look at them.

Don't put an `if:` on the job: a skipped required job counts as passed.

The setup action downloads the native release archive for the runner and
installs it only if its SHA-256 matches the release's `.sha256` file, the
release manifest and, if you give one, the `sha256` input. Reference the
actions and `run.yml` by an immutable release tag such as `@v0.9.1`, or by
that tag's commit SHA. apmx publishes no moving major tag (`@v1`).

**Offline route.** Off GitHub, ship the bundle with the files and run
`apmx audit receipt.intoto.jsonl --outputs DIR`: the same structural and
policy rows, with the files re-hashed. In a PR, an explicit bundle binds the
PR's change to it instead (without `--outputs`).

## Policy: one `apm-policy.yml`, one apmx section

apmx has no policy file of its own. It reads the same `apm-policy.yml` that
`apm audit` uses. **An organization's policy always applies. Everything else can
only make it stricter:**

1. **The organization's**, always looked up in its `.github-private`, `.github`,
   `.apm` or `_apm` repository; the first that has an `apm-policy.yml` counts, as
   in APM. The organization owns the `origin` remote or, in a pull request, the
   **base** repository that GitHub's event names, also when the PR comes from a
   fork or the gate checks out another repository.
2. **`--policy SOURCE`** adds one more: `owner/repo`, an `https://` URL or a file.
   A policy that you name must load. `--policy org` adds nothing, but the audit
   doesn't pass unless some organization policy was found, private or public.
3. **`apm-policy.yml` at the repository's Git top level.** In a pull request it is
   read from the **PR base commit**; a policy the PR adds is ignored.

Any of them may `extends:` another. An `extends: org` is allowed and changes
nothing: the same policy counts once. The Policy row names every policy in force,
with the commit when it came from a repository:

```text
[+] Policy        acme/.github@1a2b3c4d5e6f (organization) + apm-policy.yml (repository, PR base 4fed7ee21e1d)   factories enforcement block
```

APM keeps owning its own keys: the Dependencies row runs `apm audit --ci
--policy` once for each policy that has APM rules, and all must pass. apmx owns
exactly one top-level section, `factories`, and reads it from the raw document
itself. It reuses the bundled APM only to locate the policy and to learn whether
APM can load it (`apm policy status --json`); it never reads or reinterprets
APM's keys, apart from `extends` and a top-level `enforcement: off`.

### When the organization's policy can't be seen

GitHub answers "404 Not Found" both when a repository doesn't exist and when the
token may not see it. A workflow's own `github.token` sees only its own
repository and public ones. So:

- **Every candidate answers 404:** the audit goes on without an organization
  policy. The Policy row warns (`[!]`) that a private one would look the same, and
  the last line says `organization policy not seen`. This is all apmx can know, and
  an organization without a policy must work.
- **`.github-private` answers 404 and a public `.github` has a policy:** that one
  applies, and the row warns (`[!]`) that a private, maybe stricter one would look
  the same. The warning also shows when there is no private one.
- **Anything else** (401, 403, 429, a server or network error, a redirect, a
  malformed file) is "could not be loaded": INCOMPLETE, exit 2.

If your policy is private, make sure that no gate misses it:

- **Public pointer.** Keep the policy in `acme/.github-private`, and let the public
  `acme/.github/apm-policy.yml` extend it: `extends: acme/.github-private`. **Any
  public policy must do this if there is a private one.** A gate whose token can
  read the private policy uses it. Any other gate finds the public file, can't
  follow it, and is INCOMPLETE. The price: everyone can see that a policy exists, and
  every repository's gate needs a token with *Contents: read* on `.github-private`.
- **Name the exact repository in the gate**, if the organization owns the gate's
  workflow (a ruleset's required workflow): `apmx audit --policy
  acme/.github-private`. `--policy org` isn't enough: a public policy satisfies it.

A token that can't read the policy, an outage or a used-up rate limit then stops
the merge instead of dropping the rules.

```yaml
# apm-policy.yml (repository or org)
enforcement: block                       # APM's own switch for APM's rules
dependencies:
  deny: [acme/compromised-skill]         # APM's rule, enforced in the Dependencies row
factories:                               # apmx's section
  allow:                                 # approved definitions; null = no opinion, [] = none
    - "acme/checkout-factory@sha256:0311c27f3d7b..."
  require_signed: true                   # reject deliveries that are not signed (see Identity)
  signers:                               # who may sign; null = no opinion, [] = none
    - workflow: danielmeppiel/apmx/.github/workflows/run.yml   # optional @<ref>
      workflow_sha: "0000000000000000000000000000000000000000"   # placeholder: set to `git rev-parse v0.9.1^{commit}`
      repo: acme/factories                 # where the factory ran (default: this repository)
      ref: refs/heads/main                 # the branch there that may call the workflow
  revoked:                               # capability content revoked by incident response
    - purl: "pkg:github/acme/style@3f2a..."
      bodySha256: "dead..."
  enforcement: block                     # block (default) or warn, for a staged rollout
```

APM 0.33.0 prints `Unknown top-level policy key: 'factories'`. That warning
is expected and harmless. APM 0.33.0 also reports a policy whose only section
is `factories` as `empty`; apmx still applies its rules and runs
`apm audit` without a policy, because APM has none to enforce.

- `allow`: entries use the `dependencies.allow` grammar with an optional
  definition pin, `<package pattern>[@sha256:<definition digest>]`. The digest
  is the SHA-256 of the receipt's canonical factory definition, which leaves out
  packages that only the project uses. It is named by the
  provenance's `externalParameters.factory.definition` (the Factory row and
  `facts.definitionSha256` show it), and it is what apmx matches. A pinned
  entry's package is a label; an unpinned pattern such as `acme/*` allows
  nothing yet, and the Factory row says so.
- `signers`: `workflow: owner/repo/.github/workflows/<file>.yml`, optionally
  pinned to the signer's ref with `@<ref>` (for example `@refs/tags/v0.9.1`), an
  optional `workflow_sha`, and an optional `repo: owner/repo`: the repository
  the factory ran in, where its attestations are stored. `repo` defaults to the
  repository being audited.
- `ref` (since 0.9.0): the branch or tag of `repo` that must have called the
  workflow, as a full ref. In a PR of `repo` itself the default is the PR's
  **base branch**. For a signer in another repository, and outside a PR, there
  is no default: without `ref` nothing it signed is accepted, and the Identity
  row says what to add. Whoever can push to the branch named here can have
  anything signed, so protect it. Deliveries signed by v0.9.1 or earlier
  aren't accepted at all: see [Moving from v0.9.1 or earlier](#moving-from-v091-or-earlier).
- `workflow_sha` (40 hex) pins the signer workflow's code. Whoever controls the
  workflow's repository can move a tag or a branch, so `@<ref>` alone does not
  pin the reviewed `run.yml`; `workflow_sha` does. Pin the **commit**: `git
  rev-parse v0.9.1^{commit}` for apmx's `run.yml@v0.9.1` (the all-zero SHA in
  the examples is a placeholder for it; for `run.yml@v0.9.0` it was
  `c7a06e8cac8e25499d1a0bbed4d78d9ed3ab2928`). `workflow: <file>.yml@<40-hex sha>` is the
  same pin. apmx compares it with the signing certificate's Build Signer Digest
  (Fulcio extension OID `1.3.6.1.4.1.57264.1.10`, the OIDC `job_workflow_sha`
  claim; `gh attestation verify --format json` shows it as
  `buildSignerDigest`). For a workflow called by commit, that digest is the
  commit. For a workflow called by an annotated tag, GitHub reports the tag
  object's SHA instead (for `run.yml@v0.6.0`, `367ca846435d34f2e89f870335eeb709f3954c49`). apmx then
  resolves that tag object read-only with `gh api
  repos/<owner>/<repo>/git/tags/<sha>`, and the pin matches if the tag names
  that commit; the row says `at <commit12> (tag object <sha12>)`. Pinning the
  tag object itself (`git rev-parse v0.9.1`) also works, without the lookup;
  it hashes its target commit, so it is just as immutable. If the lookup
  fails, the audit is INCOMPLETE (exit 2), never a pass. Re-pin when you upgrade
  the `run.yml` you call.
- `revoked`: a capability is revoked only when both its `purl` and its
  `bodySha256` match exactly. The same content stays revoked when it is
  reinstalled from another path, and a `purl` alone never revokes.
- **Enforcement:** `factories` rules are gate rules. A violated `allow`,
  `require_signed`, `revoked` or signer `workflow_sha` rule is `[x]` and exit 1. APM's top-level
  `enforcement: warn` does **not** soften them; a policy that cannot be loaded
  is never treated as a pass either (the
  [microsoft/apm#3195](https://github.com/microsoft/apm/issues/3195) lesson).
  `factories.enforcement: warn` makes violations `[!]` for a staged rollout.
  Only a top-level `enforcement: off` disables them, and the Policy row says
  `factories off`. It disables them only if every policy in force that has a
  `factories` section or sets `enforcement` says `off`. A repository therefore
  cannot switch off the organization's rules; the Policy row notes that its `off`
  is ignored.
- **Merging:** apmx merges its own section across all policies in force and what
  they extend, tighten-only and in any order. `allow` and `signers` keep only the entries every level that
  sets them allows, `require_signed` is true if any level sets it, `revoked`
  is the union, and `factories.enforcement` is `warn` only if every level that
  sets it says `warn`. A level allows a signer entry when it lists the same
  `workflow`, `repo` and `ref` with no `@<ref>` or `workflow_sha` the entry lacks: a
  child can pin a signer its parent lists unpinned, but it cannot unpin one
  (an unpinned child entry is dropped and the parent's pinned entry is kept),
  and two different pins allow nothing. If the policies share no signer, nobody may
  sign: every delivery is refused. Upper and lower case don't matter in
  `workflow` and `repo`.

| Situation | Result |
| --- | --- |
| No policy anywhere | Structural audit only: `Policy  none found`, `[i]` without a Git origin, `[!]` with one (see above). Exit 0 if valid. |
| Policy found | Its `factories` rules apply; APM's rules apply in Dependencies. |
| Any policy unloadable (malformed, any answer but 404, a named policy that isn't there, unreachable `extends`, an unknown `factories` key, a bad digest, or no bundled APM) | `INCOMPLETE`, exit 2. Never a pass. |
| `require_signed` and an unsigned delivery | Identity `[x]`, exit 1 (`[!]` with `factories.enforcement: warn`). |

Remote policies and `extends` parents are read from `github.com` repositories
(GitHub contents API with your `GITHUB_APM_PAT`, `GITHUB_TOKEN` or `GH_TOKEN`,
else the login APM finds in `gh` or Git's credential helper)
and `https://` URLs. Any other host is unloadable (exit 2).

## Command

```text
apmx audit [RECEIPT] [--policy SOURCE] [--outputs DIR] [--offline] [--format text|json|sarif]
apmx audit [RECEIPT] --explain [factory|stages|checks|dependencies|outputs]   # v0.7.1: ingredients, not dependencies
apmx audit [RECEIPT] --export abom [-o FILE]
```

| Option | Overrides |
| --- | --- |
| `RECEIPT` | A `receipt.intoto.jsonl` (or its run directory). In a PR, the PR's change is bound to it, relative to its `<root>/.apm/` workspace or the repository root. |
| `--policy SOURCE` | Nothing: it adds a policy to the organization's and the repository's. A relative file is resolved from your current directory. In a PR, a file inside the checkout is refused (exit 2): it is the PR's own copy. |
| `--outputs DIR` | Re-hash the delivered files in `DIR` against the subjects (instead of the PR binding). |
| `--change REPOSITORY BASE HEAD PREFIX` | For a signer: `RECEIPT` must list exactly the files that differ between two commits, and no [control file](#check-a-branch). `run.yml` uses it before it signs a branch. |
| `--offline` | Network use. APM is not launched and nothing is fetched: Dependencies reads `not audited (offline)`, signatures and the organization's policy `not checked (offline)`. Only local policy files are read. |
| `--format json` | Machine output (`apmx-audit/1` on v0.7.1): `{"schema": "apmx-audit/2", "receipt", "selection", "result", "exitCode", "reason", "assurance", "signed", "rows", "facts"}`; `assurance` is the text in the final line's parentheses, such as `content-bound; not authenticated`, plus `; organization policy not seen` when none was found or `--offline` didn't look. `facts.stages` lists each stage's harness, version and models. |
| `--format sarif` | SARIF 2.1.0 for GitHub code scanning: one result per `[x]` (error) or `[!]` (warning) row. |
| `--explain [TOPIC]` | Print what the receipt records (factory, stages, checks, dependencies, outputs; default all), after it verifies structurally. `factory` names the standards the statements are schema-valid against. Replaces v1's `summary.md`. |
| `--export abom` | Write the inline CycloneDX 1.5 inventory as a standalone file for SBOM tools (stdout, or `-o FILE`; never overwrites). |

`audit` is a reserved word. To run a local directory named `audit`, write `./audit`.

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | VALID: every row passed. Warnings (`factories.enforcement: warn`, an unsigned local receipt without `require_signed`, dependencies `not audited (offline)`) still count as valid. `--offline` stays valid only for a local receipt whose policy does not set `require_signed`. With `require_signed` the signature is `not checked (offline)`, and in a PR neither is the organization's policy: INCOMPLETE, exit 2. |
| 1 | INVALID: a structural row failed, outputs differ, a PR is not a factory delivery, the PR changes files no signed delivery covers or is built on a stale base, reinstalled dependencies differ, `apm audit --ci` failed, or a `factories` rule rejected the delivery. |
| 2 | Not a pass: usage error, missing receipt or list of changes, a PR change that could not be read, a policy that could not be loaded, a PR gate without signers, attestations that could not be looked up, or dependencies or signatures that could not be checked (network or authentication). |

The final line is `VALID`, `INVALID <first reason>` or `INCOMPLETE <reason>`;
for a PR that is not a factory delivery it is the `[x] Not a factory
delivery: ...` message above (`--format json`: `"result": "invalid"`, that
message as `reason`, and `facts.delivery`).
Output is printable ASCII and uses the `[+]`, `[x]`, `[!]` and `[i]` symbols.
Colour appears only on a terminal, and never when `NO_COLOR` is set.

## Rows

Structural rows (Integrity, Factory, Checks, Outputs) run in order
and stop at the first failure. Later rows show `[i] not evaluated`, and APM is
never launched for a receipt that is already invalid.

| Row | What it checks |
| --- | --- |
| Policy | Which policy applies, from where, and the `factories` enforcement; `none found` is reported, never assumed. |
| Integrity | (Since v0.8.0 this row includes the schema checks; v0.7.1 reports them as a separate Standards row.) Every line is a canonical unsigned DSSE envelope of an in-toto statement; one provenance, one CycloneDX, at most one VSA, whose `inputAttestations` bind exactly the other lines by SHA-256. Every `evidence/sha256/<hex>` file that is there matches its name; a changed one is INVALID. Missing ones, also those that only a rejected attempt's record names, make the row `[!]`; the verdict stays VALID. Only a missing list of changes makes it INCOMPLETE, in the row Outputs. Then every statement is well-formed against its standard: in-toto Statement v1 (upstream protobuf bindings), SLSA Provenance v1, in-toto Test Result v0.1, SLSA VSA v1, and CycloneDX 1.5 against the pinned JSON Schema. A schema failure is an Integrity failure. |
| Factory | Build type `.../build/factory/v3`, the factory definition digest and stages; with the definition in `evidence/`, its stages, checks and outputs agree; capability bindings agree with the CycloneDX inventory. With `factories.allow`, the digest must be on the list. |
| Checks | One PASSED Test Result per declared check of the final candidate, whose configuration names the check, command, stage and definition. |
| Dependencies | Dependency trust, delegated to APM (see below). Named Ingredients on v0.7.1. |
| Revocation | No selected capability matches a `factories.revoked` entry (exact `purl` and `bodySha256`). |
| Outputs | Every statement names the same list of changes, and the list is well-formed. If it isn't in `evidence/`, the row is `[!]` and the result INCOMPLETE (exit 2): nothing is wrong, but nothing says which files were delivered. Locally the files are re-hashed; in a PR the change is bound (gate above). |
| Identity | With `factories.signers`, a signed VSA over the list of changes from those workflows (below). Without signers, `[!]`: content binding only. |

The CycloneDX schemas (`bom-1.5`, `spdx`, `jsf-0.82`, pinned by SHA-256 at the
upstream commit noted in `NOTICE`) ship inside apmx, so structural audit works offline.

## Signed deliveries

`run.yml`'s attest job signs with GitHub artifact attestations (Sigstore,
keyless, the job's OIDC token) using
[`.github/actions/attest`](../.github/actions/attest/action.yml). It runs
`apmx audit --offline` on the receipt of record from an empty directory (no
policy or PR context changes what is signed), requires complete evidence, and
creates two attestations over the [list of changes](evidence.md#the-list-of-changes):

- the receipt bundle, predicate type
  `https://github.com/danielmeppiel/apmx/attestation/receipt-bundle/v3`
  (`{"lines": [statement, ...]}`), so the statements can be fetched by the
  list's digest. Signing it asserts nothing by itself. A key `claimed` next to
  `lines` is reserved for what the producer says and nobody verified; the gate
  ignores it. Each statement is not
  stored on its own because GitHub's attestation store refuses a SLSA
  provenance whose `buildType` it does not recognize;
- a **SLSA Verification Summary v1**, the statement the gate trusts:

```json
{"_type": "https://in-toto.io/Statement/v1",
 "subject": [{"name": "changes.jsonl", "digest": {"sha256": "b6798e53..."}},
             {"name": "app/changes.jsonl", "digest": {"sha256": "<with repository paths>"}}],
 "predicateType": "https://slsa.dev/verification_summary/v1",
 "predicate": {
   "verifier": {"id": "https://github.com/danielmeppiel/apmx/.github/workflows/run.yml@<job_workflow_sha>"},
   "timeVerified": "2026-10-21T18:52:30Z",
   "resourceUri": "git+https://github.com/acme/shop@<base commit>",
   "policy": {"uri": "apmx:factory/0bec0549...", "digest": {"sha256": "0bec0549..."}},
   "inputAttestations": [{"uri": "receipt.intoto.jsonl#1", "digest": {"sha256": "<line 1>"}}, "..."],
   "verificationResult": "PASSED",
   "verifiedLevels": []}}
```

The subject is one SHA-256, however many files there are. If the factory ran in a
directory of the repository, a second one is the same list with **repository**
paths; the gate looks that one up. `verifiedLevels` is empty on purpose: apmx claims
no SLSA level. `inputAttestations` is the standard mechanism that replaces
v1's `index.json`. Stock tooling can check the list, which is in the receipt's
`evidence/sha256/<digest>`: `gh attestation download evidence/sha256/<digest>
--repo <repo>`, then `gh attestation verify evidence/sha256/<digest> --repo <repo>
--bundle sha256:<digest>.jsonl --signer-workflow <workflow> --predicate-type
https://slsa.dev/verification_summary/v1`. To check one file, compare its SHA-256
with its line in the list.

| Summary | Identity row | With `require_signed` |
| --- | --- | --- |
| Verified from an allowed signer | `[+] signed by <workflow>@<ref> at <sha12>`; final line `VALID (authenticated: <workflow>)` | pass |
| Verified, signer pinned only by `@<ref>` or not pinned | as above, plus `[!] signer pinned by mutable ref <ref>; pin workflow_sha` | pass (a warning) |
| Verified from an allowed workflow, but not at its `workflow_sha` | `[x] signed by <workflow> at <sha12>, policy requires <sha12>`, exit 1 (`[!]` with `factories.enforcement: warn`) | same |
| Signed by an annotated tag object that could not be resolved | `[!] signer commit could not be checked against workflow_sha`, INCOMPLETE, exit 2 | same |
| None about this change (locally: `[!] unsigned`; in a PR: `[x]`, exit 1, or `Not a factory delivery` when there is no factory attestation for it at all) | `[!] unsigned: no attestation from factories.signers` | `[x]`, exit 1 |
| Could not be checked | `--offline`: `[!] signature not checked (offline)`; no `gh`: `[!] signature not checked: the GitHub CLI (gh) is not installed`; network or authentication failure: `[!] signature could not be checked` | INCOMPLETE, exit 2 |

`--format json` records the signer in `facts.identity`: `signer`, `signerRef`,
`signerSha` (the certificate's Build Signer Digest), `signerCommit`,
`requiredSignerSha`, `signerPin`, `sourceRepository`, `sourceRef` and `run`.

**Assumptions.** Verification trusts `gh attestation verify` and the Sigstore
public-good instance it uses, GitHub's OIDC issuer for workflow identity, and
the GitHub REST API to name the commit of a tag-object signer digest. A
`signers` entry trusts every version of that workflow file unless `workflow_sha`
pins its code, and every run of it that was called from the trusted branch. The summary says which workflow vouched for a structurally VALID
receipt with complete evidence; it does not make the producing agent
trustworthy. Harness and model names are what the harness reported in the
producer job (`reportedBy: producer`): as trustworthy as the harness version
`run.yml` installs.

## Receipts from CI: `run.yml` and `apmx check`

An agent runs as the runner user, so in its own job it could rewrite check
scripts or results, and it could use a job's OIDC token to sign anything. The
reusable workflow [`.github/workflows/run.yml`](../.github/workflows/run.yml)
keeps the agent away from both:

| Job | Permissions | Runs |
| --- | --- | --- |
| produce | `contents: read` | `apmx FACTORY`: the agent. Its own checks are only a fast fail; its bundle and evidence are uploaded as untrusted data. |
| check | `contents: read` | A fresh runner and the same commit, no agent: `apmx check PRODUCER_RECEIPT FACTORY` (or `--from PACKAGE_REF`). Uploads `apmx-receipt` and a code-only `apmx-delivery`. |
| attest | `id-token: write`, `attestations: write` | No checkout of the caller's code: `apmx audit --offline`, then the bundle and the verification summary. For a [checked branch](#check-a-branch) it first compares the file list with Git itself. |

```yaml
jobs:
  factory:
    uses: danielmeppiel/apmx/.github/workflows/run.yml@v0.9.1
    with:
      factory: path/to/factory
      checks-requirements: checks/requirements.txt   # optional, inside the factory
    permissions: { contents: read, id-token: write, attestations: write }
    secrets:
      agent-token: ${{ secrets.COPILOT_TOKEN }}   # seen only by the produce job
```

Every job runs apmx from the commit of `run.yml` itself, with the packages of
its lock file. Pin `run.yml` by tag or commit and you have pinned apmx, its
packages and the Copilot CLI's version (now 1.0.129), but not everything: npm
still picks Copilot's small dependency `detect-libc`. There is no version input.
For another Copilot, call a `run.yml` that names it: the version is one line in
the produce job. Newer models may need a newer `run.yml`. The agent is always
Copilot; run OpenCode on your own machine.
GitHub Enterprise Server doesn't name that commit, so `run.yml` stops there.

A job uses another job's artifact only if its SHA-256 is the one that job put
out. The exception is the producer's receipt,
which is untrusted anyway: only its output bytes are used, and checked again.

If you pass `request`, a contract must list `request-file` in its `needs`.
Otherwise the receipt wouldn't show what the checks saw, and the check job
fails.

`factory` can also be an APM package reference pinned to a tag or commit,
`owner/repo[/path]#ref`. The package runs against the caller's `workspace`
directory (default: the repository root), exactly like `apmx --from`. The
check job resolves the same reference again; the definition digest records
the package's repository, resolved commit and content, so if the reference
moved between the jobs, the receipt is withdrawn.

`apmx check PRODUCER_RECEIPT [FACTORY] [--from PACKAGE_REF]` takes only the
output bytes of each stage from the producer's bundle and `evidence/`,
matched to contracts by SHA-256, and ignores its checks, records and claims.
It runs FACTORY from this checkout with a `replay` producer that writes those
bytes instead of running an agent; the factory's own checks run on them, and a
new receipt of record is written. Its stages carry the producer's harness,
harness version and models, labelled `reportedBy: producer` and `checkedBy:
apmx check (replay)`, and the producer bundle's digest is an input. It must
have the producer's factory definition digest; otherwise it is withdrawn and
the command exits 1. A self-consistent forged producer receipt whose outputs
fail the checks is REJECTED there.

A patch that changes a [control file](#check-a-branch) gets no receipt of
record, whoever made it. A contract may name such a file in `produces`: then a
person approved it with the contract.

Checks run with `python3` from `PATH`. A factory whose checks need Python
packages names its own approved requirements file in `checks-requirements`.
`run.yml` installs it into a fresh virtual environment in the produce and
check jobs only (`--require-hashes` when the file has hashes). In the check job
the installation is contained like a check, and only the checks see that
environment. The check job requires it to be the `checks/` resource the factory definition records.

`apmx-delivery` holds exactly the delivered files at their repository paths,
plus `.apmx-deleted` (one path per line) for files the factory deleted and, if there are
any, `.apmx-executable` for new executable files, because an artifact loses the mode:
control files for the step that opens the PR, never to commit. The `deliver` job reads
both. If you open the PR yourself, delete the first and `chmod +x` the second. apmx's own CI
runs `run.yml` end to end with the hermetic protocol actor (no model calls) in
`.github/workflows/run-selftest.yml`, signs with this repository's OIDC
identity, commits the code-only delivery as a PR would, and checks it with
`apmx audit` from the attestation store alone.

### Check a branch

If the work is already on a branch, GitHub can check it there. No agent runs.
Start the workflow from the branch the work goes to, usually `main`:

```yaml
on:
  workflow_dispatch:
    inputs:
      branch: { type: string, required: true }
jobs:
  factory:
    uses: danielmeppiel/apmx/.github/workflows/run.yml@<release>
    with:
      factory: path/to/factory
      branch: ${{ inputs.branch }}
    permissions: { contents: read, id-token: write, attestations: write }
```

- **What is checked.** `run.yml` resolves the branch to one commit, once. The
  base is the commit the workflow runs on, so today's contract and checks
  apply. The branch must contain it; otherwise the run stops with `merge main
  into the branch first`. Only commits are read: a receipt or result made
  elsewhere has no effect. To check again, start a new run: a full rerun would
  keep the old base, so it stops. *Re-run failed jobs* works once the base is
  resolved.
- **The patch.** `apmx check --change DIRECTORY BASE HEAD [FACTORY]` makes it
  from Git's objects and hands it to the factory as its output. The factory
  must have one contract that produces one file, for example `produces:
  changes.diff`. The patch can hold UTF-8 text files only.
  Binary files, links, submodules, changed file modes, new executable files and
  files outside the factory's directory are refused by name.
- **Control files.** The run refuses a change to a contract, its `checks/`,
  `apm-policy.yml`, `apm.yml` and its lock file, `.mcp.json`, and anything in
  `.github/`, `.agents/`, `.claude/`, `.copilot/`, `.cursor/`, `.codex/`,
  `.opencode/` or `.vscode/`, at every level. People change those separately. A
  change to `.gitignore` is fine: the checks get every tracked file, whatever it
  says. A check that lists new files with Git needs `git add --all --force`.
- **The receipt** has the same definition digest as an ordinary run of the
  factory, so the same policy entry allows it. It claims no producer:
  `harness` is `null`, no model is named, and `checkedBy` is `apmx check
  (change)`.
- **The pull request** is the branch's own; there is no deliver job. The gate
  accepts it as long as its files are exactly the checked ones.

- **Two walls for the file list.** The check job writes the list of files and
  digests, and it also runs the code it tests, contained. So the attest job
  doesn't take its word: it fetches the two commits into a bare repository,
  reads the list from Git's objects, and signs only if both lists are the same.
  No file of the branch is written to disk or run there, so links, submodules,
  filters and `.gitattributes` have no effect. It refuses control files too, also
  in a true list. The rule is `apmx audit RECEIPT
  --change REPOSITORY BASE HEAD PREFIX`. This doesn't cover what only the check
  job can know: that the checks passed, and which factory ran them.

`.github/workflows/run-selftest-branch.yml` runs this from the push of a branch
to the gate's verdict.

### Your project keeps moving while an agent works for weeks: what a team does

Others go on merging into main. For a waiting delivery, that means:

| What happened on main | What you do | What runs again | Does the agent work again? | Did the checks see the new main? |
| --- | --- | --- | --- | --- |
| Other files changed | nothing | nothing | no | **no** |
| Other files changed, and your ruleset demands an up-to-date branch | merge main into the branch | the gate | no | **no** |
| It got some of the delivered files, with the same bytes | nothing, or merge main if your ruleset demands it | the gate, after a merge | no | **no** |
| It changed a delivered file | merge main into the branch and push, then start the check with `branch` | the check on GitHub, the signature, the gate | no, unless the merge has a conflict it should resolve | yes, as it was at that merge |

The check without an agent is for a factory whose one output is a patch
([Check a branch](#check-a-branch)). Any other factory has to run again.

**What it costs,** measured on GitHub's ubuntu-24.04 with generated files and a check
that does almost nothing. Add the time your own checks take, and the checkout of your
repository. Setting APMX up took less than 10 seconds.

| Changed files, of all files | The gate, if it accepts | The gate, if it names files | The check again, without an agent | The signature |
| --- | --- | --- | --- | --- |
| 1,000 of 9,000 | 11-13 s | 11-13 s | 21 s | 5 s |
| 1,000 of 100,000 | 13-17 s | 13-14 s | 259 s | 6 s |
| 20,000 of 100,000 | 13-16 s | 14-16 s | 213 s | 10 s |

The cases in the first table were tried at these sizes, with real signatures
([run](https://github.com/danielmeppiel/contoso-payments/actions/runs/51843995647)). The check
needed 800 MB of memory at most, the gate 125 MB. In other runs on GitHub's machines the
same check of 20,000 files took up to 440 seconds.

**What the team does:**

1. **Protect main** with *Require branches to be up to date before merging*. Without it a
   green gate only speaks about main as it was when the gate ran, and GitHub may later
   merge a change of the same file into bytes that nobody checked.
2. **Merge main into the branch, don't rebase or squash.** The signature is about a commit
   of the branch. If that is gone, an outdated delivery can only be checked again.
   *Update branch* on the pull request makes such a merge. The pull request's own merge
   button is another matter: **Squash is fine there, and so is Merge; Rebase isn't,**
   because it puts commits on main one by one that nobody checked.
3. **Merge often while the agent works,** at best once a day, so that conflicts stay
   small. A [member](member.md#the-worktree) does it when you tell it that main moved.
4. **Start the check when the work is done**, not after each commit: `gh workflow run
   factory.yml --ref main -f branch=apmx/ana`. The branch must contain main as it is at
   that moment.
5. **Deliver a large migration in several pull requests,** each with files that belong
   together, and each checked by itself. Then fewer changes on main hit one of them, and
   only that one is checked again.

**What stays open.** In the first three rows the checks ran on an older main. The gate
says on which commit, and how many other files have changed since:

```text
[+] Outputs       PR #7: 20000 changed files = delivered files at head 1e1199571cc9; before-images match base df8aa7e8803d
                  the checks ran on 161d50aee454, in the PR base's history
                  100 other files changed on the base since: the checks didn't see them together with this delivery
```

The signed files are exactly the checked ones, but somebody may have renamed a function on
main that they call. If that matters to you, merge main and start the check again, in every
case. A merge queue that repeats the checks would close the gap; the gate doesn't know its
event `merge_group` yet.

### What a check can reach

A check runs the code it tests. In `run.yml`'s check job that code would share
the runner's account, which has `sudo` and Docker, with apmx. So
[bubblewrap](https://github.com/containers/bubblewrap) contains each check:

- It can write to its own folder, to `/tmp` and to an empty `HOME`. Everything
  else is read-only. All three are gone afterwards.
- `sudo` doesn't work, Docker's socket is hidden, and only the check's own
  processes are visible. The time limit ends all of them.
- The network works as before. Files the runner's account can read stay
  readable.
- If bubblewrap can't start, the check fails.

A tool that keeps its set-up in `HOME`, such as rustup, needs its own variable
set in the `verify` command. A check that needs Docker can't run there.

Every check, on every machine, starts without the environment variables whose
names contain `TOKEN`, `SECRET`, `PASSWORD` or `KEY`, and without Git settings
given by variable (`GIT_CONFIG_COUNT` and its keys and values).

Containment can't help if the tested code is loaded *into* the check: it can
then end the check early with exit code 0. Start it as a child process and
judge its output.

### Deployment: one factory platform, many repositories

At scale, one platform repository runs approved factories against many
repositories and opens code-only pull requests there
([`examples/factory-platform`](../examples/factory-platform)). Call `run.yml`
with `target-repository` (and optionally `target-ref`, default its default
branch; `request`, the request text written into the run root):

```yaml
    with:
      factory: "acme/checkout-factory#v1.0.0"   # must be a pinned package
      target-repository: acme/shop
      request: ${{ inputs.request }}
      target-app-client-id: ${{ vars.FACTORY_APP_CLIENT_ID }}
    secrets:
      agent-token: ${{ secrets.COPILOT_TOKEN }}
      target-app-private-key: ${{ secrets.FACTORY_APP_PRIVATE_KEY }}
```

| Job | Credential | Runs |
| --- | --- | --- |
| target | App token, *Contents: read*, this repository only | Fetches the target at its base commit without persisting credentials and passes the tree (no `.git`) on as an artifact. |
| produce, check | none for the target | Run on that tree. `APMX_BASE_REPOSITORY` and `APMX_BASE_COMMIT` name the base for the provenance. |
| attest | OIDC | Unchanged: attestations are stored in the platform repository. |
| deliver | App token, *Contents* and *Pull requests: write*, this repository only | No agent and no apmx: commits the `apmx-delivery` files onto the base commit, force-pushes `target-branch` (default `apmx/run-<run id>`, never the base or default branch) and opens or updates its pull request, linking the run, the attestation and the factory definition digest. `deliver: branch` only pushes; `deliver: bundle` needs no token and only uploads the commit as the `apmx-delivered` git bundle, which every mode uploads. |

The App's private key is a secret only the target and deliver jobs reference,
and each mints its own token, so the agent's job never receives a target
credential (a GitHub App token cannot be passed between jobs, which is why
`run.yml` mints them). `target-token` is an alternative for a token you
already have, such as `GITHUB_TOKEN` when the target is the calling
repository. The deliver job refuses paths in `.git` and under
`.github/workflows/`, symbolic links, and writes through a symbolic link in
the target. Each target's gate pins the platform as the signer:

```yaml
  signers:
    - workflow: danielmeppiel/apmx/.github/workflows/run.yml
      workflow_sha: "0000000000000000000000000000000000000000"   # placeholder: set to `git rev-parse v0.9.1^{commit}`
      repo: acme/factory-platform
      ref: refs/heads/main
```

Without `target-repository`, `run.yml` behaves as before: the caller's
repository, no deliver job. `run-selftest-platform.yml` exercises the
platform model with this repository as both platform and target. It uses
`deliver: bundle` and pushes from its own job, because a `GITHUB_TOKEN` passed
to `run.yml` becomes each called job's own read-only token. Its factory package brings
its own skills. The test runs for every pull request from this repository and every push
to `main`: a stand-in for the agent, the checks, the signature and the gate, which accepts
the delivery and refuses it with a changed line.

## Dependencies: APM owns dependency trust

apmx does not reimplement dependency auditing. The provenance carries the
run's exact `apm.yml` and `apm.lock.yaml` inline (`resolvedDependencies` with
`content`, bound by digest), so this row works in a PR with no receipt file.
For an audit, apmx:

1. Checks that the retained lock has every package of the definition's
   `resolvedDependencies` (when the definition is present in `evidence/`; the
   signed summary vouches for it otherwise). More packages than those are allowed only for a
   packaged factory: the project's own, which the factory doesn't use. The row counts them,
   and `--explain dependencies` names them. All packages are audited. With zero dependencies, the row reads
   `0 APM dependencies` and nothing is launched.
2. Stages the manifest and lock in a fresh temporary project and runs the
   **bundled, pinned** APM: `apm install --frozen --only apm --target
   agent-skills --no-trust-bin --no-policy`. Scripts are disabled
   (`APM_NO_SCRIPTS=1`); no receipt code runs.
3. Confirms that the reinstall recorded the same content hashes as the
   receipt's lock. For changed local-path packages, `apm install --frozen`
   rewrites lock hashes from whatever it finds instead of failing
   ([microsoft/apm#3194](https://github.com/microsoft/apm/issues/3194)), so
   apmx compares them and then restores the retained lock bytes. Deployed file
   hashes are compared by path rather than by owning dependency, because APM
   0.33.0 can attribute a skill shared by a package and its transitive local
   dependency to either entry on replay. It also checks that every selected
   skill body matches the receipt's `bodySha256`, and that the pinned APM
   derives exactly the receipt's CycloneDX components from the retained lock.
4. Runs `apm audit --ci --no-fail-fast` against the retained lock. This covers
   hidden-Unicode content scanning, lock consistency, install-replay drift
   and, with `--policy`, one policy's rules. It runs once for each policy in force.
5. Deletes the temporary project.

**Policy decision.** apmx passes each policy in force that has APM rules (APM
reports it `found`) to its own `apm audit --ci --policy` run, because APM 0.33.0
applies only the one it is given. All runs must pass, so a repository's file can't
hide a rule of its organization. A failing rule's note names the policy. With no
such policy (none found, or only `factories:` sections) the audit runs once with
`--no-policy`. `--format json` lists them in `facts.apmAudit.policies`.

APM skips enforcement with only a warning and exits 0 when an explicit policy
cannot be loaded ([microsoft/apm#3195](https://github.com/microsoft/apm/issues/3195)).
apmx therefore requires evidence that APM enforced each policy, and reports a run
without it as `INCOMPLETE` (exit 2), never as a pass. `APM_POLICY_DISABLE` has no
effect on `apmx audit`, and no cached copy of a policy is used.

Local-path dependencies resolve on the auditor's machine at the absolute
paths recorded in the lock. When those paths do not exist there, the
dependencies are unavailable (exit 2). Remote dependencies need network and
package access with your normal APM authentication.

## What VALID does not mean

A local receipt is **unsigned**. VALID then means the receipt is internally
consistent and its files are bound by content to this factory definition,
these dependencies and these check results. Anyone who can rewrite every file
and hash can forge a self-consistent receipt; `factories.allow` limits which
definitions are accepted, and only a summary signed by an allowed CI workflow
(`require_signed` with `signers`) says who produced it. VALID is not a sandbox,
a correctness guarantee or permission to merge or deploy.

## Independent verification

`scripts/verify_evidence.py` is a thin wrapper over the same verifier
(`src/apmx/audit/verifier.py`). It loads the verifier by file path, so it
validates a receipt **without importing APMX**; see
[evidence verification](evidence.md#independent-offline-verification).
