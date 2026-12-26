"""Dependencies row: APM, the canonical owner of dependency trust, audits retained inputs.

APMX does not reimplement dependency trust. The receipt's provenance carries
the exact ``apm.yml`` and ``apm.lock.yaml`` used by the run inline, bound by
digest. They are staged into a fresh
temporary project, and the bundled pinned APM runs ``apm install --frozen``
followed by ``apm audit --ci``. APMX then confirms that the reinstall did not
change any recorded content hash, that selected skill bodies match the
receipt, and that the pinned APM derives the receipt's CycloneDX components
from the retained lock. No receipt code is executed: APM runs with scripts
disabled and without bin/ deployment, and the temporary project is removed.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from apmx.contracts.imports import read_project_manifest, resolve_installed_skills
from apmx.contracts.models import ContractError, ContractLimits, LeafContract, ProcessRequest
from apmx.contracts.process import left_running, supervise_process
from apmx.contracts.stream import safe_text
from apmx.deps.lockfile import LockFile
from apmx.utils.yaml_io import load_yaml_str

from . import verifier

PASS, WARN, FAIL, UNAVAILABLE = "pass", "warn", "fail", "unavailable"
_LOCK_NAMES = ("apm.lock.yaml", "apm.lock")
# `apm audit --ci` checks that run without any policy (APM 0.30.0-0.33.0). Any other check
# name proves that a policy was actually loaded and enforced.
_BASELINE_CHECKS = frozenset(
    {
        "lockfile-exists",
        "manifest-missing",
        "ref-consistency",
        "deployment-ledger-owners",
        "deployed-files-present",
        "no-orphaned-packages",
        "skill-subset-consistency",
        "config-consistency",
        "content-integrity",
        "includes-consent",
        "drift",
    }
)
_OUTPUT_BYTES = 8 * 1024 * 1024
_DIAGNOSTIC_BYTES = 64 * 1024


@dataclass
class Dependencies:
    status: str
    detail: str
    notes: list[str] = field(default_factory=list)
    facts: dict[str, object] = field(default_factory=dict)


def _retained(receipt: verifier.Receipt, name: str) -> bytes | None:
    """An APM file the provenance carries inline (bound by its digest)."""
    return receipt.apm_files.get(name)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _dependencies(count: int) -> str:
    return f"{count} APM {'dependency' if count == 1 else 'dependencies'}"


def _own(projected: list[dict], recorded: list[dict] | None) -> list[str]:
    """The lock's packages that a packaged factory's definition leaves out."""
    return [
        "/".join(filter(None, (item["repository"], item["virtualPath"]))) or str(item["name"])
        for item in projected
        if recorded is not None and item not in recorded
    ]


def project_packages(receipt: verifier.Receipt) -> list[str]:
    """Packages of the project that the run's lock names and that the factory doesn't use."""
    from apmx.contracts.evidence import lock_dependencies

    raw = next(filter(None, (_retained(receipt, name) for name in _LOCK_NAMES)), None)
    if raw is None or receipt.definition is None:
        return []
    try:
        lock = LockFile.from_yaml(raw.decode("utf-8"))
    except (ValueError, TypeError, KeyError):
        return []  # The Dependencies row says that it is malformed.
    return _own(lock_dependencies(lock), receipt.definition.get("resolvedDependencies", []))


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


class _Bounded:
    def __init__(self) -> None:
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.overflow = False
        self.left = ""

    def __call__(self, stream: str, chunk: bytes) -> None:
        if stream == "stdout":
            if len(self.stdout) + len(chunk) > _OUTPUT_BYTES:
                self.overflow = True
            else:
                self.stdout.extend(chunk)
        else:
            self.stderr.extend(chunk)
            del self.stderr[:-_DIAGNOSTIC_BYTES]


def _policy_diagnostic(capture: _Bounded) -> str:
    for line in bytes(capture.stderr).decode("utf-8", errors="replace").splitlines():
        if "policy" in line.lower() or "enforcement skipped" in line.lower():
            text = line.strip().removeprefix("[!]").strip().split(" (set policy.", 1)[0]
            text = safe_text(text.removesuffix("; enforcement skipped"), limit=200)
            return text.encode("ascii", errors="replace").decode("ascii")
    return "APM reported no policy checks"


def _last_line(capture: _Bounded) -> str:
    if capture.left:
        return capture.left.rstrip(".").encode("ascii", errors="replace").decode("ascii")
    lines = [
        line.strip()
        for line in (bytes(capture.stderr) + b"\n" + bytes(capture.stdout))
        .decode("utf-8", errors="replace")
        .splitlines()
        if line.strip()
    ]
    if not lines:
        return "no diagnostic output"
    errors = [line.removeprefix("[x]").strip() for line in lines if line.startswith("[x]")]
    text = errors[0] if errors else lines[-1]
    return safe_text(text, limit=200).encode("ascii", errors="replace").decode("ascii")


def _run(
    argv: list[str], cwd: Path, env: Mapping[str, str], limits: ContractLimits
) -> tuple[bool, int | None, _Bounded]:
    capture = _Bounded()
    observed = supervise_process(
        ProcessRequest(tuple(argv), cwd, math.inf, env=env),
        on_bytes=capture,
        limits=limits,
    )
    capture.left = left_running(observed, "APM command").strip()
    finished = (
        not observed.stop_reason
        and not observed.error
        and observed.cleanup_confirmed
        and not capture.overflow
    )
    return finished, observed.returncode, capture


def _hashes(lock_raw: bytes) -> dict[str, tuple]:
    """Content identities APM records per dependency; other lock fields may legitimately vary."""
    data = load_yaml_str(lock_raw.decode("utf-8")) or {}
    result = {}
    for entry in data.get("dependencies") or []:
        key = entry.get("local_path") or entry.get("repo_url") or entry.get("name")
        result[str(key)] = (
            entry.get("resolved_commit"),
            entry.get("content_hash"),
            entry.get("resolved_hash"),
        )
    return result


def _deployed(lock_raw: bytes) -> tuple[dict[str, frozenset], dict[str, str]]:
    """Deployed file hashes by path, with an owning dependency for diagnostics.

    APM 0.33.0 may attribute a skill shared by a package and its transitive local
    dependency to a different owner on frozen replay; the deployed bytes, not the
    ledger owner, are the content identity.
    """
    data = load_yaml_str(lock_raw.decode("utf-8")) or {}
    hashes: dict[str, set] = {}
    owners: dict[str, str] = {}
    for entry in data.get("dependencies") or []:
        key = str(entry.get("local_path") or entry.get("repo_url") or entry.get("name"))
        for path, digest in (entry.get("deployed_file_hashes") or {}).items():
            hashes.setdefault(str(path), set()).add(digest)
            owners.setdefault(str(path), key)
    return {path: frozenset(values) for path, values in hashes.items()}, owners


def _drifted(recorded: bytes, reinstalled: bytes) -> list[str]:
    """Dependencies whose recorded identity or deployed bytes changed on frozen replay."""
    before, after = _hashes(recorded), _hashes(reinstalled)
    changed = {key for key in before if after.get(key) != before[key]}
    files_before, owners = _deployed(recorded)
    files_after, owners_after = _deployed(reinstalled)
    changed.update(
        owners.get(path) or owners_after[path]
        for path in files_before.keys() | files_after.keys()
        if files_before.get(path) != files_after.get(path)
    )
    return sorted(changed)


def _imported(stage: Path, name: str, limits: ContractLimits) -> set[tuple]:
    """What a contract that imports ``name`` gets from the reinstalled packages, as a run does."""
    contract = LeafContract(stage, "", "", (), "", (), imports=(name,))
    try:
        manifest, _, _ = read_project_manifest(stage, limits)
        skills, _ = resolve_installed_skills(contract, stage, manifest, limits=limits)
    except ContractError:
        return set()
    return {
        (item.source_digest, item.resolved_commit, item.verified_package_hash) for item in skills
    }


def _components(raw: bytes) -> list[str]:
    bom = json.loads(raw)
    return sorted(
        json.dumps(item, sort_keys=True, separators=(",", ":"))
        for item in bom.get("components", [])
    )


def apm_env() -> dict[str, str]:
    """The bundled APM's environment. No variable may switch off the policies it is asked for."""
    from apmx.install import apm_backend

    env = apm_backend.backend_child_env(dict(os.environ))
    for name in ("APM_POLICY_DISABLE", "FORCE_COLOR", "CLICOLOR_FORCE", "PY_COLORS"):
        env.pop(name, None)
    env.update(NO_COLOR="1", TERM="dumb", COLUMNS="4096")
    return env


def _adopt_origin(stage: Path, origin: str) -> None:
    """Give the temporary project the audited origin, for a policy that ``extends: org``."""
    import subprocess

    for argv in (["git", "init", "--quiet"], ["git", "remote", "add", "origin", origin]):
        try:
            subprocess.run(argv, cwd=stage, capture_output=True, check=False, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return


def audit_dependencies(
    receipt: verifier.Receipt,
    *,
    policies: Mapping[str, str],
    offline: bool,
    limits: ContractLimits | None = None,
    origin: str | None = None,
) -> Dependencies:
    """Delegate dependency trust to the bundled pinned APM; never pass silently.

    ``policies`` maps each policy in force to its source. APM 0.33.0 applies only the
    one it is given, so it audits once for each, and all must pass.
    """
    from apmx.contracts.evidence import lock_dependencies
    from apmx.install import apm_backend

    limits = limits or ContractLimits()
    definition = receipt.definition
    recorded = definition.get("resolvedDependencies", []) if definition is not None else None
    lock_name = next((name for name in _LOCK_NAMES if _retained(receipt, name) is not None), None)
    if lock_name is None:
        if recorded or (recorded is None and receipt.bom.get("components")):
            return Dependencies(
                FAIL,
                f"receipt lists {_dependencies(len(recorded))} but retains no APM lock",
            )
        if receipt.bom.get("components"):
            return Dependencies(FAIL, "CycloneDX lists components but no APM lock was retained")
        return Dependencies(
            PASS, "0 APM dependencies   nothing to audit", facts={"apmDependencies": 0}
        )
    lock_raw = _retained(receipt, lock_name)
    manifest = _retained(receipt, "imports-apm.yml") or _retained(receipt, "apm.yml")
    inventory_manifest = _retained(receipt, "apm.yml")
    if manifest is None or inventory_manifest is None:
        return Dependencies(FAIL, "the retained APM lock has no retained apm.yml")
    try:
        lock = LockFile.from_yaml(lock_raw.decode("utf-8"))
        projected = lock_dependencies(lock)
    except (ValueError, TypeError, KeyError, UnicodeDecodeError):
        return Dependencies(FAIL, "the retained APM lock is malformed")
    own = _own(projected, recorded)
    # Only for a packaged factory can the lock hold packages that are not the factory's.
    if recorded is not None and (
        len(own) + len(recorded) != len(projected)
        or own
        and not (recorded and receipt.facts.get("factoryPackage"))
    ):
        return Dependencies(FAIL, "the retained APM lock disagrees with the factory definition")
    count = len(projected)
    facts: dict[str, object] = {"apmDependencies": count}
    if count == 0:
        return Dependencies(PASS, "0 APM dependencies   nothing to audit", facts=facts)
    label = _dependencies(count)
    if own:
        facts["projectDependencies"] = own
        label += f" ({len(own)} only the project's)"
    if offline:
        return Dependencies(
            WARN,
            f"not audited (offline): {label}; retained lock matches the definition",
            facts={**facts, "apmAudit": "skipped-offline"},
        )
    try:
        executable = apm_backend.locate_backend()
        identity = apm_backend.backend_identity(executable)
    except ContractError as exc:
        return Dependencies(UNAVAILABLE, f"bundled APM unavailable: {exc}", facts=facts)
    facts["apmVersion"] = identity["version"]
    env = apm_env()
    notes: list[str] = []
    try:
        with TemporaryDirectory(prefix="apmx-audit-") as temporary:
            stage = Path(temporary).resolve()
            (stage / "apm.yml").write_bytes(manifest)
            (stage / lock_name).write_bytes(lock_raw)
            if policies and origin is not None:
                _adopt_origin(stage, origin)
            apm_backend._check_backend_version(executable, stage, env, limits)
            finished, code, capture = _run(
                [
                    str(executable),
                    "install",
                    "--frozen",
                    "--root",
                    str(stage),
                    "--only",
                    "apm",
                    "--target",
                    "agent-skills",
                    "--no-trust-bin",
                    "--no-policy",
                ],
                stage,
                env,
                limits,
            )
            if not finished or code != 0:
                return Dependencies(
                    UNAVAILABLE,
                    f"{label}: apm install --frozen could not reinstall them "
                    f"({_last_line(capture)})",
                    [
                        (
                            "Check network, authentication and package access; "
                            "use --offline to audit everything else."
                        )
                    ],
                    facts={**facts, "apmInstall": "failed"},
                )
            reinstalled = (stage / lock_name).read_bytes()
            drifted = _drifted(lock_raw, reinstalled)
            (stage / lock_name).write_bytes(lock_raw)
            if drifted:
                name = Path(drifted[0]).name or drifted[0]
                return Dependencies(
                    FAIL,
                    f"{label}: reinstalled content differs from the receipt ({name})",
                    facts={**facts, "drifted": [Path(item).name for item in drifted]},
                )
            for name in dict.fromkeys(binding["capability"] for binding in receipt.bindings):
                if _imported(stage, name, limits) != {
                    (binding["bodySha256"], binding["commit"], binding["packageHash"])
                    for binding in receipt.bindings
                    if binding["capability"] == name
                }:
                    return Dependencies(
                        FAIL,
                        f"{label}: reinstalled skill {name} does not "
                        "match the receipt's bodySha256",
                        facts=facts,
                    )
            exported = apm_backend.export_cyclonedx(
                inventory_manifest, lock_raw, expected_backend=identity, limits=limits
            )
            if _components(exported) != _components(json.dumps(receipt.bom).encode("utf-8")):
                return Dependencies(
                    FAIL,
                    f"{label}: CycloneDX components differ from what the pinned APM "
                    "derives from the retained lock",
                    facts=facts,
                )
            audit = [str(executable), "audit", "--ci", "--no-fail-fast", "-f", "json"]
            names: set[str] = set()
            failing: list[str] = []
            for policy, source in policies.items() or [(None, None)]:
                scope = ["--policy", source] if source else ["--no-policy"]
                finished, code, capture = _run([*audit, *scope], stage, env, limits)
                try:
                    report = json.loads(bytes(capture.stdout))
                    passed = report["passed"]
                    checks = [item for item in report["checks"] if isinstance(item, dict)]
                except (ValueError, KeyError, TypeError):
                    report = None
                if not finished or report is None or code not in (0, 1):
                    return Dependencies(
                        UNAVAILABLE,
                        f"{label}: apm audit --ci did not produce a result ({_last_line(capture)})",
                        facts={**facts, "apmAudit": "unavailable"},
                    )
                found = {str(item.get("name")) for item in checks}
                if policy and not found - _BASELINE_CHECKS:
                    return Dependencies(
                        UNAVAILABLE,
                        f"{label}: policy {safe_text(policy, limit=120)} was not enforced "
                        f"({_policy_diagnostic(capture)})",
                        ["A policy that cannot be loaded is never treated as a pass."],
                        facts={**facts, "apmAudit": "policy-not-enforced"},
                    )
                names |= found
                failed = [item for item in checks if not item.get("passed")]
                if not failed and (code != 0 or not passed):
                    failed = [{"name": "unreported", "message": "APM named no failing check"}]
                for item in failed:
                    name = safe_text(str(item.get("name")), limit=80)
                    note = f"{name}: {safe_text(str(item.get('message')), limit=160)}"
                    if policy and name not in _BASELINE_CHECKS:
                        note += f" [{safe_text(policy, limit=120)}]"
                    if name not in failing:
                        failing.append(name)
                    if note not in notes:
                        notes.append(note)
            facts["apmAudit"] = {
                "passed": not failing,
                "policies": list(policies),
                "checks": len(names),
                "failing": failing,
            }
            if failing:
                return Dependencies(
                    FAIL,
                    f"{label}   apm audit --ci{' --policy' if policies else ''}: "
                    f"{_plural(len(failing), 'failing check')} ({', '.join(failing)})",
                    notes,
                    facts=facts,
                )
            notes.append("installed bytes match CycloneDX inventory and recorded hashes")
            scope = "policy, content, lock, drift" if policies else "content, lock, drift"
            return Dependencies(
                PASS, f"{label}   apm audit --ci: clean ({scope})", notes, facts=facts
            )
    except ContractError as exc:
        return Dependencies(UNAVAILABLE, f"{label}: {exc}", facts=facts)
    except OSError:
        return Dependencies(
            UNAVAILABLE, f"{label}: the temporary audit project could not be used", facts=facts
        )
