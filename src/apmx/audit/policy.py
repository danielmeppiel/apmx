"""Policy for ``apmx audit``: the same ``apm-policy.yml``, an apmx-owned section.

There is one governance file, ``apm-policy.yml``. Every policy in force applies,
and each can only make the others stricter:

1. The organization's, always looked up in the policy repositories APM uses
   (``.github-private``, ``.github``, ``.apm``, ``_apm``) of the owner of the
   ``origin`` remote or, in a pull request, of the base repository GitHub names.
2. ``--policy SOURCE``, if given (``org``, ``owner/repo``, ``https://`` or a file).
   A policy that is named must load; ``org`` says that there must be one.
3. The repository's ``apm-policy.yml`` at the Git top level. In a pull request
   it is read from the PR **base** commit.

Each can follow ``extends:``. APM runs in an empty project that shares only the
origin, so nothing in the checkout, and no cached copy, takes part. Only a plain
"not found" means that there is no policy; any other failure is never a pass.

APM owns its own keys and enforces them in the Dependencies row (``apm audit
--ci --policy``, once per policy). apmx owns exactly one top-level section, ``factories``, and
reads it from the raw documents itself; it never reads or reinterprets APM's
keys (except top-level ``enforcement: off`` and ``extends``). The bundled APM
is reused only to locate the policy and to say whether it loads
(``apm policy status --json``). APM 0.33.0 warns that ``factories`` is an
unknown top-level key; that is expected and harmless. It also reports a policy
whose only section is ``factories`` as ``empty``.

``factories`` rules are gate rules: a violation is exit 1 unless
``factories.enforcement: warn`` stages a rollout. APM's top-level
``enforcement: warn`` does not soften them. ``enforcement: off`` disables them,
and the audit says so, but never for another policy in force.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import astuple, dataclass, field
from itertools import chain
from pathlib import Path

from .identity import GITHUB_REMOTE

POLICY_FILE = "apm-policy.yml"
NOT_FOUND, NOT_CHECKED = "not found", "not checked (offline)"
# Where APM looks for an organization's policy, in its order.
ORGANIZATION_REPOSITORIES = (".github-private", ".github", ".apm", "_apm")
FACTORY_ENFORCEMENT = ("warn", "block")
_TOP_ENFORCEMENT = ("off", "warn", "block")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_GIT_SHA = re.compile(r"[0-9a-fA-F]{40}")
_ALLOW = re.compile(r"(?:(?P<name>[^@\s]+)@)?sha256:(?P<digest>[0-9a-f]{64})|(?P<pattern>[^@\s]+)")
_WORKFLOW = re.compile(
    r"(?P<workflow>(?:[A-Za-z0-9.-]+/)?[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/\.github/workflows/"
    r"[A-Za-z0-9_.-]+\.ya?ml)(?:@(?P<ref>[^\s@]+))?"
)
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_FACTORY_KEYS = {"allow", "require_signed", "signers", "revoked", "enforcement"}
_SIGNER_KEYS = {"workflow", "repo", "ref", "workflow_sha"}
_SOURCE_REF = re.compile(r"refs/[^\s@]+")
_LOADED = {"found", "empty"}
_RAW_BYTES = 1024 * 1024
_MAX_CHAIN = 5


class PolicyError(ValueError):
    """A policy that exists but cannot be used: never a pass."""


@dataclass(frozen=True)
class Signer:
    """A workflow allowed to sign receipts, optionally pinned to a ref (``x.yml@refs/tags/v1``).

    ``repo`` is the repository the factory ran in, where its attestations are
    stored; it defaults to the repository being audited. ``workflow_sha`` pins
    the signer workflow's immutable Git object: the certificate's Build Signer
    Digest (``job_workflow_sha``). A ref alone is mutable: a tag or branch can move.

    ``source_ref`` (``ref:`` in the file) is the branch or tag of ``repo`` that
    must have called the workflow. Without it, only the base branch of a pull
    request in ``repo`` itself is trusted.
    """

    workflow: str
    ref: str | None = None
    repo: str | None = None
    workflow_sha: str | None = None
    source_ref: str | None = None

    def allows(self, other: Signer) -> bool:
        """True when every receipt ``other`` accepts is also accepted by this entry."""
        return (
            # GitHub ignores case in names, and so does the signature check.
            self.workflow.lower() == other.workflow.lower()
            and (self.repo or "").lower() == (other.repo or "").lower()
            # Not "any" when unset, so a child can't add one either.
            and self.source_ref == other.source_ref
            and self.ref in (None, other.ref)
            and self.workflow_sha in (None, other.workflow_sha)
        )


@dataclass(frozen=True)
class Revoked:
    """Capability content revoked by incident response: exact ``purl`` and ``bodySha256``."""

    purl: str
    body_sha256: str


@dataclass(frozen=True)
class FactoryPolicy:
    """The merged ``factories`` sections of every policy in force."""

    source: str
    enforcement: str = "block"
    allow: tuple[tuple[str | None, str], ...] | None = None
    unpinned: tuple[str, ...] = ()
    require_signed: bool = False
    signers: tuple[Signer, ...] | None = None
    revoked: tuple[Revoked, ...] = ()
    present: bool = False

    @property
    def rules(self) -> bool:
        return bool(self.allow is not None or self.require_signed or self.signers or self.revoked)


@dataclass
class Resolution:
    """The policies in force: ``none``, ``found`` or ``unloadable``.

    ``gap`` is set when a policy may apply that could not be seen: ``warn``, or
    ``incomplete`` when the audit must not pass without it.
    """

    status: str
    detail: str
    policy: FactoryPolicy | None = None
    apm_policies: dict[str, str] = field(default_factory=dict)
    origin: str | None = None
    gap: str | None = None
    notes: list[str] = field(default_factory=list)
    facts: dict[str, object] = field(default_factory=dict)
    _temporary: tempfile.TemporaryDirectory | None = None

    @property
    def applies(self) -> bool:
        return self.policy is not None and self.policy.enforcement != "off"

    def cleanup(self) -> None:
        if self._temporary is not None:
            self._temporary.cleanup()
            self._temporary = None


# --------------------------------------------------------------------------- parsing


def document_keys(text: str, label: str) -> dict:
    """Read apmx's ``factories`` section, plus ``extends`` and ``enforcement``, from raw YAML.

    A typo such as ``require_sigend`` must never silently drop a requirement,
    so unknown keys inside ``factories`` and malformed digests make the whole
    policy unusable (fail closed). APM's own keys are never read.
    """
    from apmx.utils.yaml_io import load_yaml_str

    try:
        data = load_yaml_str(text)
    except Exception as exc:
        raise PolicyError(f"{label}: not valid YAML ({type(exc).__name__})") from exc
    data = {} if data is None else data
    if not isinstance(data, dict):
        raise PolicyError(f"{label}: a policy must be a YAML mapping")
    result: dict[str, object] = {}
    top = data.get("enforcement")
    if top is False:  # YAML 1.1 reads a bare `off` as false
        top = "off"
    if top in _TOP_ENFORCEMENT:
        result["top_enforcement"] = top
    extends = data.get("extends")
    if extends is not None:
        if not isinstance(extends, str) or not extends.strip():
            raise PolicyError(f"{label}: extends must be a string")
        result["extends"] = extends.strip()
    if data.get("factories") is not None:
        result.update(factories_section(data["factories"], label))
    return result


def _strings(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise PolicyError(f"{where} must be a list of non-empty strings")
    return tuple(value)


def factories_section(value: object, label: str) -> dict:
    """Validate one ``factories`` mapping; ``null`` lists mean no opinion, ``[]`` means none."""
    if not isinstance(value, dict):
        raise PolicyError(f"{label}: factories must be a mapping")
    unknown = sorted(set(map(str, value)) - _FACTORY_KEYS)
    if unknown:
        raise PolicyError(
            f"{label}: unknown key factories.{unknown[0]} "
            "(expected allow, require_signed, signers, revoked, enforcement)"
        )
    result: dict[str, object] = {"present": True}
    enforcement = value.get("enforcement")
    if enforcement is not None:
        if enforcement not in FACTORY_ENFORCEMENT:
            raise PolicyError(f"{label}: factories.enforcement must be block or warn")
        result["enforcement"] = enforcement
    if value.get("allow") is not None:
        entries, unpinned = [], []
        for item in _strings(value["allow"], f"{label}: factories.allow"):
            match = _ALLOW.fullmatch(item)
            if match is None or (match.group("pattern") and "sha256:" in item):
                raise PolicyError(
                    f"{label}: factories.allow entry {item!r} must be "
                    "<package pattern>[@sha256:<definition digest, 64 lowercase hex>]"
                )
            if match.group("pattern"):
                unpinned.append(match.group("pattern"))
            else:
                entries.append((match.group("name"), match.group("digest")))
        result["allow"] = tuple(entries)
        result["unpinned"] = tuple(unpinned)
    if "require_signed" in value:
        if not isinstance(value["require_signed"], bool):
            raise PolicyError(f"{label}: factories.require_signed must be true or false")
        result["require_signed"] = value["require_signed"]
    if value.get("signers") is not None:
        if not isinstance(value["signers"], list):
            raise PolicyError(f"{label}: factories.signers must be a list")
        signers = []
        for index, item in enumerate(value["signers"]):
            where = f"{label}: factories.signers[{index}]"
            if (
                not isinstance(item, dict)
                or "workflow" not in item
                or set(map(str, item)) - _SIGNER_KEYS
            ):
                raise PolicyError(
                    f"{where} must be a mapping of workflow and optional repo, ref and workflow_sha"
                )
            match = _WORKFLOW.fullmatch(str(item["workflow"]))
            if not isinstance(item["workflow"], str) or match is None:
                raise PolicyError(
                    f"{where}.workflow must be owner/repo/.github/workflows/<file>.yml[@<ref>]"
                )
            repo = item.get("repo")
            if repo is not None and (not isinstance(repo, str) or not _REPO.fullmatch(repo)):
                raise PolicyError(f"{where}.repo must be owner/repo")
            source_ref = item.get("ref")
            if source_ref is not None and (
                not isinstance(source_ref, str) or not _SOURCE_REF.fullmatch(source_ref)
            ):
                raise PolicyError(f"{where}.ref must be a full ref, such as refs/heads/main")
            ref, sha = match.group("ref"), item.get("workflow_sha")
            if sha is not None and (not isinstance(sha, str) or not _GIT_SHA.fullmatch(sha)):
                raise PolicyError(f"{where}.workflow_sha must be a 40-hex Git SHA")
            # `x.yml@<40-hex>` is the same pin as `workflow_sha`, so both spellings merge as one.
            if ref is not None and _GIT_SHA.fullmatch(ref):
                if sha is not None and sha.lower() != ref.lower():
                    raise PolicyError(f"{where}: workflow @{ref} and workflow_sha differ")
                ref, sha = None, ref
            sha = None if sha is None else sha.lower()
            signers.append(Signer(match.group("workflow"), ref, repo, sha, source_ref))
        result["signers"] = tuple(signers)
    if value.get("revoked") is not None:
        if not isinstance(value["revoked"], list):
            raise PolicyError(f"{label}: factories.revoked must be a list")
        revoked = []
        for index, item in enumerate(value["revoked"]):
            where = f"{label}: factories.revoked[{index}]"
            if not isinstance(item, dict) or set(map(str, item)) != {"purl", "bodySha256"}:
                raise PolicyError(f"{where} must be a mapping of exactly purl and bodySha256")
            purl, body = item["purl"], item["bodySha256"]
            if not isinstance(purl, str) or not purl.startswith("pkg:"):
                raise PolicyError(f"{where}.purl must be a package URL (pkg:...)")
            # fullmatch, not match with "$": "$" also matches before a trailing newline.
            if not isinstance(body, str) or not _SHA256.fullmatch(body):
                raise PolicyError(f"{where}.bodySha256 must be 64 lowercase hex characters")
            revoked.append(Revoked(purl, body))
        result["revoked"] = tuple(revoked)
    return result


def merge(documents: Iterable[dict], *, source: str) -> FactoryPolicy:
    """Merge every policy in force, with what each extends, tighten-only; order-independent.

    ``allow`` and ``signers`` intersect across the levels that set them,
    ``require_signed`` ORs, ``revoked`` unions, and ``factories.enforcement``
    is ``block`` unless every level that sets it says ``warn``. A signer entry
    is kept only if every level has an entry that allows it (same workflow and
    repo and calling ref, and no ref or ``workflow_sha`` it lacks), so a child can pin a signer
    its parent lists unpinned but never unpin one. Top-level
    ``enforcement: off`` (APM's switch) disables the rules only when every level
    that has a ``factories`` section or sets the switch says ``off``.
    """
    allow: dict[str, str | None] | None = None
    unpinned: list[str] = []
    signer_levels: list[set[Signer]] = []
    revoked: list[Revoked] = []
    require_signed = present = False
    levels: list[str] = []
    top: list[str] = []
    for document in documents:
        present = present or bool(document.get("present"))
        if "top_enforcement" in document:
            top.append(str(document["top_enforcement"]))
        elif document.get("present"):
            top.append("block")  # silence must not let another level switch these rules off
        if document.get("present"):
            levels.append(str(document.get("enforcement", "block")))
        if "allow" in document:
            entries = {digest: name for name, digest in document["allow"]}
            allow = (
                entries
                if allow is None
                else {d: allow[d] or name for d, name in entries.items() if d in allow}
            )
            unpinned += [p for p in document.get("unpinned", ()) if p not in unpinned]
        if "signers" in document:
            signer_levels.append(set(document["signers"]))
        require_signed = require_signed or bool(document.get("require_signed"))
        revoked += [r for r in document.get("revoked", ()) if r not in revoked]
    signers: set[Signer] | None = None
    if signer_levels:
        candidates = set().union(*signer_levels)
        signers = {
            entry
            for entry in candidates
            if all(any(rule.allows(entry) for rule in level) for level in signer_levels)
        }
    enforcement = "block" if not levels or "block" in levels else "warn"
    if top and max(top, key=_TOP_ENFORCEMENT.index) == "off":
        enforcement = "off"
    return FactoryPolicy(
        source=source,
        enforcement=enforcement,
        allow=None if allow is None else tuple((name, d) for d, name in sorted(allow.items())),
        unpinned=tuple(unpinned),
        require_signed=require_signed,
        signers=None
        if signers is None
        else tuple(
            sorted(
                signers,
                key=lambda s: tuple(value or "" for value in astuple(s)),
            )
        ),
        revoked=tuple(revoked),
        present=present,
    )


# --------------------------------------------------------------------------- discovery


def _git(root: Path, *args: str) -> str | None:
    try:
        completed = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, check=False, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.decode("utf-8", errors="replace") if completed.returncode == 0 else None


def repository_root(cwd: Path) -> Path:
    top = _git(cwd, "rev-parse", "--show-toplevel")
    return Path(top.strip()) if top and top.strip() else cwd


def origin_remote(root: Path) -> str | None:
    url = _git(root, "remote", "get-url", "origin")
    return url.strip() or None if url else None


def _apm_status(root: Path, source: str | None) -> dict:
    """Ask the bundled APM where the policy is and whether APM can load it."""
    from apmx.contracts.models import ContractError, ContractLimits
    from apmx.install import apm_backend

    from .dependencies import _last_line, _run, apm_env

    try:
        executable = apm_backend.locate_backend()
    except ContractError as exc:
        raise PolicyError(f"bundled APM unavailable: {exc}") from exc
    env = apm_env()
    argv = [str(executable), "policy", "status", "--json"]
    if source is not None:
        argv += ["--policy-source", source]
    finished, code, capture = _run(argv, root, env, ContractLimits())
    try:
        report = json.loads(bytes(capture.stdout))
    except ValueError:
        report = None
    if not finished or code != 0 or not isinstance(report, dict):
        raise PolicyError(f"apm policy status did not produce a result ({_last_line(capture)})")
    return report


def _bare(ref: str) -> str:
    for prefix in ("file:", "url:", "org:", "repo:"):
        if ref.startswith(prefix):
            return ref[len(prefix) :]
    return ref


def _key(ref: str) -> str:
    """Equal for two spellings of the same policy."""
    ref = _bare(ref)
    if "://" in ref or Path(ref).is_absolute():
        return ref
    return ref.strip("/").lower().removeprefix("github.com/")


def _fetch(ref: str, url: str, headers: dict[str, str]) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "apmx-audit", **headers})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read(_RAW_BYTES + 1)
    except (urllib.error.URLError, OSError) as exc:
        raise PolicyError(f"could not read policy {ref} ({exc})") from exc
    if len(raw) > _RAW_BYTES:
        raise PolicyError(f"policy {ref} is larger than 1 MiB")
    return raw.decode("utf-8", errors="strict")


def _read_raw(ref: str, root: Path) -> tuple[str, str | None]:
    """One policy document and, from a github.com repository, the commit it was read at."""
    ref = _bare(ref)
    path = Path(ref).expanduser()
    candidate = path if path.is_absolute() else root / path
    if candidate.is_file():
        return candidate.read_text(encoding="utf-8"), None
    if ref.startswith("https://"):
        return _fetch(ref, ref, {}), None
    parts = [part for part in ref.split("/") if part]
    if len(parts) == 3 and parts[0].lower() == "github.com":
        parts = parts[1:]
    if len(parts) != 2 or not _REPO.fullmatch("/".join(parts)):
        raise PolicyError(
            f"apmx cannot read factories from policy {ref!r} yet "
            "(supported: files, https:// URLs and github.com owner/repo)"
        )
    from apmx.core.auth import AuthResolver

    api = f"https://api.github.com/repos/{parts[0]}/{parts[1]}"
    headers = {"X-GitHub-Api-Version": "2022-11-28"}
    token = AuthResolver().resolve("github.com").token  # as APM finds it
    if token:
        headers["Authorization"] = f"Bearer {token}"
    commit = _fetch(
        ref, f"{api}/commits/HEAD", {**headers, "Accept": "application/vnd.github.sha"}
    ).strip()
    if not _GIT_SHA.fullmatch(commit):
        raise PolicyError(f"could not read the commit of policy {ref}")
    url = f"{api}/contents/{POLICY_FILE}?ref={commit}"
    return _fetch(ref, url, {**headers, "Accept": "application/vnd.github.raw"}), commit


class PolicyReader:
    """Discovery seams: ``status`` asks the bundled APM, ``read`` fetches raw bytes.

    Both are injectable, so every default and fail-closed case is tested
    without network or APM.
    """

    def __init__(
        self,
        status: Callable[[Path, str | None], dict] | None = None,
        read: Callable[[str, Path], tuple[str, str | None]] | None = None,
    ) -> None:
        self.status = status if status is not None else _apm_status
        self.read = read if read is not None else _read_raw


@dataclass(frozen=True)
class _Loaded:
    """One policy in force. ``documents`` starts with its own and follows ``extends``."""

    label: str
    documents: list[dict]
    parents: list[str]
    apm: str | None  # what `apm audit --policy` needs; None when APM has no rules to enforce


def resolve(
    cwd: Path,
    *,
    override: str | None = None,
    offline: bool = False,
    base: str | None = None,
    remote: str | None = None,
    reader: PolicyReader | None = None,
) -> Resolution:
    """Find every policy in force. Never raises for policy problems.

    In a pull request, ``base`` is its base commit and ``remote`` its base
    repository, both from GitHub's event: the checkout's own remote may be a fork.
    """
    reader = reader or PolicyReader()
    root = repository_root(cwd)
    origin = origin_remote(root) if base is None else remote
    temporary = tempfile.TemporaryDirectory(prefix="apmx-policy-")
    tools = Path(temporary.name)
    _git(tools, "init", "--quiet")
    if origin is not None:
        _git(tools, "remote", "add", "origin", origin)
    loaded: list[_Loaded] = []
    notes: list[str] = []
    organization = gap = None
    label = "organization policy"
    try:
        if origin is None and base is not None:
            raise PolicyError("the pull request's event names no base repository")
        if origin is None:
            state = "no git origin"
            notes.append("no git origin, so no organization policy")
        elif offline:
            state, gap = NOT_CHECKED, "warn" if base is None else "incomplete"
            notes.append("--offline does not contact the network; its rules were not applied")
        else:
            organization, report, missing = _organization(
                reader, tools, origin, pull_request=base is not None
            )
            state = "found" if organization else NOT_FOUND
            if missing:
                gap = "warn"
                notes += _unseen(missing, organization)
            if organization is not None:
                name = _bare(organization)
                label = f"{name} (organization)"
                loaded.append(
                    _load(reader, tools, organization, name, "organization", organization, report)
                )
        sources: dict[str, tuple[str, str, str]] = {}
        if override is not None:
            label = f"{override} (--policy)"
            source = _named(override, cwd, root, base)
            if source != "org":
                sources[_key(source)] = (source, override, "--policy")
            elif organization is None:
                raise PolicyError("no organization policy found, or this token can't read it")
        kind = "repository" if base is None else f"repository, PR base {base[:12]}"
        label = f"{POLICY_FILE} ({kind})"
        source = _repository_policy(root, base, tools)
        if source is not None:
            sources.setdefault(_key(source), (source, POLICY_FILE, kind))
        if organization is not None:
            sources.pop(_key(organization), None)
        for source, name, kind in sources.values():
            label = f"{name} ({kind})"
            if not offline:
                loaded.append(_load(reader, tools, source, name, kind, organization))
                continue
            document = document_keys(reader.read(source, tools)[0], label)
            loaded.append(_Loaded(label, [document], [], None))
            if "extends" in document:
                gap = gap or "warn"
                notes.append(
                    f"{label}: extends {document['extends']} not resolved (offline); "
                    "its rules were not applied"
                )
    except (PolicyError, OSError, UnicodeDecodeError) as exc:
        temporary.cleanup()
        return _unloadable(label, exc)
    labels = [item.label for item in loaded]
    policy = merge(chain.from_iterable(p.documents for p in loaded), source=" + ".join(labels))
    shown = [f"organization policy {state}", *labels] if offline and origin else labels
    detail = " + ".join(shown) or "none found"
    if not loaded:
        notes.insert(0, f"no {POLICY_FILE} in {base[:12] if base else root.name or root}")
    elif policy.enforcement == "off":
        detail += "   factories off"
        notes.append("top-level enforcement: off disables factories rules")
    elif policy.present:
        detail += f"   factories enforcement {policy.enforcement}"
    else:
        detail += "   no factories section"
    for item in loaded:
        if item.parents:
            notes.append("extends " + " <- ".join([item.label, *item.parents]))
        if policy.present and policy.enforcement != "off":
            notes += [
                f"enforcement: off is ignored for factories in {name}: "
                "another policy in force keeps them on"
                for name, document in zip([item.label, *item.parents], item.documents, strict=False)
                if document.get("top_enforcement") == "off"
            ]
    return Resolution(
        "found" if loaded else "none",
        detail,
        policy=policy if loaded else None,
        apm_policies={item.label: item.apm for item in loaded if item.apm is not None},
        origin=origin,
        gap=gap,
        notes=notes,
        facts={
            "policy": {
                "organization": state,
                "sources": [{"policy": p.label, "extends": p.parents} for p in loaded],
                "factories": policy.present,
                "enforcement": policy.enforcement if loaded else None,
            }
        },
        _temporary=temporary,
    )


def _organization(
    reader: PolicyReader, tools: Path, origin: str, *, pull_request: bool
) -> tuple[str | None, dict, list[str]]:
    """(the organization's policy, APM's report, the repositories before it that answered 404).

    On github.com each repository is named, so no Git setting or host variable
    decides where APM looks. For other hosts APM derives them from the origin.
    """
    match = GITHUB_REMOTE.match(origin)
    owner = match.group(1).split("/")[0] if match else None
    missing: list[str] = []
    for name in ORGANIZATION_REPOSITORIES if owner else (None,):
        source = f"{owner}/{name}" if name else None
        report = reader.status(tools, source)
        outcome = str(report.get("outcome"))
        if outcome == "no_git_remote" and pull_request:
            raise PolicyError("APM can't tell the organization from the base repository's address")
        if outcome not in ("absent", "no_git_remote"):
            return source or str(report.get("source") or "org"), report, missing
        missing.append(source or "the organization's policy repositories")
    return None, {}, missing


def _unseen(missing: list[str], organization: str | None) -> list[str]:
    where = ", ".join(missing)
    hidden = "'Not found' can also mean a private repository that this token can't read."
    if organization is not None:
        remedy = f"If there is one, {organization} should extend it, so that no audit misses it."
        return [f"{where}: not found. {hidden} {remedy}"]
    remedy = (
        "If the organization keeps its policy private, name it with --policy and use a "
        "token that can read it."
    )
    return [f"no organization policy found in {where}", f"{hidden} {remedy}"]


def _named(override: str, cwd: Path, root: Path, base: str | None) -> str:
    """``--policy`` as an absolute file path or a remote source."""
    override = _bare(override)
    path = Path(os.path.abspath(cwd / Path(override).expanduser()))
    if not path.is_file():
        return override
    inside = (
        spelled.is_relative_to(top)
        for spelled in (path, path.resolve())  # a link in the checkout may lead outside it
        for top in (root, root.resolve())
    )
    if base is not None and any(inside):
        raise PolicyError(
            "in a pull request, --policy must not name a file in the checkout: "
            "that is the PR's own copy"
        )
    return str(path.resolve())


def _repository_policy(root: Path, base: str | None, tools: Path) -> str | None:
    """The repository's own policy file; in a pull request, a copy of the base's."""
    if base is None:
        path = root / POLICY_FILE
        return str(path.resolve()) if path.is_file() else None
    listed = _git(root, "ls-tree", "--name-only", base, "--", POLICY_FILE)
    text = _git(root, "show", f"{base}:{POLICY_FILE}") if listed else ""
    if listed is None or text is None:
        raise PolicyError("git could not read it")
    if not listed:
        return None
    path = tools / POLICY_FILE
    path.write_text(text, encoding="utf-8")
    return str(path)


def _load(
    reader: PolicyReader,
    tools: Path,
    source: str,
    name: str,
    kind: str,
    organization: str | None,
    report: dict | None = None,
) -> _Loaded:
    """Ask APM whether the policy loads, then read it and every ``extends`` parent."""
    report = reader.status(tools, source) if report is None else report
    outcome = str(report.get("outcome"))
    if outcome == "absent":
        raise PolicyError("APM: not found, or this token can't read it")
    if outcome not in _LOADED:
        raise PolicyError(f"APM: {report.get('error') or report.get('fetch_error') or outcome}")
    documents: list[dict] = []
    seen: list[str] = []
    names: list[str] = []
    ref: str | None = source
    while ref is not None:
        if ref == "org":
            if organization is None:
                raise PolicyError("extends org: no organization policy found")
            ref = organization
        if len(seen) >= _MAX_CHAIN or _key(ref) in seen:
            raise PolicyError("extends chain is cyclic or deeper than 5 policies")
        seen.append(_key(ref))
        text, commit = reader.read(ref, tools)
        shown = name if len(seen) == 1 else _bare(ref)
        names.append(f"{shown}@{commit[:12]}" if commit else shown)
        documents.append(document_keys(text, names[-1]))
        ref = documents[-1].get("extends")
    # APM has rules to enforce only when it says "found"; asked to enforce any other
    # policy, `apm audit --policy` would rightly report it as unenforced.
    enforced = outcome == "found" and report.get("enforcement") != "off"
    return _Loaded(f"{names[0]} ({kind})", documents, names[1:], source if enforced else None)


def _unloadable(label: str, exc: Exception) -> Resolution:
    from apmx.contracts.stream import safe_text

    text = safe_text(str(exc), limit=200).encode("ascii", errors="replace").decode("ascii")
    return Resolution(
        "unloadable",
        f"{label} could not be loaded: {text}",
        notes=["A policy that cannot be loaded is never treated as a pass."],
        facts={"policy": {"source": label, "error": text}},
    )


# --------------------------------------------------------------------------- evaluation


@dataclass(frozen=True)
class Verdict:
    status: str  # pass | fail | warn | info
    detail: str
    notes: tuple[str, ...] = ()


def _violation(policy: FactoryPolicy, detail: str, notes: tuple[str, ...] = ()) -> Verdict:
    return Verdict("fail" if policy.enforcement == "block" else "warn", detail, notes)


def evaluate_factory(policy: FactoryPolicy, definition_sha256: str, base: str) -> Verdict:
    """The audited definition digest must be on ``factories.allow`` (if the policy has one)."""
    if policy.allow is None:
        return Verdict("pass", base)
    for name, digest in policy.allow:
        if digest == definition_sha256:
            label = f" ({name})" if name else ""
            return Verdict("pass", f"definition sha256:{digest[:12]}.. on factories.allow{label}")
    notes = [f"policy: {policy.source}; {len(policy.allow)} pinned definition(s)"]
    if policy.unpinned:
        notes.append(
            f"{len(policy.unpinned)} unpinned package pattern(s) allow nothing yet: receipts do "
            "not record their factory package; pin <package>@sha256:<definition digest>"
        )
    return _violation(
        policy,
        f"definition sha256:{definition_sha256[:12]}.. is not on factories.allow",
        tuple(notes),
    )


def evaluate_revocation(policy: FactoryPolicy, bindings: list[dict]) -> Verdict:
    """No selected capability may match a ``factories.revoked`` (purl, bodySha256) pair.

    Both fields must match exactly, so the same content stays revoked when it
    is reinstalled from another checkout path, and a purl alone never revokes.
    """
    revoked = {(item.purl, item.body_sha256) for item in policy.revoked}
    for binding in bindings:
        if (binding.get("purl"), binding.get("bodySha256")) in revoked:
            return _violation(
                policy,
                f"capability {binding.get('capability')} is revoked (factories.revoked)",
                (f"purl={binding.get('purl')}  bodySha256={binding.get('bodySha256')}",),
            )
    count = len(bindings)
    detail = f"0 of {count} capabilit{'y' if count == 1 else 'ies'} revoked"
    if not revoked:
        return Verdict("pass", f"{detail}; factories.revoked is empty")
    return Verdict(
        "pass",
        f"{detail} ({len(revoked)} factories.revoked entr{'y' if len(revoked) == 1 else 'ies'})",
    )


def evaluate_unsigned(
    policy: FactoryPolicy, detail: str = "unsigned, but factories.require_signed is set"
) -> Verdict | None:
    """An unsigned receipt against ``factories.require_signed``."""
    if not policy.require_signed:
        return None
    return _violation(policy, detail)


def evaluate_no_signer(policy: FactoryPolicy) -> Verdict | None:
    """Nobody may sign: an empty ``signers`` list, or policies that share no signer."""
    if policy.require_signed:
        return _violation(policy, "factories.require_signed is set but factories.signers is empty")
    if policy.signers is None:
        return None
    return _violation(policy, "the policies in force allow no common signer (factories.signers)")


def evaluate_signer_sha(policy: FactoryPolicy, detail: str) -> Verdict:
    """Signed by an allowed workflow, but not at the ``workflow_sha`` the policy pins."""
    return _violation(policy, detail)
