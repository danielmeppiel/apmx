# Source origin and standalone migration

This project derives from the MIT-licensed Microsoft APM implementation at
commit `0bad35f56a66a736d44975834d4ad4faafe72795`, canonical branch
`danielmeppiel-apmx-entrypoint-plan`. The original repository and branch are
read-only migration sources. Their full history is preserved separately in the
private `danielmeppiel/apm-apmx-backup` repository and immutable
`apmx-canonical-2026-09-12` pin.

APMX-specific additions are copyright (c) 2026 Daniel Meppiel and licensed under
Apache-2.0; see [LICENSE](../LICENSE). Retained Microsoft APM source remains
MIT-licensed, with Microsoft's original copyright and full MIT terms preserved
in [NOTICE](../NOTICE). The source distribution's SPDX expression is
`Apache-2.0 AND MIT`: the licenses apply to their respective material, not as
alternative licenses for all APMX code.

The bundled APM executable retains its own license files. Redistributing it
requires preserving those notices; it does not require licensing APMX-specific
additions under MIT. Existing MIT grants are not revoked by this change.
APMX is an independent project, not an official Microsoft or GitHub release.

## Extracted owners

- Contract frontend, model, stream, workspace, events, record, process and engine
  modules retain the captured-baseline and native-advisory semantics.
- The contract-specific human renderer retains public narration in verbose output, bounded
  transcripts, source attribution, spacing and hanging indents. Its engine label
  changes from APM to `apmx`; Copilot and independent checks retain their labels.
- Dependency reference/identity/selection, lock dependency rows, content hashing,
  bounded YAML, filesystem guards, AuthResolver and supporting credential/TLS
  helpers retain their canonical owners.
- Copilot's contract request and merged MCP inventory are extracted without its
  unrelated interactive prompt adapter or runtime installer.
- Relevant canonical parser, import, package, engine, stream, reliability and
  terminal regressions are adapted to this namespace. A test import guard rejects
  any attempt to import an installed `apm_cli`.

## Deliberate standalone seams

The `apm experimental enable contracts` prerequisite is removed. Starting with
0.2.0, release archives bundle the pinned official APM native distribution
(currently 0.33.0, source commit `18c4c43c924ceae890fe0f2038806690e5b2d6c8`) beneath
`libexec/apm/` with its own intact `_internal`. The outer executable never looks
for APM on PATH. No separate APM installation or experimental activation is
required. Manifests and public lock inventory retain their APM formats.
Offline no-policy admission remains fail-closed: callers with configured policy,
disabled policy discovery, or unresolved Git remote governance are refused.

Official APM now owns package acquisition, transitive resolution, frozen lock
replay and authentication/provider policy. The former copied Git downloader and
single-dependency resolver have been removed. The apmx adapter runs APM from an
owned manifest snapshot with `--root` pointing to that same owned directory,
`--only apm --target agent-skills --no-trust-bin`, and child-only
`APM_NO_SCRIPTS=1`. Relative local declarations and corresponding lock coordinates
are anchored before native replay; original caller/package files remain unchanged.
Staging uses a compact, private system-temporary directory rather than extending
the caller's path: native APM's transactional Git paths can exceed Windows Git
limits under a deep checkout. The temporary parent must be outside the caller and
source; all staged files are removed through the existing guarded cleanup path.
The fresh temporary root itself is the source/deploy directory, without another
staging layer: Git for Windows also bounds explicit Git-directory paths separately
from its filesystem long-path support.
On Windows, only the APM child receives a process-scoped `core.longpaths=true`
Git setting, matching the pinned backend's own Git-cache convention. Existing
indexed Git configuration and authentication entries are preserved; malformed
configuration is refused, not reset. No global Git configuration is changed.
The separate local baseline Git adapter uses the same Windows-only filesystem
option on its command line while still stripping inherited Git overrides and
disabling hooks, filesystem monitors, and signing.
When adding a not-yet-declared contract, its declaration is appended to that
owned consumer manifest before full native resolution. Existing pins are retained
and compared after installation; the publisher's graph is never first resolved
as an independent consumer. APM verifies every immutable requirement in the
graph ([microsoft/apm#3061](https://github.com/microsoft/apm/pull/3061)), so a
publisher ref that is unavailable or incompatible with a consumer pin fails
preparation before any producer launches; the consumer's files are unchanged.
There is no copied credential policy, HOME rewriting, profile copying, installer
access from the producer, or automatic model retry.

Unmodified APM may initialize `~/.apm/config.json` and its normal version-check
cache. This is native host access, not a zero-host-write or sandbox guarantee.
MCP/LSP integration, hooks, commands, agents, native plugin registration, bin
deployment and lifecycle scripts are not enabled by this invocation. The native
backend is supervised with the existing process cleanup/watchdog boundary;
native output is framed, best-effort redacted and escaped before display or
retention. No unfiltered backend stream is spooled to disk.

Dependency preparation has its own durable, apmx-owned APM lifecycle messages,
separate from `Preparing files for Copilot` and `Running Copilot`. For example:

```text
  [>] Installing packages with APM 0.33.0
  Temporary workspace; your project files are unchanged.
  APM > [>] Resolving ./skills/handoff-style...
  [+] Packages ready.
  [i] Imported handoff-style
```

The APM version is shown only after the backend passes the exact version check.
`--verbose` requests APM's own verbose diagnostics and also explains the operation
and options before installation:

```text
  Running: apm install (in a temporary workspace)
  APM options: --only apm --target agent-skills --no-trust-bin --verbose
  APM > Resolved dependency tree: 1 direct + 1 transitive deps (max depth 2)
  Skill: handoff-style (SKILL.md)
```

`Running` names the operation, not a copyable command with invented arguments.
The executable is the validated bundled/provisioned APM, not a PATH lookup;
the request and `--root` are supplied to the actual temporary install. A local
contract's consumer install is labeled `Installing project imports`. A packaged
contract or factory shares its one prepared dependency inventory across all
stages; it does not install the consumer graph again. `Using locked versions`
and the verbose `--frozen` option appear only when that invocation replays a
consumer lock without adding a new package request. Existing pins still must
remain unchanged when a new package is added. Each actual install has its own scoped start/completion; logging
does not install again. `Packages ready` requires observed backend success and
unchanged backend identity. It does not claim that later context validation,
Copilot execution or checks have passed. `Using` lists only the packages selected
after frontend validation and workspace inspection, not the entire installed graph.

Real APM stdout and stderr lines stream live with `APM >` / `APM stderr >`
attribution. Default output hides recognized setup, performance and inactive-target
details, not unknown messages or warnings/errors. Verbose output shows all eligible
bounded lines, including APM's own verbose diagnostics. Native package counts and
timings remain attributed native observations, never fabricated apmx facts or
proof of a contract outcome. Default output abbreviates known source paths relative
to the caller and labels the temporary root; verbose output and the transcript
retain the full sanitized native lines.

Both pipes use the existing bounded line framer: partial credentials are withheld
until a complete line or EOF, oversized lines are omitted whole with one warning,
and subsequent output continues to drain. A single logger applies the existing
redaction and ASCII/control escaping, then retains the bounded beginning/tail in
`transcript.log` if a run is later admitted. Transcript omission counts remain
available in the run record. Preparation failure before admission creates no run
record and launches no producer. Backend-child-only color/progress settings prevent
inherited forced color from producing ANSI noise; the wrapper's own terminal
colors and spinner remain unchanged. A wide child output width avoids native
soft-wrapping paths or credentials before framing. Injected controls are still
escaped, not silently stripped.

APM lifecycle lines remain visible after the spinner stops and in captured text.
One blank line separates APM/import preparation from the `Contract` block; jobs
without APM preparation do not gain a leading blank line.
Backend diagnostics can contain sensitive data: redaction is best-effort, not
protection against every unknown secret. Review logs before sharing them. No
environment dump, raw stream spool or full argv is logged. Copilot protocol
housekeeping names stay in the private bounded transcript rather than obscuring
prose on the verbose screen; public/private message filtering and completion
checks are unchanged. `--plan` never runs or reports an install; local
execution without imports does not claim APM ran.

Contract and factory output share a presentation owner for spacing, outcome
emphasis and detail visibility. See [terminal output](terminal-output.md) for
default/verbose behavior, no-color layout and the regression/static guardrails.
This presentation policy does not change check results or retained evidence.

Copilot's public narration uses portable ASCII typography on screen: curly
apostrophes/quotes become straight quotes, typographic dashes become ASCII
dashes, and ellipses become `...`. For example, a curly apostrophe in "I'm"
does not appear as a literal `\u2019` in ordinary prose. This rendering is the
same on Windows, macOS and Linux, including ASCII and Windows `cp1252` streams;
it does not change terminal encoding or require Unicode fonts.

Code spans/blocks, path-like tokens, structured file identities, APM/checker
diagnostics and the retained transcript keep their original escaped text.
Literal backslash sequences are never decoded. Other unsupported characters
and unsafe controls, including ANSI injection and bidirectional controls, still
use visible escapes. Redaction, size limits, source bytes and outcome semantics
are unchanged.

Imports name APM packages, not arbitrary skill symbols or repository basenames.
The consumer's manifest and lock govern even a packaged contract. Without a
consumer environment, execution can resolve an ephemeral one; a package-owned
lock is provenance, not a competing consumer lock. Read-only planning never
installs, repairs or migrates dependencies. Only a Git package that is not
already declared and locked by the caller is fetched for a preview; see
[previewing a Git package](#previewing-a-git-package).
If a selected import matches both an explicitly declared top-level package and
a factory's transitive default, the top-level declaration wins and is still
validated against its native lock. Multiple top-level matches, or multiple
transitive matches without a top-level choice, remain an ambiguity error.

## Package factory entry selection

Name a Git package once: `apmx OWNER/REPO` runs its root factory against the
current application. Copilot is the default harness; `--on opencode` overrides
it. No model is selected on the user's behalf. `--plan` is an optional
preview, not a prerequisite to execution. Existing policy, dependency locks,
integrity checks and preparation/execution consent still apply.

For a local source package, use `apmx --from ../factory`. Omitting the entry
selects the package root, exactly like an explicit `.`. This runs the entire
root graph; it does not guess a leaf or choose among nested factories.

An existing positional directory still runs in place and owns its inputs,
policy and evidence. `apmx ../factory` therefore differs from
`apmx --from ../factory`. Use `./PATH` to require a local directory: a missing
explicit local path never becomes a remote fetch. Use `--from OWNER/REPO` to
force package selection when a local directory has the same name. A bare
`apmx` refuses to guess what to run.

`apmx --from PACKAGE_REF factory --on copilot` selects every contract below the
package-relative `factory` directory using the same dependency graph as a local
factory. `.` explicitly selects the package root. The calling directory remains
the application/input/policy/evidence root; package fixtures never substitute
for consumer input. Offline previews show the consumer's `.apm/` evidence
destination separately from the selected factory location. Automation still
requires both `--allow-host-access` and `--allow-unproven-inputs`. A focused
`.contract.md` entry remains a single stage.

Package checker resources come from the unique `checks/` directory alongside
the selected entry or one of its package ancestors. For a focused leaf, the
search begins at its containing directory. Multiple ancestor checker roots are
rejected rather than selecting different checks for whole-factory and focused
runs. The complete package identity is verified separately from the resource
subdirectory. Checks are captured at `checks/` in private workspaces, never
copied into or taken from an overlapping consumer resource directory.

These development source routes do not establish archive distribution.
The pinned APM 0.33.0 backend does not preserve the approved independent
contract/check trees through its archive routes. Source support must not be
advertised as a released, archive-installable factory.

APM (0.30 through the pinned 0.33.0) adds cache-pin metadata after recording remote package hashes. For
overlapping virtual packages, a child's `.apm-pin` can consequently change its
parent's installed tree. Verification first requires the ordinary canonical
package hash. Only on a mismatch may it omit exact, schema-and-commit-validated
markers at nested remote package roots present in the native lock inventory;
each descendant package is independently hash-verified. The resulting preimage
must match the **original native expected hash**. No installed bytes or locks
are rewritten, and unlisted markers or changed package content remain failures.
Records expose any omitted metadata paths as `managed_metadata`; observed source
hashes still describe the actual installed tree.

Selected skills enter `.agents/skills/<skill-name>/` in the actual
producer workspace, with their original `SKILL.md` bytes and supporting files.
Copilot discovers and loads them natively; their bodies are not embedded in the
contract prompt. The [OpenCode profile](opencode.md) supplies that
same captured tree through native `skills.paths`, permitting only selected
skill names. Instruction-type imports remain passive context beneath
`_apmx_context/import-N/`. The destination/name authority is
`contracts/context_layout.py`; package aliases are not native skill names.
Supported sources are global `.apm/instructions/**/*.instructions.md`, root
`SKILL.md`, and collections in `.apm/skills/` or `skills/`. Selected skill
`references/`, `assets/`, and `scripts/` companions are bounded data; scripts are
never executed by the importer. Scoped instruction activation and context
metadata requiring additional tools, models, agents, hooks, forked contexts or
services refuse. Native skill names and descriptions are required; names must be
portable lowercase Agent Skills identifiers. Case-colliding context names refuse.
Tracked caller skill trees are not copied into the producer; inputs and outputs
cannot occupy those activation paths. Unselected package content is not exposed.
Personal and plugin skills remain governed by Copilot's host configuration, not
an apmx sandbox or isolated profile.

Native custom instructions remain disabled. Runs with imported skills expose
the native `skill` tool for their selected context. The artifact adapter also
provides bounded private file operations and explicit Git export, described
below; declaring an output does not grant arbitrary shell or network access.
Use a skill name (the documented explicit form is `/handoff-style`) or a request
matching its description; no instruction to open a skill path is needed.
See [GitHub's native CLI skill documentation](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-skills).

`Imported handoff-style` reports preparation only. `Copilot > Loaded skill:
handoff-style` reports a successful, correlated native skill-tool call or a
native `skill.invoked` event. Both normal and verbose output show this receipt,
and the bounded transcript retains it. Skill bodies, tool results and other
arguments are not printed. Repeated observations of the same loaded skill are
deduplicated; a load receipt is not an output assessment.

The process supervisor allows natural descendant shutdown for the first
two-thirds of the existing cleanup budget (four of the default six seconds).
The remaining budget handles forced cleanup; it is not additional time.
This avoids premature stops for native clients that close after their leader.
Timeout/cancellation still request immediate termination, a check that leaves a
process still halts, and success still requires confirmed group/job cleanup. A
process that the agent leaves is only a warning: its work is captured before the
checks, and nothing written later counts.
A program that left the group but still has the output open counts as lingering. It
is named, never signalled. Once the group is empty, its number is never used again,
because the system may give it to someone else.

## Previewing a Git package

`apmx --from OWNER/REPO#REF --plan` shows the same steps, checks and imports a
run would use, without running agents or installing dependencies:

- **Declared and locked by the caller.** When the calling directory's `apm.yml`
  declares the package and `apm.lock.yaml` pins it, the preview reads the
  installed copy under `apm_modules/` and uses no network.
- **Anything else.** The bundled APM resolves the reference exactly as a run
  would, but with `apm lock --target agent-skills` instead of `apm install`, in
  a private temporary workspace outside the calling directory. A caller
  manifest and lock are snapshotted into that workspace first, so existing
  pins still apply. APM cannot skip transitive packages, so the package and
  its dependency graph are fetched into the workspace (and APM's normal user
  cache); nothing is deployed to any harness, no lifecycle script runs and
  no model is called. Imports resolve from that fetched graph. The workspace
  is deleted after the preview; the calling directory gains no `apm.yml`,
  `apm.lock.yaml`, `apm_modules/` or `.apm/`.

The preview ends with the factory's fingerprint, the definition digest that the
receipt of a run will have, or says why it can't be known yet. See [Approve a factory
before its first
run](https://danielmeppiel.github.io/apmx/docs/manage-policy/#approve-a-factory-before-its-first-run).

If the fetch fails (no network, a reference or ref that does not exist, or
missing Git credentials), the preview exits **2** with what to check; APM's own
diagnostics appear above it. Exit 2 means the preview is unavailable, not
that the factory is unproven. A local `--from ../factory` preview never uses
the network.

## Factory execution

A directory argument selects a factory: its contracts, trusted check resources
and supplied inputs. That directory is the caller root for policy, capture and
evidence; temporary preparation never substitutes a policy-free root.
APMX matches fixed `needs` paths to `produces` paths and resolves all terminal
outputs in the selected factory. Shared prerequisites run once. There is no
chain flag, required final-contract selection, pipeline manifest or name registry.
An explicit `.contract.md` argument retains single-contract behavior.

`--plan` previews the graph without installation, checks or model calls.
A contract that produces a planning document is an ordinary execution step,
not the graph resolver.

Execution calls the existing leaf engine directly and retains its ordinary
records. Downstream inputs come from exact captured predecessor artifacts,
not a model-printed path, an arbitrary existing file, or a guessed latest run.
Missing roots, ambiguous producers and cycles refuse before inference.
The original caller's policy remains authoritative during private preparation.

The aggregate `.apm/chains/<id>/record.json` links the actual leaf runs and their
input receipts. After all steps are admitted, its `artifacts/` view collects
exact retained outputs, required starting inputs and captured checks. The
canonical capture owner records every file's hash and origin, builds the view
privately, then publishes it by rename. Source inventories are revalidated,
including retained package manifests, locks and their original copies, before
handoff admission and whenever a receipt is reused. Temporary source roots need
not survive. Missing or changed evidence cannot authorize downstream work.

Without an explicit local-development exception, the handoff policy requires
VERIFIED. The current native profile cannot emit that result. For an interactive
factory invocation without consent flags, APMX first lists every contract in
order with its inputs, outputs, planned checks and attempt budget.
It then describes local host access, package installation and model costs once,
immediately before asking for confirmation. The default is no. No installation,
model or check work starts before a positive answer.
This permission is invocation-local and recorded, not remembered globally.

Automation supplies `--allow-host-access --allow-unproven-inputs` explicitly.
Pipes, CI, previews and invocations with explicit consent flags never prompt.
Host-access-only keeps the strict handoff policy; it does not grant an additional
permission. Existing single-contract consent behavior is unchanged.

The local exception never changes a leaf outcome or certifies native isolation.
Current v0.9.0 source and downloads separate COMPLETE/0 execution from unproven
native assurance; historical v0.3.2 and the `be9c5be` source pin keep their UNPROVEN/21
outcomes. See [record-version migration](results.md). Every required check must
pass on the retained subject; missing output, undecided checks, rejection,
changed bytes and failed cleanup still block dependent execution.

The native adapter cannot observe a complete read set, so chained producers run
afresh. Existing output files and modification times never authorize reuse.
The conductor exists only for the invocation: no service, watch loop, retries,
capture fan-out, parallel scheduling, merge or deployment is introduced.
This is the fixed-path native profile, not implementation of ASF's protected
runner, signed evidence, spend caps or effect contracts.

## State and format compatibility

### Artifact deliveries

`produces: plan.md` remains a single-file delivery. A list such as
`produces: [changes.diff, implementation.md]` declares several required artifact
files, not output alternatives or editable source-directory scopes.
Capture preserves opaque bytes, including binary files, under explicit count
and byte limits. A filename suffix does not execute, mount or apply a file.

The complete producer result binds the output inventory and each artifact's
identity. All declared artifacts and required checks must be complete before
any member can advance. Consumers select artifacts through `needs`; several
selected outputs do not rerun their producer. Handoff validation also checks
unselected sibling artifacts, so a consumer cannot take a partial delivery
whose other outputs or retained evidence changed.

Native Copilot receives a session-local plugin carrying the private
`apmx_artifacts` tool server. It exposes `write_file`, `delete_file` and
`export_changes`; the plugin is not installed into the user's persistent
configuration. The server is dispatched through the APMX runtime, including
the bundled executable, rather than requiring a source checkout or another
system Python to run the helper.

This and the next paragraphs describe runs without `--member`. With it, the agent
has a shell, its own Copilot folder and no artifact tools; see
[member.md](member.md).

On Copilot, the main agent can always search files (`grep`, `glob`) and use
subagents (`task`, `read_agent`, `write_agent`, `list_agents`). There is no
field or option. APMX sets `COPILOT_SUBAGENT_MAX_CONCURRENT` to 256 and
`COPILOT_SUBAGENT_MAX_DEPTH` to 128 unless you set them; your plan's own limits
can still be lower. After its last answer, Copilot waits for running subagents
as long as the attempt has time left. OpenCode stays without subagents.

Subagents run under the same launch arguments: the same tool list, no shell, no
web access, the same writable files. [Copilot documents](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference)
that they inherit these permissions and can't extend them. An agent file can
bring its own tool servers, and hooks that approve what APMX denies. So:

- The repository's `.github/agents` and `.claude/agents` are left out of the
  producer's working copy. The captured baseline still contains them.
- **Your installed plug-ins are off during a run,** with their agents, hooks,
  skills and tool servers (`COPILOT_PLUGIN_DIR_ONLY`).
- Tool servers named by agent files in `~/.copilot/agents` (or
  `$COPILOT_HOME/agents`) are disabled for the run, like your other servers.
- One of those files with `hooks`, or with tool servers that can't be read,
  stops the run before it starts. Copilot can't hide a single agent file. Add
  `disable-model-invocation: true` to it, so that no agent can start it, or move
  it away.

Your general user hooks still run, for the main agent and its subagents alike.
Agents that an organization provides remotely can't be inspected before the
run; Copilot doesn't run hooks from those.

Export the patch after the last source edit, including those of subagents. If a
source file changes after the export, the attempt ends with `export_stale`
instead of delivering a patch that misses work.

A subagent's error or failed file call doesn't end the attempt; the main
agent's does. Its text is not shown as the main agent's. See
[the subagent record](evidence.md#subagents).

An upstream artifact remains read-only evidence. A consumer can edit or delete
its private copy, including on Windows; surviving copies retain their captured
permissions. Neither the retained artifact nor the baseline is made writable.

Working edits are distinct from publication. The explicit exporter names a
declared output, derives a Git patch from captured baseline and working files,
and excludes artifact outputs and protected check/runner resources. It does
not trust the producer's Git index or ask the model to compose patch hunks.
Its bounded text-change support is not a global restriction on artifact bytes.
No contract phase name or output extension selects additional permissions.

Recorded native export observations retain baseline/result identities, patch
identity and changed paths. They describe export, not acceptance: a patch-aware
verification command must reconstruct the matching candidate and test it.
Each check gets a fresh workspace, so applying a patch in one check does not
prepare the next. Optional Gherkin tooling belongs to the example's commands,
not the core contract language or mandatory runtime dependencies.

`apm.yml`, `apm.lock.yaml`, legacy `apm.lock`, `apm_modules` and package `.apm`
resources keep their original spellings. Renaming them would break input format
and resource discovery compatibility.

Runs deliberately remain under the **caller's** `.apm/runs/<fresh-run-id>/`.
This is local evidence compatibility, distinct from APM's normal user configuration.
Historical single-file results retain `apm-contract-run/0.1`; historical
multiple-artifact results retain `apm-contract-run/0.2`. Current v0.9.0 source
and downloads use leaf schema `apm-contract-run/0.3` for both and factory schema
`apmx-contract-chain/0.2`, with separate execution and assurance fields.
An `artifact.files` inventory and aggregate digest describe a multi-file delivery.
Consumers must recognize the schema and whole inventory, not select its first
member. New handoffs reject historical/unknown record versions without rewriting
them; see [migration](results.md). The `native-advisory` profile remains unchanged.
Temporary package preparation uses
exclusive `apmx-*` system-temporary directories and is removed after use. Run IDs prevent
overwriting prior evidence. Producer and checker workspaces are separate.
Additive record fields include actual backend identity, consumer and effective
lock digests, package identities/versions, resolved references and commits,
verified package hashes where available, and exact selected document/resource
digests. A local manifest version remains self-declared, not a verified release.
Runtime version output is compared with the exact pinned platform output.
The official Windows binary does not print a source commit; its source identity
comes from the pinned official release/archive, not a fabricated reported SHA.

## Platform adapter

POSIX retains bounded original-process-group supervision, without claiming
containment of descendants that escape that group. Windows uses a separate
native process adapter and direct `.exe` arguments; `.cmd`/`.bat` prompt
interpolation is unsupported. Checks preserve `sh -c` semantics on all platforms;
Windows requires Git for Windows' native `sh.exe`. Use POSIX-style quoting
and forward-slash paths for Windows checker executables. Frozen
children restore external loader paths rather than inheriting bundled libraries.
Restoration happens once at the spawning boundary, preserving the user's original
library paths through repeated credential/environment preparation. The workspace
Git adapter's empty configuration file is invocation-private. Separately, the
bundled APM backend may bootstrap an empty `.apm_empty_gitconfig` in its Windows
temporary directory; that is native APM configuration state, not producer output.
Terminal rendering preserves copyable Windows backslashes
while continuing to visibly escape control characters and Unicode.

Temporary package cleanup preserves the existing owned-path fence and bounded
file-lock retries. Exhausted permission or removal failures propagate rather
than reporting successful cleanup; explicit internal `ignore_errors=True`
remains opt-in. Read-only retries refuse observed symlink/reparse components
before changing permissions. Failed prepared-source cleanup reports HALTED with
`source_cleanup`, including when invocation already produced a retained record.

No sandbox, cryptographic evidence signature, notarization, publisher signature,
or production/live-inference claim follows from a green fixture test.
