---
title: "Policy: the factories section of apm-policy.yml"
description: The keys APMX reads from apm-policy.yml, their validation and defaults, which policies apply, how they merge, and offline behavior.
---

## Where it lives

APMX has no policy file of its own. It reads APM's `apm-policy.yml` and owns
exactly one top-level key, `factories`. Of APM's keys it reads only
top-level `enforcement` (only `off` matters) and `extends`.

APM 0.33.0 warns `Unknown top-level policy key: 'factories'`. That is
expected.

## Keys

All keys sit under `factories:`.

| Key | Type | Default when absent | Validation | Meaning |
| --- | --- | --- | --- | --- |
| `allow` | list of non-empty strings | no opinion: any definition passes the Factory row | Each entry is `<package pattern>[@sha256:<64 lowercase hex>]`. A pattern with `sha256:` anywhere else is rejected. | Only `name@sha256:<definition digest>` entries allow anything; the name is a label. Unpinned patterns such as `acme/*` allow nothing. `[]` allows none. |
| `require_signed` | boolean | `false` | Must be `true` or `false`. | Unsigned or unverifiable deliveries fail Identity (exit 1), or are INCOMPLETE when the signature cannot be checked. |
| `signers` | list of mappings | no opinion | Each item has `workflow` (required), and optionally `repo`, `ref` and `workflow_sha`; no other keys. `workflow` is `[host/]owner/repo/.github/workflows/<file>.yml` or `.yaml`, optionally `@<ref>`. `repo` is `owner/repo`. `ref` is a full ref, such as `refs/heads/main`. `workflow_sha` is 40 hex characters. `workflow: x.yml@<40 hex>` means the same as `workflow_sha`, and both must agree. | The workflows allowed to sign. `repo` is where the factory ran and its attestations are stored (default: the repository being audited). `ref` (since v0.9.0) is the branch or tag there that must have called the workflow. In a pull request of `repo` itself it defaults to the base branch; for another repository there is no default, and nothing is accepted without it. `@<ref>` pins the certificate's ref, which can move. `workflow_sha` pins the signer's commit; the annotated tag object's SHA is also accepted. |
| `revoked` | list of mappings | none | Each item has exactly `purl` (`pkg:...`) and `bodySha256` (64 lowercase hex). | A skill is revoked only when both match exactly. |
| `enforcement` | `block` or `warn` | `block` | Other values are rejected. | `warn` turns Factory, Revocation and Identity violations from `[x]` into `[!]`, for a staged rollout. APM's own top-level `enforcement: warn` does not affect it. |

Any validation error makes the whole policy unloadable: the audit is
INCOMPLETE (exit 2), never a pass.

## Example

```yaml title="apm-policy.yml"
# apm-policy.yml at the root of the repository that receives factory PRs
factories:
  allow:
    # Definition digest of the factory you reviewed (shown by `apmx audit` Factory row / facts.definitionSha256).
    - "danielmeppiel/apmx-demo-factory#v1.0.0@sha256:0bec0549b9af1e093c5204610163203ca6a58ea7602ad1021cdd381c042b039e"
  require_signed: true
  signers:
    - workflow: danielmeppiel/apmx/.github/workflows/run.yml@refs/tags/v0.9.0   # optional @ref
      workflow_sha: "0000000000000000000000000000000000000000"   # placeholder: set to `git rev-parse v0.9.0^{commit}`
      repo: acme/factories            # repository where run.yml ran (attestations stored there)
      ref: refs/heads/main            # the branch there that may call it (since v0.9.0)
  revoked: []
  enforcement: block
```

The repository's examples (`examples/accept-factory-prs/apm-policy.yml`,
`examples/factory-platform/apm-policy.yml`) ship an all-zero `allow` digest
as a placeholder. Replace it with your factory's definition digest: with the
placeholder, every delivery fails the Factory row.

## Top-level enforcement: off

APM's top-level `enforcement: off` disables every `factories` rule, but only if
every policy in force that has a `factories` section or sets `enforcement` says
`off`:

- Policy: `[i] <label>   factories off`, with the note
  `top-level enforcement: off disables factories rules`.
- Revocation: `[i] not evaluated (top-level enforcement: off)`.
- Identity: treated as if there were no policy.

A policy with no `factories` section shows
`[+] Policy  <label>   no factories section` and
`[i] Revocation  policy has no factories section`.

## Which policies apply

All of these, together. None can loosen another.

1. **The organization's.** Always looked up in the organization's
   `.github-private`, `.github`, `.apm` and `_apm` repositories; the first that has
   an `apm-policy.yml` counts. The organization is the owner of the `origin` remote
   or, in a pull request, of the **base** repository named by GitHub's event.
2. **`--policy SOURCE`**, if given: a file relative to the current directory,
   `owner/repo`, `github.com/owner/repo` or an `https://` URL. The prefixes
   `file:`, `url:`, `org:` and `repo:` are accepted and stripped. A named policy
   must load. `--policy org` requires that some organization policy was found,
   private or public.
3. **The repository's `apm-policy.yml`** at the top of the Git checkout. In a pull
   request it is read from the **PR base commit** only, never from the PR.

The Policy row names them, with the commit of those read from a repository:
`[+] Policy  acme/.github@1a2b3c4d5e6f (organization) + apm-policy.yml (repository)   factories enforcement block`.
The same policy, reached twice, counts once. `APM_POLICY_DISABLE`, APM's policy
cache and Git's `url.insteadOf` don't change which policies apply to a GitHub
pull request.

| Who | Can | Can't |
| --- | --- | --- |
| Organization's policy owner | set the rules for all repositories | |
| Repository's maintainer | make them stricter in `apm-policy.yml` | loosen, replace or switch them off there |
| Owner of the gate's workflow | add a policy with `--policy`, choose the token, or remove the gate | loosen them with an `apmx audit` option |
| Pull request's author | nothing | change any policy or the organization. For the gate itself, see [what holds against someone who can push](https://github.com/danielmeppiel/apmx/blob/main/docs/audit.md#a-pr-cannot-rewrite-its-own-gate). |

Whoever can edit the gate's workflow can also remove it. An organization
[requires the workflow with a ruleset](/apmx/docs/run-in-ci/#one-factory-many-repositories)
to keep that in its own hands.

## When the organization's policy can't be seen

GitHub answers 404 both for a repository that doesn't exist and for one the token
may not see, and a workflow's own token sees no other private repository.

| Answer | Result |
| --- | --- |
| 404 from every candidate | `[!] Policy`, with the note that a private policy would look the same; the last line says `organization policy not seen`. The audit goes on: an organization without a policy must work. |
| 404 from `.github-private`, and a public policy in `.github` | The public one applies, with `[!] Policy`: a private, maybe stricter one would look the same. Also when there is no private one. |
| 401, 403, 429, a server or network error, a redirect, a malformed file | INCOMPLETE, exit 2. |
| A policy named by `--policy` or `extends` isn't there | INCOMPLETE, exit 2. |

**If there is a private policy, any public one must extend it:**
`extends: acme/.github-private` in `acme/.github/apm-policy.yml`. A gate that can't
read the private policy is then INCOMPLETE. Or name the exact repository in a
workflow the organization owns: `apmx audit --policy acme/.github-private`.
`--policy org` isn't enough, because a public policy satisfies it. Either way each
gate needs a token with *Contents: read* on the private repository.

A `--policy` file inside a pull request's checkout is refused, so the audit is
INCOMPLETE:

```text title="apmx audit --policy apm-policy.yml in a PR (v0.8.0, trimmed to the row)"
[!] Policy        apm-policy.yml (--policy) could not be loaded: in a pull request, --policy must not name a file in the checkout: that is the PR's own copy
                  A policy that cannot be loaded is never treated as a pass.
```

## extends

`extends:` chains are followed, up to 5 levels, with no cycles
(`extends: org` is allowed and adds nothing: the organization's policy applies
anyway). All policies in force, and what they extend, merge so that each can only
tighten:

| Key | Merged |
| --- | --- |
| `allow` | intersection of the policies that set it |
| `signers` | intersection of the policies that set it; one may pin a signer another lists unpinned, never unpin one. `ref` must be the same. If nothing is left, every delivery is refused. |
| `require_signed` | true if any policy says true |
| `revoked` | union |
| `enforcement` | `warn` only if every policy with a `factories` section says `warn` |

## Remote policies

- `owner/repo` is read through the GitHub contents API, with the first token
  set of `GITHUB_APM_PAT`, `GITHUB_TOKEN`, `GH_TOKEN`, else the login APM finds in
  `gh` or Git's credential helper.
- `https://` URLs are fetched directly, up to 1 MiB.
- Any other host makes the policy unloadable.

Both forms were verified against `danielmeppiel/apmx-demo-shop`:
`--policy danielmeppiel/apmx-demo-shop` and
`--policy https://raw.githubusercontent.com/danielmeppiel/apmx-demo-shop/main/apm-policy.yml`.

## Offline

With `--offline`:

- Local files are read directly, without APM. An `extends` is not followed; the
  Policy row warns.
- The organization's policy can't be read:
  `[!] Policy  organization policy not checked (offline)`. A local audit can still
  be VALID; in a pull request the audit is INCOMPLETE.
- A remote `--policy` is a usage error (exit 2):
  `--offline can only read a local --policy file; org, owner/repo and URLs need the network.`

## APM's own rules

APM's keys are enforced by APM, inside the audit's Dependencies row. apmx runs
`apm audit --ci --policy <source>` once for each policy in force that has APM
rules, and all must pass. A policy with only a `factories` section has none (APM
0.33.0 reports it as `empty`). If no policy has any, `apm audit` runs once with
`--no-policy`. JSON lists the policies in `facts.apmAudit.policies`.

:::note[Since v0.8.0]
That audit row is named Dependencies. In v0.7.1 it is named Ingredients.
:::

## What each key protects

- `allow`: a weakened check or contract changes the definition digest, which
  is then not on the list.
- `require_signed` with `signers`: a hand-written or forged receipt has no
  summary from your signer. Audited online; offline it is INCOMPLETE.
- `workflow_sha`: a moved tag cannot change which `run.yml` code signs. A
  signer without `workflow_sha` trusts every version of that workflow file.
- `ref`: a run started from another branch cannot sign for this repository.
  Whoever can push to the named branch can have anything signed, so protect it.
- `revoked`: a skill found to be bad stops counting, by exact content.

The full picture is in the [trust model](/apmx/docs/trust-model/#what-it-stops-and-under-which-policy).
