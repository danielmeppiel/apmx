"""``apmx audit``: verify a factory delivery row by row and say exactly what it proves.

With no arguments it audits what this context implies: the newest COMPLETE
run's ``receipt.intoto.jsonl`` under ``./.apm/`` locally, or, in a GitHub pull
request (which carries code only), the signed attestation of exactly its list of
changes, looked up by digest. The policy is discovered like
``apm audit`` (see :mod:`apmx.audit.policy`). Every flag is an override.
"""

from __future__ import annotations

import copy
import json
import os
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import click

from . import change as changes
from . import explain as explanation
from . import identity as identities
from . import policy as policies
from . import stages, verifier
from .dependencies import FAIL, PASS, UNAVAILABLE, WARN, audit_dependencies

SCHEMA = "apmx-audit/2"
ASSURANCE = "content-bound; not authenticated"
DISPLAY = (
    "Policy",
    "Integrity",
    "Factory",
    "Checks",
    "Dependencies",
    "Revocation",
    "Outputs",
    "Identity",
)
SYMBOLS = {"pass": "[+]", "fail": "[x]", "warn": "[!]", "info": "[i]", "skipped": "[i]"}
COLORS = {"pass": "green", "fail": "red", "warn": "yellow", "info": "cyan", "skipped": None}
EXIT_VALID, EXIT_INVALID, EXIT_UNAVAILABLE = 0, 1, 2
SARIF_LEVELS = {"fail": "error", "warn": "warning"}
NOT_FACTORY = (
    "Not a factory delivery: no attestation from factories.signers is about exactly this change. "
    "This check only passes factory deliveries; merge other PRs through your normal review "
    "process (e.g. a ruleset bypass for maintainers)."
)
NO_LIST = (
    "Only this list says which files were delivered, so without it the audit is incomplete.",
    "Other missing files are only a warning. Copy the whole run folder and audit again.",
)


@dataclass
class Row:
    name: str
    status: str
    detail: str
    notes: list[str] = field(default_factory=list)


@dataclass
class Audit:
    receipt: str
    rows: dict[str, Row] = field(default_factory=dict)
    facts: dict[str, object] = field(default_factory=dict)
    result: str = "valid"
    reason: str | None = None
    exit_code: int = EXIT_VALID
    selection: str | None = None
    signer: str | None = None

    @property
    def assurance(self) -> str:
        text = f"authenticated: {self.signer}" if self.signer else ASSURANCE
        state = (self.facts.get("policy") or {}).get("organization")
        unseen = state in (policies.NOT_FOUND, policies.NOT_CHECKED)
        return f"{text}; organization policy not seen" if unseen else text

    def fail(self, name: str, detail: str, notes: list[str] | None = None) -> None:
        self.rows[name] = Row(name, "fail", detail, notes or [])
        if self.result != "invalid":
            self.result, self.reason, self.exit_code = "invalid", f"{name}: {detail}", EXIT_INVALID

    def incomplete(self, name: str, detail: str, notes: list[str] | None = None) -> None:
        self.rows[name] = Row(name, "warn", detail, notes or [])
        if self.result == "valid":
            self.result, self.reason = "incomplete", f"{name}: {detail}"
            self.exit_code = EXIT_UNAVAILABLE

    def verdict(self, name: str, verdict: policies.Verdict, notes: list[str] | None = None) -> None:
        extra = [*map(_ascii, verdict.notes), *(notes or [])]
        if verdict.status == "fail":
            self.fail(name, _ascii(verdict.detail), extra)
        else:
            self.rows[name] = Row(name, verdict.status, _ascii(verdict.detail), extra)


# The audit, the receipt it was judged by, and whether that is intact.
Judged = tuple[Audit, verifier.Receipt | None, bool]


class ReceiptMissing(click.ClickException):
    exit_code = EXIT_UNAVAILABLE


def _ascii(text: object) -> str:
    return "".join(char if " " <= char <= "~" else "?" for char in str(text))


def _rehash_outputs(receipt: verifier.Receipt, directory: Path) -> tuple[bool, str]:
    """Compare explicitly delivered files with the receipt's bound subjects."""
    expected = verifier.delivered_outputs(receipt)
    root = directory.absolute()
    for relative, digest in sorted(expected.items()):
        path = _local(root, relative)
        if path is None:
            return False, f"{relative} is a symlink in --outputs; refused"
        try:
            info = path.stat()
        except FileNotFoundError:
            return False, f"{relative} is missing from --outputs"
        if not stat.S_ISREG(info.st_mode):
            return False, f"{relative} in --outputs is not a regular file"
        if verifier.sha256(path.read_bytes()) != digest:
            return False, f"{relative} differs from its receipt subject (SHA-256)"
    count = len(expected)
    return True, f"{count}/{count} delivered files match receipt subjects (re-hashed)"


def _local(root: Path, relative: str) -> Path | None:
    path = root
    for part in PurePosixPath(relative).parts:
        path = path / part
        if path.is_symlink():
            return None
    return path


def _policy_row(audit: Audit, resolution: policies.Resolution) -> None:
    notes = [_ascii(note) for note in resolution.notes]
    detail = _ascii(resolution.detail)
    if resolution.status == "unloadable" or resolution.gap == "incomplete":
        audit.incomplete("Policy", detail, notes)
    elif resolution.gap == "warn":
        audit.rows["Policy"] = Row("Policy", "warn", detail, notes)
    elif resolution.status == "none" or not resolution.applies:
        audit.rows["Policy"] = Row("Policy", "info", detail, notes)
    else:
        audit.rows["Policy"] = Row("Policy", "pass", detail, notes)
    audit.facts.update(resolution.facts)


def _structural(audit: Audit, receipt: verifier.Receipt, failure: verifier.Failure | None) -> None:
    failed_at = failure.row if failure else None
    for name in verifier.ROWS:
        if isinstance(failure, verifier.Missing) and name == failed_at:
            audit.incomplete(name, _ascii(str(failure)), list(NO_LIST))
        elif failure is not None and name == failed_at:
            audit.fail(name, _ascii(str(failure)))
        elif failed_at is not None and verifier.ROWS.index(name) > verifier.ROWS.index(failed_at):
            audit.rows[name] = Row(name, "skipped", "not evaluated (earlier failure)")
        else:
            missing = receipt.missing if name == "Integrity" else []
            status = "warn" if missing else "pass"
            notes = [_ascii(note) for note in missing]
            audit.rows[name] = Row(name, status, _ascii(receipt.details[name]), notes)
    audit.facts.update(receipt.facts)
    if failure is None or isinstance(failure, verifier.Missing):
        audit.facts["stages"] = stages.factory_stages(receipt)


def _policy_rows(
    audit: Audit,
    receipt: verifier.Receipt,
    resolution: policies.Resolution,
    *,
    structural: bool,
    offline: bool,
) -> None:
    """Factory allow-list, Dependencies and Revocation: the same in every route."""
    rules = resolution.policy if resolution.applies else None
    if structural and rules is not None:
        base = audit.rows["Factory"].detail
        verdict = policies.evaluate_factory(rules, receipt.definition_sha256, base)
        audit.verdict("Factory", verdict, [] if rules.allow is None else [base])
        if rules.allow is None:
            audit.rows["Factory"] = Row("Factory", "pass", base)
    if audit.result == "invalid":
        audit.rows["Dependencies"] = Row(
            "Dependencies", "skipped", "not evaluated (receipt invalid; APM not launched)"
        )
    elif resolution.status == "unloadable":
        audit.rows["Dependencies"] = Row(
            "Dependencies", "skipped", "not evaluated (policy could not be loaded)"
        )
    else:
        result = audit_dependencies(
            receipt,
            policies=resolution.apm_policies,
            offline=offline,
            origin=resolution.origin,
        )
        audit.facts.update(result.facts)
        status = {PASS: "pass", WARN: "warn", FAIL: "fail", UNAVAILABLE: "warn"}[result.status]
        audit.rows["Dependencies"] = Row(
            "Dependencies", status, _ascii(result.detail), [_ascii(n) for n in result.notes]
        )
        if result.status == FAIL:
            audit.fail("Dependencies", _ascii(result.detail), audit.rows["Dependencies"].notes)
        elif result.status == UNAVAILABLE:
            audit.incomplete(
                "Dependencies", _ascii(result.detail), audit.rows["Dependencies"].notes
            )
    if not structural:
        audit.rows["Revocation"] = Row("Revocation", "skipped", "not evaluated (earlier failure)")
    elif rules is None:
        reason = {
            "unloadable": "not evaluated (policy could not be loaded)",
            "found": "not evaluated (top-level enforcement: off)",
        }.get(resolution.status, "no policy: nothing revoked to check")
        audit.rows["Revocation"] = Row("Revocation", "info", reason)
    elif not rules.present:
        audit.rows["Revocation"] = Row("Revocation", "info", "policy has no factories section")
    else:
        audit.verdict("Revocation", policies.evaluate_revocation(rules, list(receipt.bindings)))


def _bundle_binding(receipt: verifier.Receipt) -> identities.Accept:
    """A summary must bind exactly this bundle's statements, files and definition."""
    lines = sorted(receipt.facts["lineDigests"])

    def accept(summary: dict) -> str | None:
        predicate = summary.get("predicate") or {}
        try:
            named = sorted(
                item["digest"]["sha256"] for item in predicate.get("inputAttestations") or []
            )
            verifier.vsa_prefix(summary, receipt.files)
        except (KeyError, TypeError, ValueError):
            return "summary is about another change"
        if named != lines:
            return "summary binds different statements than this receipt"
        if ((predicate.get("policy") or {}).get("digest") or {}).get(
            "sha256"
        ) != receipt.definition_sha256:
            return "summary names a different factory definition"
        return None

    return accept


def run_audit(
    receipt_path: Path,
    *,
    outputs: Path | None = None,
    policy: policies.Resolution | None = None,
    offline: bool = False,
    display: str | None = None,
    change: changes.Change | None = None,
    exactly: bool = False,
    prefix: str = "",
    selection: str | None = None,
    base_ref: str | None = None,
    run: identities.Runner | None = None,
) -> Audit:
    """Audit an explicit bundle (the offline route), optionally binding a PR change."""
    path = receipt_path.absolute()
    if path.is_dir():
        path = path / verifier.BUNDLE
    if not path.is_file():
        raise ReceiptMissing(
            f"No receipt at {_ascii(display or receipt_path)}: expected {verifier.BUNDLE} "
            "(for example .apm/chains/<id>/receipt.intoto.jsonl)."
        )
    if outputs is not None and not outputs.is_dir():
        raise ReceiptMissing(f"--outputs {_ascii(outputs)} is not a directory.")
    resolution = policy or policies.Resolution("none", "none found", facts={"policy": None})
    rules = resolution.policy if resolution.applies else None
    audit = Audit(display or str(receipt_path), selection=selection)
    _policy_row(audit, resolution)
    receipt, failure = verifier.inspect(path)
    _structural(audit, receipt, failure)
    listed = failure is None
    structural = listed or isinstance(failure, verifier.Missing)
    if listed and outputs is not None:
        try:
            matched, detail = _rehash_outputs(receipt, outputs)
        except (OSError, ValueError) as exc:
            matched, detail = False, f"--outputs could not be read ({_ascii(exc)})"
        audit.facts["outputsRehashed"] = matched
        if matched:
            audit.rows["Outputs"].notes.append(audit.rows["Outputs"].detail)
            audit.rows["Outputs"].detail = _ascii(detail)
        else:
            audit.fail("Outputs", _ascii(detail))
    elif listed and change is not None:
        try:
            bind = changes.bind_exactly if exactly else changes.bind
            matched, detail, notes, facts = bind(change, prefix, receipt)
        except (changes.ChangeUnavailable, OSError, ValueError) as exc:
            audit.incomplete("Outputs", f"the PR change could not be read ({_ascii(exc)})")
        else:
            audit.facts["change"] = {**facts, "bound": matched}
            if matched:
                audit.rows["Outputs"] = Row(
                    "Outputs", "pass", _ascii(detail), [*notes, audit.rows["Outputs"].detail]
                )
            else:
                audit.fail("Outputs", _ascii(detail), notes)
    _policy_rows(audit, receipt, resolution, structural=structural, offline=offline)
    artifact = None
    if listed and receipt.evidence is not None:
        artifact = receipt.evidence / "sha256" / str(receipt.facts["changeList"])
    _identity(
        audit,
        rules,
        structural=structural,
        offline=offline,
        artifact=artifact,
        accept=_bundle_binding(receipt) if structural else None,
        base_ref=base_ref,
        run=run,
    )
    return audit


def _identity(
    audit: Audit,
    rules: policies.FactoryPolicy | None,
    *,
    structural: bool,
    offline: bool,
    artifact: Path | None,
    accept: identities.Accept | None,
    base_ref: str | None,
    run: identities.Runner | None = None,
) -> identities.Identity | None:
    """Verify a signed summary only against the workflows the policy trusts."""
    if rules is None:
        audit.rows["Identity"] = Row(
            "Identity", "warn", "unsigned: proves content binding, not who ran it"
        )
        return None
    if not structural:
        audit.rows["Identity"] = Row("Identity", "skipped", "not evaluated (earlier failure)")
        return None
    if not rules.signers:
        detail = "not authenticated: policy names no factories.signers"
        verdict = policies.evaluate_no_signer(rules)
        if verdict is None:
            audit.rows["Identity"] = Row("Identity", "warn", detail)
        else:
            audit.verdict("Identity", verdict)
        return None
    if offline:
        result = identities.Identity("unavailable", "signature not checked (offline)")
    elif artifact is None or accept is None:
        result = identities.Identity(
            "unavailable", "signature not checked: no list of changes to look it up by"
        )
    else:
        result = identities.verify(
            artifact,
            accept,
            rules.signers,
            default_repository=identities.repository(policies.repository_root(Path.cwd())),
            base_ref=base_ref,
            run=run,
        )[0]
    _identity_row(audit, rules, result)
    return result


def _identity_row(audit: Audit, rules: policies.FactoryPolicy, result: identities.Identity) -> None:
    audit.facts["identity"] = {"status": result.status, **result.facts}
    notes = [_ascii(note) for note in result.notes]
    if result.status == "signed":
        audit.signer = result.signer
        audit.rows["Identity"] = Row("Identity", "pass", _ascii(result.detail), notes)
    elif result.status == "unsigned":
        verdict = policies.evaluate_unsigned(rules, result.detail)
        if verdict is None:
            audit.rows["Identity"] = Row("Identity", "warn", _ascii(result.detail), notes)
        else:
            audit.verdict("Identity", verdict, notes)
    elif result.status == "mismatch":
        audit.verdict("Identity", policies.evaluate_signer_sha(rules, result.detail), notes)
    elif result.status == "unresolved" or rules.require_signed:
        audit.incomplete("Identity", _ascii(result.detail), notes)
    else:
        audit.rows["Identity"] = Row("Identity", "warn", _ascii(result.detail), notes)


def _not_evaluated(audit: Audit, reason: str) -> None:
    for name in DISPLAY:
        if name not in audit.rows:
            audit.rows[name] = Row(name, "skipped", reason)


def run_gate(
    change: changes.Change,
    *,
    policy: policies.Resolution,
    offline: bool = False,
    run: identities.Runner | None = None,
) -> Audit:
    """Audit a code-only PR from the attestation store, by the digest of its list of changes."""
    audit = Audit(
        f"attestations for {change.pull.label}", selection="looked up by the change's digest"
    )
    _policy_row(audit, policy)
    rules = policy.policy if policy.applies else None
    if policy.status == "unloadable":
        _not_evaluated(audit, "not evaluated (policy could not be loaded)")
        return audit
    if rules is None or not rules.signers:
        audit.incomplete(
            "Identity",
            "a PR carries code only: its delivery is looked up from signed attestations, "
            "and no signer is allowed by every policy in force (factories.signers)",
        )
        _not_evaluated(audit, "not evaluated (no signer to look attestations up from)")
        return audit
    if offline:
        audit.incomplete("Identity", "signature not checked (offline)")
        _not_evaluated(audit, "not evaluated (no signed delivery covers this PR)")
        return audit
    try:
        digest, count = change.digest()
        if _delivered(audit, change, rules, digest, count, run):
            attempt, receipt, structural = _judge(audit, change, change, rules, run)
        elif count and audit.result == "invalid":
            attempt, receipt, structural = _earlier(audit, change, policy, run)
        else:
            return audit
    except (OSError, ValueError) as exc:
        audit.incomplete("Outputs", f"the PR change could not be read ({_ascii(exc)})")
        _not_evaluated(audit, "not evaluated (the change could not be read)")
        return audit
    if receipt is not None:
        _policy_rows(attempt, receipt, policy, structural=structural, offline=offline)
    return attempt


def _earlier(
    audit: Audit,
    change: changes.Change,
    policy: policies.Resolution,
    run: identities.Runner | None,
) -> Judged:
    """After a refusal: is an earlier commit of the PR what was signed?

    If so, and merging the PR as it is now still leaves exactly what was signed, for
    example because the base has some of the files already, it's accepted by that
    signature. Otherwise the refusal stays, and says which files don't fit.
    """
    row = audit.rows["Identity"]
    try:
        found = change.earlier()
        for then in found:
            digest, count = then.digest()
            fresh = Audit(audit.receipt, selection=audit.selection)
            _policy_row(fresh, policy)
            if not count or not _delivered(fresh, then, policy.policy, digest, count, run):
                if "Identity" in fresh.rows and fresh.rows["Identity"].status == "warn":
                    row.notes.append("no names: its earlier commits could not be looked up")
                    return audit, None, False
                continue
            attempt, receipt, structural = _judge(fresh, change, then, policy.policy, run)
            if attempt.signer is None:
                continue
            name = then.pull.head[:12]
            if attempt.rows["Outputs"].status == "pass":
                attempt.rows["Outputs"].notes.append(f"the signature is for its commit {name}")
                return attempt, receipt, structural
            outputs = attempt.rows["Outputs"]
            reason = outputs.detail if outputs.status == "fail" else attempt.reason
            row.notes = [f"its commit {name} is signed, but now: {reason}", *outputs.notes]
            audit.facts["change"] = attempt.facts.get("change")
            audit.reason = f"Outputs: changed since its commit {name} was signed"
            return audit, None, False
    except (OSError, ValueError) as exc:
        row.notes.append(f"its earlier commits could not be compared ({_ascii(exc)})")
        return audit, None, False
    row.notes.append(
        "no names: none of its earlier commits that can be compared is signed; after a squash or "
        "a force push the signed one is gone"
    )
    return audit, None, False


def _judge(
    audit: Audit,
    change: changes.Change,
    signed_at: changes.Change,
    rules: policies.FactoryPolicy,
    run: identities.Runner | None,
) -> Judged:
    """What the signatures about ``signed_at``'s list of changes say about the PR as it is now."""
    with tempfile.TemporaryDirectory(prefix="apmx-gate-") as temporary:
        artifact = Path(temporary) / verifier.CHANGES
        artifact.write_bytes(verifier.change_list(signed_at.files))
        found = identities.verify(
            artifact,
            lambda summary: None,
            rules.signers,
            default_repository=identities.repository(change.root),
            base_ref=change.pull.base_ref,
            run=run,
        )
        result = found[0]
        if result.status != "signed":
            if result.status == "unsigned":
                unnamed = [note for note in result.notes if "names no ref" in note]
                result.detail = (
                    unnamed[0]
                    if unnamed
                    else "no PASSED verification summary from factories.signers is about this change"
                )
                audit.facts["identity"] = {"status": result.status, **result.facts}
                audit.fail("Identity", _ascii(result.detail), [_ascii(n) for n in result.notes])
            else:
                _identity_row(audit, rules, result)
                if audit.result == "valid":
                    # Nothing in a code-only PR is bound until a signed summary is found.
                    audit.incomplete(
                        "Identity", _ascii(result.detail), audit.rows["Identity"].notes
                    )
            _not_evaluated(audit, "not evaluated (no signed delivery covers this PR)")
            return audit, None, False
        # The same content can be signed more than once, on different bases. Each summary
        # is judged alone, with its own receipt; the newest one's failure is reported.
        found.sort(key=_signed_at, reverse=True)
        store: dict[tuple, list[dict]] = {}
        newest = None
        for signed in found:
            attempt = copy.deepcopy(audit)
            _identity_row(attempt, rules, signed)
            key = (signed.repository, signed.signer, signed.signer_digest, signed.source_ref)
            receipt, structural = None, False
            try:
                if key not in store:
                    store[key] = identities.statements(
                        artifact, signed, (verifier.BUNDLE_TYPE,), run=run
                    )
            except (OSError, ValueError) as exc:
                attempt.incomplete("Integrity", f"statements could not be fetched ({_ascii(exc)})")
                _not_evaluated(attempt, "not evaluated (statements unavailable)")
            else:
                receipt, structural = _bind_signed(
                    attempt, change, signed_at.files, signed, store[key]
                )
            newest = newest or (attempt, receipt, structural)
            if attempt.result == "valid":
                break
        else:
            attempt, receipt, structural = newest
    return attempt, receipt, structural


def _signed_at(signed: identities.Identity) -> str:
    return str((signed.summary.get("predicate") or {}).get("timeVerified") or "")


def _bind_signed(
    audit: Audit,
    change: changes.Change,
    files: verifier.Files,
    signed: identities.Identity,
    carriers: list[dict],
) -> tuple[verifier.Receipt | None, bool]:
    """One summary with the one receipt it names, against this PR; (receipt, is it intact)."""
    summary = verifier.normalized(signed.summary)
    entries = summary["predicate"].get("inputAttestations") or []
    named = [(entry.get("digest") or {}).get("sha256") for entry in entries]
    missing = 0
    for carrier in carriers:
        try:
            statements = [verifier.normalized(item) for item in carrier["predicate"]["lines"]]
            digests = [verifier.line_digest(item) for item in statements]
        except (KeyError, TypeError, ValueError):
            continue
        if digests == named:
            break
        gaps = (n for n, digest in enumerate(named) if digest not in digests)
        missing = max(missing, next(gaps, 0))
    else:
        uri = entries[missing].get("uri") or named[missing] if entries else "of the summary"
        audit.fail(
            "Integrity",
            f"input attestation {_ascii(uri)} is not in the signer's attestation store",
        )
        _not_evaluated(audit, "not evaluated (earlier failure)")
        return None, False
    try:
        prefix = verifier.named_prefix(summary)
    except ValueError:
        prefix = ""
    # The receipt's own list has the paths as the factory saw them.
    local = {path.removeprefix(prefix): sides for path, sides in files.items()}
    receipt, failure = verifier.inspect_statements(
        [*statements, summary], changes=verifier.change_list(local)
    )
    _structural(audit, receipt, failure)
    if failure is not None:
        return receipt, False
    try:
        matched, detail, notes, facts = changes.bind(
            change, str(receipt.facts["subjectPrefix"]), receipt
        )
    except (changes.ChangeUnavailable, OSError, ValueError) as exc:
        audit.incomplete("Outputs", f"the PR change could not be read ({_ascii(exc)})")
        return receipt, True
    audit.facts["change"] = {**facts, "bound": matched}
    if matched:
        audit.rows["Outputs"] = Row(
            "Outputs", "pass", _ascii(detail), [*notes, audit.rows["Outputs"].detail]
        )
    else:
        audit.fail("Outputs", _ascii(detail), notes)
    return receipt, True


def _delivered(
    audit: Audit,
    change: changes.Change,
    rules: policies.FactoryPolicy,
    digest: str,
    count: int,
    run: identities.Runner | None,
) -> bool:
    """Does a factory attestation about this very change exist? If not, settle the audit.

    A PR without one is not a factory delivery, or not as it was signed: it fails
    (exit 1) with a message that says how such PRs are merged. A lookup that fails
    is INCOMPLETE (exit 2). Either way the result is never a pass.
    """
    default = identities.repository(change.root)
    repositories = list(dict.fromkeys(signer.repo or default for signer in rules.signers))
    facts: dict[str, object] = {
        "factory": False,
        "changeList": digest,
        "changedFiles": count,
        "repositories": [repo for repo in repositories if repo],
    }
    audit.facts["delivery"] = facts
    if not count:
        audit.fail("Outputs", f"{change.pull.label} changes no files")
        _not_evaluated(audit, "not evaluated (earlier failure)")
        return False
    unavailable: list[str] = []
    for repo in repositories:
        if repo is None:
            unavailable.append("a signer has no repository to look up attestations in")
            continue
        status, reason = identities.carries(digest, repo, run)
        if status == "factory":
            facts.update(factory=True, repository=repo)
            return True
        if status == "unavailable":
            unavailable.append(f"{repo}: {reason}")
    if unavailable:
        audit.incomplete(
            "Identity",
            "attestations could not be looked up",
            [_ascii(note) for note in unavailable[:5]],
        )
        _not_evaluated(audit, "not evaluated (attestations not looked up)")
        return False
    where = ", ".join(facts["repositories"]) or "no repository"
    audit.fail(
        "Identity",
        f"not a factory delivery: nothing signed in {where} is about exactly this change "
        f"of {count} file{'s' if count != 1 else ''}",
    )
    audit.reason = NOT_FACTORY
    _not_evaluated(audit, "not evaluated (not a factory delivery)")
    return False


def to_json(audit: Audit) -> str:
    return json.dumps(
        {
            "schema": SCHEMA,
            "receipt": audit.receipt,
            "selection": audit.selection,
            "result": audit.result,
            "exitCode": audit.exit_code,
            "reason": audit.reason,
            "assurance": audit.assurance,
            "signed": audit.signer is not None,
            "rows": [
                {"name": row.name, "status": row.status, "detail": row.detail, "notes": row.notes}
                for row in (audit.rows[name] for name in DISPLAY)
            ],
            "facts": audit.facts,
        },
        indent=2,
        sort_keys=False,
        ensure_ascii=True,
    )


def to_sarif(audit: Audit) -> str:
    """SARIF 2.1.0 for GitHub code scanning: one result per failing or warning row."""
    from apmx.version import get_version

    location = {
        "physicalLocation": {"artifactLocation": {"uri": PurePosixPath(audit.receipt).as_posix()}}
    }
    results = [
        {
            "ruleId": f"apmx-audit/{row.name.lower()}",
            "level": SARIF_LEVELS[row.status],
            "message": {"text": " ".join([row.detail, *row.notes])},
            "locations": [location],
        }
        for row in (audit.rows[name] for name in DISPLAY if name in audit.rows)
        if row.status in SARIF_LEVELS
    ]
    if audit.result == "error":
        results.append(
            {
                "ruleId": "apmx-audit/receipt",
                "level": "error",
                "message": {"text": audit.reason or "no receipt"},
                "locations": [location],
            }
        )
    rules = [
        {
            "id": f"apmx-audit/{name.lower()}",
            "name": name,
            "shortDescription": {"text": f"apmx audit {name} row"},
            "helpUri": "https://github.com/danielmeppiel/apmx/blob/main/docs/audit.md#rows",
        }
        for name in (*DISPLAY, "Receipt")
    ]
    return json.dumps(
        {
            "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
            "version": "2.1.0",
            "runs": [
                {
                    "tool": {
                        "driver": {
                            "name": "apmx audit",
                            "version": get_version(),
                            "informationUri": "https://github.com/danielmeppiel/apmx",
                            "rules": rules,
                        }
                    },
                    "results": results,
                    "properties": {"result": audit.result, "exitCode": audit.exit_code},
                }
            ],
        },
        indent=2,
        ensure_ascii=True,
    )


def _color_enabled() -> bool:
    return "NO_COLOR" not in os.environ and sys.stdout.isatty()


def to_text(audit: Audit, *, color: bool = False) -> str:
    def mark(status: str) -> str:
        symbol = SYMBOLS[status]
        if color and COLORS[status]:
            return click.style(symbol, fg=COLORS[status], bold=status == "fail")
        return symbol

    contracts = audit.facts.get("contracts")
    header = f"Receipt   {_ascii(audit.receipt)}"
    if audit.selection:
        header += f"   ({_ascii(audit.selection)})"
    if isinstance(contracts, int):
        header += f"   {contracts} contract{'s' if contracts != 1 else ''}"
    lines = [header + ("   signed" if audit.signer else "   unsigned"), ""]
    for name in DISPLAY:
        row = audit.rows[name]
        lines.append(f"{mark(row.status)} {name:<13} {row.detail}")
        lines.extend(f"{'':<18}{note}" for note in row.notes)
    lines.append("")
    if audit.result == "valid":
        lines.append(f"{mark('pass')} VALID   ({audit.assurance})")
    elif audit.result == "invalid" and audit.reason == NOT_FACTORY:
        lines.append(f"{mark('fail')} {NOT_FACTORY}")
    elif audit.result == "invalid":
        lines.append(f"{mark('fail')} INVALID   {audit.reason}")
    else:
        lines.append(f"{mark('warn')} INCOMPLETE   {audit.reason}")
        lines.append(
            "             Not a pass: the receipt could not be fully audited (exit 2). "
            "--offline skips dependencies explicitly."
        )
    return "\n".join(lines)


AUDIT_HELP = (
    "Verify a factory delivery: integrity (intact and well-formed against the pinned "
    "standards schemas), factory definition, checks, dependencies, revocation, outputs "
    "and identity.\n\n"
    "With no arguments it picks what to audit for you. Locally: the newest COMPLETE "
    "run's receipt.intoto.jsonl under ./.apm/, with its outputs/ re-hashed. In a GitHub "
    "pull request, which carries code only: the list of its changed files (merge-base..head), "
    "with their modes and SHA-256 before and after, is looked up by its own SHA-256 in the "
    "attestation store of the policy's factories.signers. A PASSED verification summary from "
    "an allowed signer must be about exactly this list; it binds the receipt statements by "
    "digest. No file the PR touches may have changed on the PR base since. If nothing is signed "
    "about the PR as it is, its earlier commits are tried, to accept what still is exactly as "
    "signed or to name the files that aren't. Otherwise it fails as not a factory delivery: the "
    "check only passes "
    "factory deliveries. RECEIPT is the offline route: "
    "a receipt.intoto.jsonl (or its run directory), with --outputs DIR.\n\n"
    "The organization's apm-policy.yml always applies. The repository's apm-policy.yml "
    "(the PR base copy in a PR) and --policy can only make it stricter. "
    "The `factories` section (apmx's own) adds the Factory, Revocation and Identity "
    "rules; APM's keys are enforced by APM. The Policy row names every policy in force.\n\n"
    "Dependencies are audited by the bundled pinned APM: the receipt's inline apm.yml and "
    "apm.lock.yaml are reinstalled with `apm install --frozen` in a temporary project "
    "and checked with `apm audit --ci`.\n\n"
    "--explain [factory|stages|checks|dependencies|outputs] prints what a receipt records "
    "(factory includes the standards it conforms to); "
    "--export abom writes its CycloneDX 1.5 inventory as a standalone file.\n\n"
    "Exit codes: 0 valid; 1 invalid or policy failure; 2 usage error, missing or "
    "ambiguous receipt, missing list of changes, unloadable policy, or dependencies or signatures that could not be "
    "checked (network/auth); use --offline to skip them."
)


def _select(
    receipt: Path | None,
    cwd: Path,
    pull: changes.PullRequest | None,
    commits: tuple[str, str, str, str] | None = None,
) -> tuple[Path | None, str, str | None, changes.Change | None, str]:
    """Return (bundle or None for the PR gate, display, selection note, PR change, prefix)."""
    change = None
    root = policies.repository_root(cwd)
    if commits is not None:
        repository, base, head, prefix = commits
        try:
            change = changes.Change.load(
                Path(repository), changes.PullRequest(base, head, name="The branch")
            )
        except changes.ChangeUnavailable as exc:
            raise ReceiptMissing(f"The change is unavailable: {_ascii(exc)}") from exc
        return receipt, str(receipt), None, change, prefix
    if pull is not None:
        try:
            change = changes.Change.load(root, pull)
        except changes.ChangeUnavailable as exc:
            raise ReceiptMissing(f"{pull.label} change unavailable: {_ascii(exc)}") from exc
    if receipt is not None:
        bundle = receipt / verifier.BUNDLE if receipt.is_dir() else receipt
        prefix = changes.workspace_prefix(bundle, root) if change else None
        return bundle, str(receipt), None, change, prefix or ""
    if change is not None:
        return None, f"attestations for {pull.label}", None, change, ""
    latest = changes.latest_local(cwd)
    if latest is None:
        raise ReceiptMissing(
            f"No receipt under ./.apm/: run a factory first (every COMPLETE run writes "
            f"{verifier.BUNDLE}), or pass RECEIPT."
        )
    path, count = latest
    note = "newest COMPLETE run" if count == 1 else f"newest of {count} COMPLETE runs"
    return path, changes.relative_display(path, cwd), note, None, ""


def _read_only(bundle: Path, explain: str | None, export: str | None, output: Path | None) -> int:
    """--explain / --export: only for a bundle that verifies structurally."""
    receipt, failure = verifier.inspect(bundle)
    if failure is not None:
        missing = isinstance(failure, verifier.Missing)
        click.echo(f"[{'!' if missing else 'x'}] {failure.row}: {_ascii(failure)}", err=True)
        return EXIT_UNAVAILABLE if missing else EXIT_INVALID
    if export is not None:
        raw = explanation.export_abom(receipt)
        if output is None:
            click.echo(raw.decode("ascii"), nl=False)
        else:
            if output.exists() or output.is_symlink():
                raise click.UsageError(f"{output} exists; refusing to overwrite it.")
            output.write_bytes(raw)
            click.echo(f"[+] CycloneDX 1.5 inventory written to {_ascii(output)}")
        return EXIT_VALID
    click.echo(explanation.explain(receipt, explain or "all"))
    return EXIT_VALID


@click.command(
    name="audit",
    help=AUDIT_HELP,
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.argument("receipt", required=False, type=click.Path(path_type=Path), metavar="[RECEIPT]")
@click.option(
    "--outputs",
    type=click.Path(path_type=Path),
    metavar="DIR",
    help="Re-hash the delivered files in DIR against the receipt (offline route).",
)
@click.option(
    "--change",
    "commits",
    nargs=4,
    metavar="REPOSITORY BASE HEAD PREFIX",
    help=(
        "RECEIPT must list exactly the files that differ between two commits of a Git "
        "repository, bare or not, with their bytes there. PREFIX is the directory RECEIPT's "
        "paths are in: '' or dir/."
    ),
)
@click.option(
    "--policy",
    metavar="SOURCE",
    help=(
        "Apply this policy too: owner/repo, an https:// URL or an apm-policy.yml file. "
        "`org` requires that the organization has one."
    ),
)
@click.option(
    "--offline",
    is_flag=True,
    help=(
        "Do not launch APM or use the network: dependencies, signatures and org policy are "
        "reported as not checked. Only a local policy file is read."
    ),
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["text", "json", "sarif"]),
    default="text",
    show_default=True,
    help="Output format; json and sarif are for CI.",
)
@click.option(
    "--explain",
    type=click.Choice([*explanation.TOPICS, "all"]),
    is_flag=False,
    flag_value="all",
    default=None,
    help="Print what the receipt records (default: all topics) instead of auditing it.",
)
@click.option(
    "--export",
    type=click.Choice(["abom"]),
    default=None,
    help="Write the receipt's CycloneDX 1.5 inventory (stdout, or -o FILE).",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(path_type=Path),
    default=None,
    metavar="FILE",
    help="With --export: the file to write.",
)
@click.pass_context
def audit_command(
    ctx: click.Context,
    receipt: Path | None,
    outputs: Path | None,
    commits: tuple[str, str, str, str] | None,
    policy: str | None,
    offline: bool,
    output_format: str,
    explain: str | None,
    export: str | None,
    output: Path | None,
) -> None:
    cwd = Path.cwd()
    if offline and policy:
        candidate = Path(policy).expanduser()
        if not (candidate if candidate.is_absolute() else cwd / candidate).is_file():
            raise click.UsageError(
                "--offline can only read a local --policy file; org, owner/repo and URLs need "
                "the network."
            )
    if commits is not None and (receipt is None or outputs is not None):
        raise click.UsageError("--change needs RECEIPT and excludes --outputs.")
    if output is not None and export is None:
        raise click.UsageError("-o/--output is only used with --export.")
    if explain is not None or export is not None:
        if receipt is None:
            latest = changes.latest_local(cwd)
            if latest is None:
                raise ReceiptMissing("No receipt under ./.apm/: pass RECEIPT.")
            bundle = latest[0]
        else:
            bundle = receipt / verifier.BUNDLE if receipt.is_dir() else receipt
        if not bundle.is_file():
            raise ReceiptMissing(f"No receipt at {_ascii(bundle)}.")
        ctx.exit(_read_only(bundle, explain, export, output))
    pull = changes.pull_request() if commits is None else None
    resolution = None
    try:
        path, display, selection, change, prefix = _select(receipt, cwd, pull, commits)
        resolution = policies.resolve(
            cwd,
            override=policy,
            offline=offline,
            base=pull and pull.base,
            remote=pull and pull.remote,
        )
        if path is None:
            result = run_gate(change, policy=resolution, offline=offline)
        else:
            local = selection is not None and outputs is None
            sibling = path.parent / verifier.OUTPUTS
            result = run_audit(
                path,
                outputs=sibling if local and sibling.is_dir() else outputs,
                policy=resolution,
                offline=offline,
                display=display,
                change=None if outputs is not None else change,
                exactly=commits is not None,
                prefix=prefix,
                selection=selection,
                base_ref=pull.base_ref if pull is not None else None,
            )
    except ReceiptMissing as exc:
        if output_format == "json":
            click.echo(
                json.dumps(
                    {
                        "schema": SCHEMA,
                        "receipt": _ascii(receipt) if receipt is not None else None,
                        "result": "error",
                        "exitCode": EXIT_UNAVAILABLE,
                        "reason": exc.message,
                    },
                    indent=2,
                )
            )
        elif output_format == "sarif":
            error = Audit(_ascii(receipt) if receipt is not None else ".apm", result="error")
            error.exit_code, error.reason = EXIT_UNAVAILABLE, exc.message
            click.echo(to_sarif(error))
        raise
    finally:
        if resolution is not None:
            resolution.cleanup()
    if output_format == "json":
        click.echo(to_json(result))
    elif output_format == "sarif":
        click.echo(to_sarif(result))
    else:
        color = _color_enabled()
        click.echo(to_text(result, color=color), color=color)
    ctx.exit(result.exit_code)
