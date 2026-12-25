---
title: run.yml and the setup and attest actions
description: Inputs, secrets, outputs, permissions, jobs and artifacts of APMX's reusable workflow, and the setup and attest actions.
---

## Call it

```yaml title=".github/workflows/factory.yml (job)"
jobs:
  run:
    uses: danielmeppiel/apmx/.github/workflows/run.yml@v0.9.0
    permissions: { contents: read, id-token: write, attestations: write }
    with:
      factory: danielmeppiel/apmx-demo-factory#v1.0.0
      request: "What the factory should build"
    secrets:
      agent-token: ${{ secrets.COPILOT_TOKEN }}
```

- The caller grants `contents: read, id-token: write, attestations: write`.
  `run.yml` itself declares top-level `permissions: {}` and grants each job
  its own subset.
- Call it by release tag or commit. APMX publishes no moving major tag.
- Every job runs APMX from the commit of `run.yml` itself, so there is no
  version input. v0.8.0 had `apmx-version`, `apmx-ref` and `harness`:
  remove them.
- Call it from your base branch. The gate refuses what was signed in a run
  started from another branch; see [`ref`](/apmx/docs/reference/policy/#keys).

A walk-through is in [run a factory in CI](/apmx/docs/run-in-ci/).

## Inputs

| Input | Type | Default | Meaning |
| --- | --- | --- | --- |
| `factory` | string | `"."` | A factory directory in the caller repository, or an APM package pinned to a tag or commit, `owner/repo[/path]#ref`, run against `workspace` like `apmx --from`. |
| `workspace` | string | `"."` | The caller directory a package factory runs against (its inputs and evidence root). Ignored for a local factory directory. |
| `model` | string | `""` | Passed to Copilot; empty means its default. Newer models may need a newer `run.yml`, because it names the Copilot CLI's version. |
| `attest` | boolean | `true` | Sign the receipt of record. Needs `id-token: write` and `attestations: write`. |
| `checks-requirements` | string | `""` | A pip requirements file inside the factory or package (for example `checks/requirements.txt`), installed into a fresh virtual environment in `produce` and `check` only. Hashes are required when the file has any. Only the checks see it. |
| `timeout-minutes` | number | `360` | The time limit of the `produce` and of the `check` job, each. The other jobs have a fixed limit of 60 minutes. |
| `hermetic-actor` | boolean | `false` | APMX's own CI only: replace the agent CLI with a hermetic fixture (no model). |
| `request` | string | `""` | Text written to `request-file` in the run root before the factory runs (in `produce` and `check`). Untrusted prompt input. A contract must list `request-file` in its `needs`, or the `check` job fails. |
| `request-file` | string | `request.md` | The path inside the run root for `request`. |
| `branch` | string | `""` | A branch of the caller repository that already holds the work. No agent runs: its commits are checked and signed. See [check a branch](#check-a-branch). Not with `target-repository`. |
| `target-repository` | string | `""` | Platform mode: the `owner/name` the factory runs against and delivers to. `factory` must then be a pinned package. Empty: the caller repository, and no `deliver` job. |
| `target-ref` | string | `""` | The branch, tag or commit of the target to build on. Empty: its default branch. |
| `target-branch` | string | `""` | The branch `deliver` force-pushes; never the base or default branch. Empty: `apmx/run-<run id>`. |
| `deliver` | string | `pull-request` | `pull-request` (push and open or update a PR), `branch` (push only), or `bundle` (no push, no token). Every mode uploads the `apmx-delivered` bundle. |
| `target-app-client-id` | string | `""` | A GitHub App client ID. The `target` and `deliver` jobs mint their own installation tokens, scoped to the one target repository. |

## Secrets

All optional.

| Secret | Used by | Meaning |
| --- | --- | --- |
| `agent-token` | `produce` only | The agent CLI token, exported as `COPILOT_GITHUB_TOKEN`. |
| `target-app-private-key` | `target`, `deliver` | The GitHub App's private key. |
| `target-token` | `target`, `deliver` | A token for the target, instead of the App. |

## Outputs

| Output | Value |
| --- | --- |
| `definition-sha256` | the factory definition digest |
| `receipt-sha256` | the receipt of record's digest |
| `attestation-url` | the signed verification summary; empty when `attest` is off |
| `base-commit` | the commit the factory built on |
| `delivered-commit` | the delivered commit |
| `pull-request-url` | the pull request |

## Jobs

The core is three isolated jobs: the agent works (`produce`), checks verify
(`check`), a trusted signer signs (`attest`). All jobs run on
`ubuntu-24.04`, each on a fresh runner.

| Job | Needs | Permissions | Timeout (min) | Agent | Credentials it sees | What it does |
| --- | --- | --- | --- | --- | --- | --- |
| `target` | - | `contents: read` | 10 | no | a read-only App token for the target (or `target-token`, or `github.token`) | Validates `owner/name`. In platform mode, checks out the target at `target-ref` without persisting credentials and uploads its tree (no `.git`) as `apmx-target`. With `branch`, resolves it to one commit, which must contain the commit the workflow runs on. Outputs the repository and commit. |
| `produce` | `target` | `contents: read` | 60 | **yes** | `agent-token` only | Skipped with `branch`. Checks out the caller (or unpacks the target tree), installs APMX and the Copilot CLI, version 1.0.129. Stages the factory outside Git, writes `request`, installs check requirements, runs `apmx` with `--on copilot --allow-host-access --allow-unproven-inputs`, and uploads its receipt as `apmx-producer-receipt`. Its checks are only a fast fail; its receipt is untrusted. |
| `check` | `target`, `produce` | `contents: read` | 30 | no | none | On a fresh runner and the same commit, stages the factory again from the caller or target, downloads `apmx-producer-receipt` and runs [`apmx check`](/apmx/docs/reference/check/), or makes the patch from the branch's commits with `--change`. [Contains each check](#what-a-check-can-reach). Verifies the installed check requirements match the definition. Packages `apmx-receipt` and `apmx-delivery`. |
| `attest` | `check`; only if `attest` | `contents: read`, `id-token: write`, `attestations: write` | 15 | no | OIDC | No caller checkout. Installs APMX, downloads `apmx-receipt` and runs the [attest action](#attest-action). With `branch`, it first reads the list of files from Git itself and signs only if both lists are the same and hold no control file. This is the trusted signer. |
| `deliver` | `target`, `check`, `attest`; only with `target-repository`, after `check` succeeded and `attest` succeeded or was off | `contents: read` | 15 | no | an App token with contents and pull-requests write (or `target-token`) | Commits the delivery onto the base commit (Git with no hooks, filters or global config). Refuses `.git`, `.github/workflows/` and symlinks; never pushes the base or default branch. Force-pushes `target-branch`, opens or updates the PR per `deliver`, and uploads `apmx-delivered`. |

`deliver` runs no candidate code. A job uses another job's artifact only if its
SHA-256 is the one that job put out; the producer's receipt is untrusted anyway.

## Check a branch

If the work is already on a branch, start the workflow from the branch it goes
to, usually `main`:

```yaml title=".github/workflows/check-branch.yml"
on:
  workflow_dispatch:
    inputs:
      branch: { type: string, required: true }
permissions: {}
jobs:
  factory:
    uses: danielmeppiel/apmx/.github/workflows/run.yml@v0.9.0
    permissions: { contents: read, id-token: write, attestations: write }
    with:
      factory: path/to/factory
      branch: ${{ inputs.branch }}
```

The factory needs one contract that produces one file, the patch. The branch
must contain the newest commit of the branch you start from. Text files only. The gate then accepts the branch's own pull request. To
check again, start a new run. All rules:
[Check a branch](https://github.com/danielmeppiel/apmx/blob/main/docs/audit.md#check-a-branch).

A change to a contract, its checks, `apm-policy.yml`, `.github/` or agent and
editor settings gets no receipt of record, with or without `branch`.

## What a check can reach

In the `check` job, bubblewrap contains each check. It can write only to its own
folder, `/tmp` and an empty `HOME`, and has no `sudo`, no Docker and no view of
other processes. The network works, and files the runner can read stay
readable. On every machine, checks start without variables whose names contain
`TOKEN`, `SECRET`, `PASSWORD` or `KEY`. Details:
[What a check can reach](https://github.com/danielmeppiel/apmx/blob/main/docs/audit.md#what-a-check-can-reach).

## Artifacts

| Artifact | Contents | Retention |
| --- | --- | --- |
| `apmx-target` | the target tree, without `.git` (platform mode) | 1 day |
| `apmx-producer-receipt` | the agent job's receipt and evidence; untrusted | 7 days |
| `apmx-receipt` | the receipt of record, with `evidence/` and `outputs/` | default |
| `apmx-delivery` | the delivered files at their repository paths, plus `.apmx-deleted` and, for new executable files, `.apmx-executable` | default |
| `apmx-delivered` | the delivered commit as a git bundle | default |

## Delivery modes

| `deliver` | Push | Pull request | Write token |
| --- | --- | --- | --- |
| `pull-request` | yes | opened or updated | needed |
| `branch` | yes | no | needed |
| `bundle` | no | no | not needed |

GitHub rebinds a passed `GITHUB_TOKEN` to each called job's own read-only
token, and pull requests opened with `GITHUB_TOKEN` do not trigger other
workflows. Without a GitHub App or another write token, use `bundle` and push
the bundle from a job of your own.

## setup action

`danielmeppiel/apmx/.github/actions/setup@v0.9.0` installs the native APMX
release on a runner.

| Input | Default | Meaning |
| --- | --- | --- |
| `version` | `"0.9.0"` | The release to install. |
| `sha256` | `""` | Optional: the expected archive digest for this runner's target. |
| `token` | `${{ github.token }}` | Used only to avoid rate limits. |

Outputs: `path`, `sha256`, `version`.

It downloads `apmx-<version>-<target>.tar.gz` (or `.zip`), its `.sha256` file
and `release-manifest.json`. The archive must match both, and the `sha256`
input when given. It extracts to the tool cache and adds APMX to `PATH`; it
does not use pip.

Targets: `linux-x86_64`, `linux-arm64`, `macos-x86_64`, `macos-arm64`,
`windows-x86_64`. Published v0.9.0 digests:

| Archive | SHA-256 |
| --- | --- |
| `apmx-0.9.0-linux-x86_64.tar.gz` | `36ab025d8607af08282a4478e1968b495529eb1ccd7d4ecde5572d90b1e162a3` |
| `apmx-0.9.0-macos-arm64.tar.gz` | `1e62ccd6977f2d00e7473b53b2a80207bf83d619435da6a88425dc560272dd68` |

## attest action

`.github/actions/attest` is what the `attest` job runs. Callers do not
reference it directly.

| Input | Default | Meaning |
| --- | --- | --- |
| `receipt` | required | Path to `receipt.intoto.jsonl`, with `evidence/` beside it. |
| `prefix` | `""` | The repository directory of the delivered files. |
| `repository`, `base`, `head` | `""` | A Git repository and two commits. Then only a receipt that lists exactly the files that differ between them is signed. |
| `github-token` | `${{ github.token }}` | |

Outputs: `definition-sha256`, `attestation-id`, `attestation-url` (of the
verification summary).

It refuses to sign unless:

1. the bundle has canonical **unsigned** lines and no verification summary
   yet;
2. `apmx audit <bundle> --offline --format json`, run from an empty temporary
   directory with `GITHUB_ACTIONS` and `GITHUB_EVENT_*` removed, exits 0 with
   `result: valid`, so no repository policy or PR context influences what is
   signed;
3. `facts.evidence` is `complete`;
4. the audited line digests equal the bundle's.

It then prints
`[+] receipt is VALID with complete evidence; signing a PASSED verification summary of N file(s) for definition <12>..`
and creates two GitHub artifact attestations (Sigstore keyless, with the
job's GitHub OIDC identity), both about the one SHA-256 of the list of
changes, also with repository paths:

| Attestation | Predicate type | Predicate |
| --- | --- | --- |
| receipt bundle | `https://github.com/danielmeppiel/apmx/attestation/receipt-bundle/v3` | `{"lines": [...]}`: the receipt's statements, in line order. It lets `apmx audit` fetch them by the list's digest; signing it asserts nothing by itself. |
| verification summary | `https://slsa.dev/verification_summary/v1` | `verifier.id` (the workflow at its commit, from the OIDC token), `timeVerified`, `resourceUri` (the base repository at the base commit), `policy` (the definition digest), `inputAttestations` (every receipt line by digest), `verificationResult: "PASSED"`, `verifiedLevels: []`. |

The statements travel inside the bundle predicate because GitHub's store
refuses a SLSA provenance with an unknown `buildType`.

## Limits

- **The signing-time audit is offline and applies no policy.** At signing,
  dependencies are not re-audited (`not audited (offline)` is VALID) and no
  `factories` rule applies. The trusted signer audits offline; your gate
  re-audits dependencies online and applies your policy.
- **The agent is always Copilot,** in the version that `run.yml` names (1.0.129).
  For another version, call a `run.yml` that names it. Run OpenCode on your own
  machine.
- **The model token is visible to `produce`**, the agent's job.
- **The `check` job runs your checks on agent-written bytes.** Each check is
  [contained](#what-a-check-can-reach), and the job has no write token and no
  signing identity. Code loaded into a check can still end it early with exit 0.

`run.yml` installs APMX with `.github/actions/setup-from-source`, from its own
commit. Callers do not reference it.
