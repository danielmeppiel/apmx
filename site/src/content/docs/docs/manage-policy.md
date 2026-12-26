---
title: Approve, upgrade and revoke factories
description: "Day-two policy tasks: approve a factory by its definition digest, roll out in warn mode, re-pin the trusted signer, and revoke a skill."
---

Your `apm-policy.yml` decides which factories and which signer count: the
organization's always applies, and a repository's own can only make it stricter.
Each section below is one task on its `factories` section. Every key is
in the [policy reference](/apmx/docs/reference/policy/).

## Find the definition digest

A factory is approved by its **definition digest**: one SHA-256 over its
contracts, checks, checker files, budgets, skills and the packages that it uses. APMX also calls it the **fingerprint**. Before a run, `--plan` prints it:
see [Approve a factory before its first run](#approve-a-factory-before-its-first-run).
After a run, get the full value from any of:

- `apmx audit --explain factory` (the `definition` line);
- `apmx audit --format json`, key `facts.definitionSha256`;
- the `definition-sha256` output of `run.yml`.

The Factory row of `apmx audit` shows its first 12 characters. After v0.9.1, every
factory has a new digest once, because APMX's own limits and the project's other packages
are no longer part of it.
So outputs of older versions on this page show another number than the examples:

```text title="apmx audit receipt.intoto.jsonl --explain factory (v0.7.1)"
Factory
  definition   sha256:0bec0549b9af1e093c5204610163203ca6a58ea7602ad1021cdd381c042b039e
  package      danielmeppiel/apmx-demo-factory#v1.0.0
  commit       e8e9c5a7b1f11c668860a22d98022591d77cea97
  builder      https://github.com/danielmeppiel/apmx  apm 0.33.0 apmx 0.6.0
  invocation   20261021T184925Z-67361d3ba1d4  2026-10-21T18:49:25.641658+00:00 .. 2026-10-21T18:53:09.817427+00:00
  base         (local)  gitTree dabee76cced986f1784ea768c67307956faa2900
  input        request.md  sha256:1808ed8ffe32..
  (definition bytes not present: evidence/ was not shipped)
```

## Approve a factory

Add `<package>@sha256:<definition digest>` to `factories.allow`:

```yaml title="apm-policy.yml"
factories:
  allow:
    - danielmeppiel/apmx-demo-factory@sha256:77a71a565eaabccb84d1158270a200191c518010f1ca0e5cde70ac7706ca41b5
```

The name before `@sha256:` is a label shown in the Factory row; only the
digest is compared. An unpinned pattern such as `danielmeppiel/*` allows
nothing, and the row says so:

```text title="Factory row, allow: [danielmeppiel/*] (v0.7.1 and v0.8.0, trimmed to the row)"
[x] Factory       definition sha256:0bec0549b9af.. is not on factories.allow
                  policy: policies/allow-unpinned.yml (--policy); 0 pinned definition(s)
                  1 unpinned package pattern(s) allow nothing yet: receipts do not record their factory package; pin <package>@sha256:<definition digest>
                  definition sha256:0bec0549b9af..  danielmeppiel/apmx-demo-factory#v1.0.0  5 contracts, 9 checks
```

Without an `allow` key, any definition passes the Factory row. `allow: []`
allows none.

## Approve a factory before its first run

*Since v0.9.1.* Read the factory first: its contracts, its checks, its `apm.yml`, and
the skills and instructions that it imports, at the commits named there. They steer
the agent, too. Then let `--plan` print the fingerprint. No agent and no check runs. The Copilot CLI
must be installed, but it isn't started.

1. Make an empty folder outside every Git clone: APMX refuses to work in a clone
   that has a remote. Create the files that the contracts list in `needs`. They can
   be empty, because only their names count.
2. Name the package with its **full commit**:

   ```sh
   mkdir review && cd review && touch request.md
   apmx --from danielmeppiel/apmx-demo-factory#e8e9c5a7b1f11c668860a22d98022591d77cea97 --plan
   ```

   APM fetches the package and what it depends on into a temporary folder, and
   deletes it afterwards.
3. The fingerprint is the **last line**. The lines above it say whether the number
   holds everywhere or whether this project decides it, too, and which packages are in it
   and which are not. Unusual characters in names are escaped:
   `\x20` is a space.
4. Add the number to `factories.allow`, as above.

If the factory is a folder in your repository, take it out of Git, so that no
leftover file gets in. `run.yml` runs the same files. Start in the top folder of your
clone, and put the copy **outside** every clone:

```sh
mkdir ../review && git archive COMMIT path/to/factory | tar -x -C ../review
apmx ../review/path/to/factory --plan
```

### One number for many projects?

| Factory | What the project adds | Holds for |
| --- | --- | --- |
| A package | nothing | every project that doesn't replace one of the packages below |
| A package, in a project that brings a package the factory uses | that package, in the version that the project gets | every project with the same version of it |
| A folder | its contracts, **every** file under `checks/`, and its APM lock if a contract has `imports` | exactly these files |

**What a packaged factory uses** is the package itself, each package that fulfils one of
its `imports`, and everything that these need in turn, whether a contract imports it or
not. APMX reads that from the `apm.yml` of each installed package, not from the lock, which
names only one parent. The project's other packages are left out. The preview names them,
and the receipt lists them. If APMX can't tell whether the factory uses a package, that
package stays in, and the preview says why.

**A changed check changes the number,** whichever way it comes: its name or command in the
contract, a file under the factory's `checks/`, or a script of a skill, also when the
project brings another version of it. A project replaces a package if it directly depends
on one that has the name in the factory's `imports`. It also does if it gets another
version of one that the factory names by a branch: because it depends on it, directly or
through another package, or because its lock pins it. If the factory names a full commit, APM refuses a project that
names another commit of it. To see the number of a project that brings one of these
packages, run the preview in a copy of that project.

**What is not in it:** the content of the files in `needs`, all other files of the project,
the tools on the machine and what a check loads from the network. The project's `apm.yml`
and lock are such files, too. If a check runs or reads a script outside `checks/`, a change
to that script doesn't change the number, so [keep everything that a check relies on under
`checks/`](/apmx/docs/agent-contracts/#checks-are-your-own-commands). For a factory in a folder, the number doesn't show either whether a file under
`checks/` is executable, because Windows doesn't know that. So start scripts with their
interpreter, such as `sh checks/strict.sh`, and don't let a check depend on that bit.

**The number doesn't approve the project's own instructions,** such as `AGENTS.md`, nor
files that the project's packages put into it. An agent can read them like any other file
of the project. An ordinary run starts Copilot without them, but a
[member](https://github.com/danielmeppiel/apmx/blob/main/docs/member.md) may load them: it
works in the whole worktree.

**A `checks/` folder of the project** can't mix with a package's. If it holds anything, also
an unrelated file, APMX refuses the preview and the run (exit 22). An empty one is fine.

The same factory has another number as a folder than as a package, because the
package's commit is part of it. Another APMX can count differently. Preview with the
version that your `run.yml` has.

### No number?

The preview prints none if a later run could have another one:

- The package is named by a tag, a branch or nothing. Name its full commit.
- The package names something it depends on that way. Ask its author to name the full
  commit, or lock it in your project.
- A package comes from a registry. Registry packages have no number yet.
- A package comes from a local folder, which has no commit.
- The folder has an APM lock, but no contract imports anything. A run would write no
  receipt.

A run compares, too: if the finished work has another fingerprint than the run had at
its start, it gets no receipt (exit 23).

## Roll out without blocking

Start with `factories.enforcement: warn`. Factory, Revocation and Identity
violations then print `[!]` and the verdict stays VALID, so you see what
would fail before it blocks:

```yaml title="apm-policy.yml"
factories:
  enforcement: warn
  allow:
    - acme/other-factory@sha256:1111111111111111111111111111111111111111111111111111111111111111
```

```text title="Factory row and verdict with enforcement: warn (v0.7.1 and v0.8.0, trimmed)"
[!] Factory       definition sha256:0bec0549b9af.. is not on factories.allow
                  policy: policies/allow-miss-warn.yml (--policy); 1 pinned definition(s)
                  definition sha256:0bec0549b9af..  danielmeppiel/apmx-demo-factory#v1.0.0  5 contracts, 9 checks
...
[+] VALID   (content-bound; not authenticated)
```

When the rows look right, remove the key or set `enforcement: block` (the
default).

## Upgrade a factory

Any change to contracts, checks, checker files, skill pins, budgets
or dependencies gives a new definition digest. Harness, model, the package
name and a project's unrelated APM packages do not
([details](#one-number-for-many-projects)).

1. Review the new factory version.
2. Add its digest to `factories.allow`, next to the old one.
3. Remove the old digest once nothing you still accept was built with it.

## Upgrade the trusted signer

The signer entry pins APMX's `run.yml` by commit:

```yaml title="apm-policy.yml"
factories:
  signers:
    - workflow: danielmeppiel/apmx/.github/workflows/run.yml
      workflow_sha: "0000000000000000000000000000000000000000"   # placeholder: set to `git rev-parse v0.9.1^{commit}`
      repo: acme/factories   # where the factory ran: its attestations are stored there
      ref: refs/heads/main   # the branch there that may call run.yml (needs apmx 0.9.0)
```

When your factories move to a new APMX release:

1. Review the new `run.yml`.
2. In a clone of `danielmeppiel/apmx`, run `git rev-parse <tag>^{commit}` and
   put the result in `workflow_sha`. The annotated tag object's SHA is also
   accepted.
3. Coming from v0.9.1 or earlier, the old and the new release can't deliver side by
   side: the signatures have a new format, and neither gate finds the other's. So move
   the gate's `setup` action, `run.yml` and the policy together. In the policy, the new
   signer entry and each factory's new digest replace the old ones;
   [`--plan` of the new version prints the digest](#approve-a-factory-before-its-first-run).
   A signer in another repository also needs `ref`, which v0.8.0 and earlier didn't have.
   The steps, and what to do with open deliveries:
   [Moving from v0.9.1 or earlier](https://github.com/danielmeppiel/apmx/blob/main/docs/audit.md#moving-from-v091-or-earlier).
4. Later releases that share the new signature format can deliver side by side. While
   both do, list two signer entries, one per commit, and remove the old one when its
   deliveries are merged.

A delivery signed at another commit fails Identity with
`signed by <workflow> at <commit>, policy requires <workflow_sha>`. A signer
without `workflow_sha` trusts every version of that workflow file: Identity still
passes, with the note `signer not pinned (any ref); pin workflow_sha` (or
`signer pinned by mutable ref <ref>; pin workflow_sha` when the entry ends in
`@<ref>`).

## Revoke a skill

To stop accepting deliveries built with a specific skill, add its exact
`purl` and `bodySha256` to `factories.revoked`. Both must match.

Find the `purl` with `apmx audit --explain dependencies`, on the
`capability` line. `bodySha256` is the SHA-256 of the skill's `SKILL.md`; the
explain line shows its first 12 hex digits.

```text title="apmx audit receipt.intoto.jsonl --explain dependencies (v0.8.0)"
Dependencies
  capability   python-testing-patterns  pkg:generic/agents@46891e7e60da0e52baf1050b7b6391b64e84c6d9  body sha256:a1020718f316..
  component    wshobson/agents  pkg:generic/agents@46891e7e60da0e52baf1050b7b6391b64e84c6d9
  component    danielmeppiel/apmx-demo-factory  pkg:generic/apmx-demo-factory@e8e9c5a7b1f11c668860a22d98022591d77cea97
  retained     apm.lock.yaml  sha256:2aa9ff56bb6d..
  retained     apm.yml  sha256:5c70a5edec95..
  retained     imports-apm.yml  sha256:b37d01c6ae86..
```

:::note[Since v0.8.0]
The topic is `dependencies`. In v0.7.1 it is `apmx audit --explain ingredients`
and the section is headed `Ingredients`; each version rejects the other
spelling.
:::

```yaml title="apm-policy.yml"
factories:
  revoked:
    - purl: pkg:generic/agents@46891e7e60da0e52baf1050b7b6391b64e84c6d9
      bodySha256: a1020718f31629c2a5b20731cad1804dbb81b18800495c5cebdf16e6cac9c175
```

```text title="Revocation row with that policy (v0.7.1 and v0.8.0, trimmed to the row)"
[x] Revocation    capability python-testing-patterns is revoked (factories.revoked)
                  purl=pkg:generic/agents@46891e7e60da0e52baf1050b7b6391b64e84c6d9  bodySha256=a1020718f31629c2a5b20731cad1804dbb81b18800495c5cebdf16e6cac9c175
```

Then fix the pin in the factory's `apm.yml`, run it again, and approve the
new definition digest.

## Set one policy for an organization

Put `apm-policy.yml` in your organization's `.github` repository (or
`.github-private`, `.apm` or `_apm`; the first that has one counts). It applies
to every repository of the organization. Repositories need no file and no
`extends`. A repository's own `apm-policy.yml` can only make it stricter:

| Key | With several policies |
| --- | --- |
| `allow` | only what every policy that sets it allows |
| `signers` | only what every policy that sets it allows; a repository may pin a signer the organization lists unpinned, never unpin one |
| `require_signed` | true if any policy says true |
| `revoked` | all entries of all policies |
| `enforcement` | `warn` only if every policy with a `factories` section says `warn` |

The Policy row names every policy in force. `--policy` adds one more; it never
replaces another.

**Is your policy private?** A workflow's own token can't see it, and GitHub then
answers "not found", as if there were none. The policy in your public `.github`
repository must extend the private one, so that a gate that can't read it doesn't
pass. One line is enough:

```yaml title="acme/.github/apm-policy.yml (public)"
extends: acme/.github-private
```

Then give each gate a token with *Contents: read* on `.github-private`. If you
own the gate's workflow, you can instead name the repository there:
`apmx audit --policy acme/.github-private`. See
[when the policy can't be seen](/apmx/docs/reference/policy/#when-the-organizations-policy-cant-be-seen).

## Test a policy before you commit it

Audit a receipt against the file you are editing:

```sh
apmx audit path/to/receipt.intoto.jsonl --policy ./apm-policy.yml
```

The organization's policy applies here too, so a rule you loosen in your file has
no effect while the organization sets it.

A mistake fails closed. A misspelled key makes the whole policy unloadable,
and the audit is INCOMPLETE (exit 2), never a pass:

```text title="Policy row with factories.require_sigend (v0.7.1 and v0.8.0, trimmed to the row)"
[!] Policy        policies/typo.yml (--policy) could not be loaded: policies/typo.yml (--policy): unknown key factories.require_sigend (expected allow, require_signed, signers, revoked, enforcement)
                  A policy that cannot be loaded is never treated as a pass.
```

Next: what each key protects, in the
[trust model](/apmx/docs/trust-model/#what-it-stops-and-under-which-policy).
