"""`apmx audit` policy: the same apm-policy.yml, with one apmx-owned `factories` section.

Every default and fail-closed case is exercised with an injected APM status
and policy reader, so no test launches APM or touches the network.
"""

import subprocess
from pathlib import Path

import pytest

from apmx.audit import policy as policies

DIGEST = "a" * 64
OTHER = "b" * 64
WORKFLOW = "acme/factories/.github/workflows/run.yml"
SHA = "c0ffee" + "0" * 34


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class Reader(policies.PolicyReader):
    """APM status and policy bytes from dictionaries; records every call.

    A policy without a report is one GitHub answers 404 for.
    """

    def __init__(self, reports: dict, files: dict | None = None) -> None:
        self.reports, self.files, self.calls = reports, files or {}, []
        super().__init__(self._status, self._read)

    def _status(self, root, source):
        self.calls.append(("status", source))
        return self.reports.get(source, {"outcome": "absent"})

    def _read(self, ref, root):
        self.calls.append(("read", ref))
        if ref in self.files:
            return self.files[ref], SHA
        return Path(ref).read_text(), None


def _found(source: str, outcome: str = "found") -> dict:
    return {"outcome": outcome, "source": source, "enforcement": "warn"}


# ------------------------------------------------------------------ parsing

PURL = "pkg:github/acme/style@" + "c" * 40


def test_only_the_factories_section_is_read() -> None:
    keys = policies.document_keys(
        f"""
name: org
enforcement: warn
extends: org
dependencies:
  deny: [acme/compromised-skill]
security:
  integrity:
    deny_hashes: ["sha256:{DIGEST}"]
factories:
  enforcement: warn
  allow: ["acme/checkout-factory@sha256:{DIGEST}", "sha256:{OTHER}", "acme/*"]
  require_signed: true
  signers:
    - workflow: {WORKFLOW}@refs/tags/v1
    - workflow: {WORKFLOW}
      repo: acme/app
  revoked:
    - purl: {PURL}
      bodySha256: {DIGEST}
""",
        "p",
    )
    assert keys == {
        "top_enforcement": "warn",
        "extends": "org",
        "present": True,
        "enforcement": "warn",
        "allow": (("acme/checkout-factory", DIGEST), (None, OTHER)),
        "unpinned": ("acme/*",),
        "require_signed": True,
        "signers": (
            policies.Signer(WORKFLOW, "refs/tags/v1"),
            policies.Signer(WORKFLOW, None, "acme/app"),
        ),
        "revoked": (policies.Revoked(PURL, DIGEST),),
    }


def test_workflow_sha_pins_a_signer_by_field_or_by_sha_ref() -> None:
    keys = policies.document_keys(
        f"""
factories:
  signers:
    - workflow: {WORKFLOW}@refs/tags/v1
      workflow_sha: {SHA.upper()}
    - workflow: {WORKFLOW}@{SHA}
    - workflow: {WORKFLOW}@{SHA}
      workflow_sha: {SHA}
""",
        "p",
    )
    tagged = policies.Signer(WORKFLOW, "refs/tags/v1", None, SHA)
    by_sha = policies.Signer(WORKFLOW, None, None, SHA)
    assert keys["signers"] == (tagged, by_sha, by_sha)
    field = policies.document_keys(
        f"factories:\n  signers: [{{workflow: {WORKFLOW}, workflow_sha: {SHA}}}]\n", "p"
    )
    assert field["signers"] == (by_sha,)


def test_merge_keeps_a_signer_only_if_every_level_allows_it() -> None:
    pinned = policies.Signer(WORKFLOW, workflow_sha=SHA)
    other = policies.Signer(WORKFLOW, workflow_sha="f" * 40)
    unpinned = policies.Signer(WORKFLOW)
    tagged = policies.Signer(WORKFLOW, "refs/tags/v1")

    def merged(*levels):
        results = {
            policies.merge(
                [{"present": True, "signers": level} for level in order], source="s"
            ).signers
            for order in (levels, tuple(reversed(levels)))
        }
        assert len(results) == 1  # order-independent
        return results.pop()

    # A child cannot unpin: the parent's sha survives, the child's unpinned entry does not.
    assert merged((pinned,), (unpinned,)) == (pinned,)
    # A child can pin a signer its parent lists unpinned.
    assert merged((unpinned,), (pinned,)) == (pinned,)
    # Different pins allow nothing; a ref pin does not stand in for a sha pin.
    assert merged((pinned,), (other,)) == ()
    assert merged((pinned,), (tagged,)) == ()
    assert merged((tagged,), (unpinned,)) == (tagged,)
    both = policies.Signer(WORKFLOW, "refs/tags/v1", None, SHA)
    assert merged((tagged,), (pinned,), (both,)) == (both,)
    # GitHub names ignore case.
    shouted = policies.Signer(WORKFLOW.replace("acme", "ACME"), None, None, SHA)
    assert merged((unpinned,), (shouted,)) == (shouted,)
    # A different repository is a different signer.
    assert merged((pinned,), (policies.Signer(WORKFLOW, None, "acme/app"),)) == ()


def test_null_means_no_opinion_and_empty_means_none() -> None:
    keys = policies.document_keys("factories:\n  allow: null\n  signers: null\n", "p")
    assert keys == {"present": True}
    keys = policies.document_keys("factories:\n  allow: []\n  signers: []\n", "p")
    assert keys == {"present": True, "allow": (), "unpinned": (), "signers": ()}
    assert policies.document_keys("name: apm-only\n", "p") == {}


@pytest.mark.parametrize(
    "text",
    [
        "factories:\n  require_sigend: true\n",
        "factories:\n  allow: ['acme/f@sha256:short']\n",
        f"factories:\n  allow: ['sha256:{DIGEST[:-1]}']\n",
        "factories:\n  require_signed: 'yes'\n",
        "factories:\n  enforcement: off\n",
        "factories:\n  signers: [{workflow: run.yml}]\n",
        f"factories:\n  signers: [{{workflow: {WORKFLOW}, digest: abc}}]\n",
        f"factories:\n  signers: [{{workflow: {WORKFLOW}, repo: not-a-repo}}]\n",
        f"factories:\n  signers: [{{workflow: {WORKFLOW}, ref: main}}]\n",
        "factories:\n  signers: [{repo: acme/app}]\n",
        f"factories:\n  revoked: [{{purl: {PURL}}}]\n",
        f"factories:\n  revoked: [{{purl: style, bodySha256: {DIGEST}}}]\n",
        f"factories:\n  revoked: [{{purl: {PURL}, bodySha256: '{DIGEST}\\n'}}]\n",
        f"factories:\n  signers: [{{workflow: {WORKFLOW}, workflow_sha: abc123}}]\n",
        f'factories:\n  signers: [{{workflow: {WORKFLOW}, workflow_sha: "{SHA}\\n"}}]\n',
        f"factories:\n  signers: [{{workflow: {WORKFLOW}@{SHA}, workflow_sha: {'f' * 40}}}]\n",
        "factories: [allow]\n",
        "- not a mapping\n",
        "name: [\n",
    ],
)
def test_ambiguous_factories_rules_are_unloadable_never_narrowed(text: str) -> None:
    with pytest.raises(policies.PolicyError):
        policies.document_keys(text, "p")


def test_merge_is_tighten_only_and_order_independent() -> None:
    parent = {
        "present": True,
        "enforcement": "warn",
        "allow": ((None, DIGEST), (None, OTHER)),
        "signers": (policies.Signer(WORKFLOW),),
        "revoked": (policies.Revoked(PURL, DIGEST),),
    }
    child = {
        "present": True,
        "allow": (("acme/f", DIGEST),),
        "require_signed": True,
        "revoked": (policies.Revoked(PURL, OTHER),),
    }
    for order in ([parent, child], [child, parent]):
        merged = policies.merge(order, source="s")
        assert merged.allow == (("acme/f", DIGEST),)
        assert merged.signers == (policies.Signer(WORKFLOW),)
        assert set(merged.revoked) == {
            policies.Revoked(PURL, DIGEST),
            policies.Revoked(PURL, OTHER),
        }
        assert merged.require_signed and merged.enforcement == "block"
    staged = policies.merge([parent, {"present": True, "enforcement": "warn"}], source="s")
    assert staged.enforcement == "warn"
    assert policies.merge([{}], source="s").enforcement == "block"


def test_top_level_enforcement_warn_never_softens_factories_rules() -> None:
    """APM's enforcement: warn is APM's switch; factories rules stay a gate (apm#3195 lesson)."""
    assert policies.merge(
        [{"top_enforcement": "warn", "present": True}], source="s"
    ).enforcement == ("block")
    assert policies.document_keys("enforcement: off\n", "p") == {"top_enforcement": "off"}
    off = policies.merge([{"top_enforcement": "off", "present": True}], source="s")
    assert off.enforcement == "off"
    tighter = [{"top_enforcement": "off", "present": True}, {"top_enforcement": "block"}]
    assert policies.merge(tighter, source="s").enforcement == "block"


@pytest.mark.parametrize(
    ("silent", "off", "expected"),
    [
        ({"present": True, "require_signed": True}, {}, "block"),
        ({"present": True, "require_signed": True}, {"present": True}, "block"),
        ({"present": True, "enforcement": "warn"}, {}, "warn"),
        # A level without a factories section has no factories rules to protect.
        ({}, {"present": True, "require_signed": True}, "off"),
    ],
)
def test_off_never_disables_another_levels_factories_rules(silent, off, expected) -> None:
    levels = [silent, {**off, "top_enforcement": "off"}]
    for order in (levels, levels[::-1]):
        assert policies.merge(order, source="s").enforcement == expected


# ------------------------------------------------------------------ discovery

ORG = "acme/.github"
PRIVATE = "acme/.github-private"
ORGANIZATION = f"{ORG}@{SHA[:12]} (organization)"
APP = "https://github.com/acme/app.git"


def _organization(text: str, *, outcome: str = "found", **reports) -> Reader:
    """acme publishes this policy in acme/.github; APM loads every file it is asked about."""

    class Published(Reader):
        def _status(self, root, source):
            if Path(source).is_file():
                self.calls.append(("status", source))
                return self.reports.get(source, _found(f"file:{source}"))
            return super()._status(root, source)

    return Published({ORG: _found(f"org:{ORG}", outcome), **reports}, {ORG: text})


def _checkout(root: Path, policy: str | None = None, origin: str = APP) -> Path:
    _git(root, "init", "-q")
    _git(root, "remote", "add", "origin", origin)
    if policy is not None:
        (root / "apm-policy.yml").write_text(policy)
    return root


def _commit(root: Path) -> str:
    (root / "README.md").write_text("base\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return _git(root, "rev-parse", "HEAD")


def test_no_file_and_no_remote_is_none_found_without_launching_apm(tmp_path) -> None:
    reader = Reader({})
    resolution = policies.resolve(tmp_path, reader=reader)
    assert (resolution.status, resolution.detail) == ("none", "none found")
    assert resolution.policy is None and resolution.gap is None and reader.calls == []


def test_repository_file_is_loaded_through_apm(tmp_path) -> None:
    path = tmp_path / "apm-policy.yml"
    path.write_text(f"enforcement: block\nfactories:\n  allow: ['sha256:{DIGEST}']\n")
    source = str(path.resolve())
    reader = Reader({source: _found(f"file:{source}")})
    resolution = policies.resolve(tmp_path, reader=reader)
    assert resolution.status == "found" and resolution.applies
    assert resolution.detail == "apm-policy.yml (repository)   factories enforcement block"
    assert resolution.policy.allow == ((None, DIGEST),)
    assert resolution.apm_policies == {"apm-policy.yml (repository)": source}
    assert reader.calls[0] == ("status", source)


def test_apm_0_33_empty_outcome_still_carries_apmx_rules(tmp_path) -> None:
    """APM 0.33.0 reports a factories-only policy as empty; that must not drop the rules."""
    path = tmp_path / "apm-policy.yml"
    path.write_text("factories:\n  require_signed: true\n")
    source = str(path.resolve())
    reader = Reader({source: _found(f"file:{source}", "empty")})
    resolution = policies.resolve(tmp_path, reader=reader)
    assert resolution.status == "found" and resolution.policy.require_signed
    assert resolution.apm_policies == {}  # no APM rules: `apm audit` runs with --no-policy


@pytest.mark.parametrize("extends", ["", "extends: org\n"], ids=["silent", "extends-org"])
def test_the_organization_policy_always_applies(tmp_path, extends) -> None:
    """A repository's file only makes it stricter, whether or not it extends it."""
    _checkout(
        tmp_path,
        f"{extends}enforcement: off\nfactories:\n  enforcement: warn\n"
        f"  allow: ['sha256:{DIGEST}', 'sha256:{OTHER}']\n",
    )
    reader = _organization(f"factories:\n  allow: ['sha256:{DIGEST}']\n  require_signed: true\n")
    resolution = policies.resolve(tmp_path, reader=reader)
    assert resolution.policy.allow == ((None, DIGEST),) and resolution.policy.require_signed
    assert resolution.policy.enforcement == "block"
    assert resolution.detail == (
        f"{ORGANIZATION} + apm-policy.yml (repository)   factories enforcement block"
    )
    # APM's own rules: each policy is audited, so the repository's cannot hide the organization's.
    assert resolution.apm_policies == {
        ORGANIZATION: ORG,
        "apm-policy.yml (repository)": str((tmp_path / "apm-policy.yml").resolve()),
    }
    assert any("enforcement: off is ignored" in note for note in resolution.notes)
    assert resolution.facts["policy"]["organization"] == "found"


def test_policy_option_adds_to_the_organization_and_the_repository(tmp_path) -> None:
    root = tmp_path / "app"
    root.mkdir()
    _checkout(root, f"factories:\n  allow: ['sha256:{DIGEST}']\n")
    gate = tmp_path / "gate.yml"
    gate.write_text(f"factories:\n  revoked: [{{purl: '{PURL}', bodySha256: {OTHER}}}]\n")
    reader = _organization("factories:\n  require_signed: true\n")
    policy = policies.resolve(root, override=str(gate), reader=reader).policy
    assert policy.require_signed and policy.revoked and policy.allow == ((None, DIGEST),)


def test_the_same_policy_counts_once(tmp_path) -> None:
    _checkout(tmp_path, "factories:\n  require_signed: true\n")
    reader = _organization("factories:\n  require_signed: true\n")
    for override in ("org", "Acme/.GitHub", "github.com/acme/.github"):
        resolution = policies.resolve(tmp_path, override=override, reader=reader)
        assert list(resolution.apm_policies) == [ORGANIZATION, "apm-policy.yml (repository)"]
    resolution = policies.resolve(tmp_path, override="./apm-policy.yml", reader=reader)
    assert list(resolution.apm_policies) == [ORGANIZATION, "./apm-policy.yml (--policy)"]


def test_no_organization_policy_warns_that_a_private_one_would_look_the_same(tmp_path) -> None:
    _checkout(tmp_path, "factories:\n  require_signed: true\n")
    source = str((tmp_path / "apm-policy.yml").resolve())
    reader = Reader({source: _found(source)})
    resolution = policies.resolve(tmp_path, reader=reader)
    assert resolution.status == "found" and resolution.gap == "warn"
    assert "acme/.github-private, acme/.github, acme/.apm, acme/_apm" in resolution.notes[0]
    assert "private repository" in resolution.notes[1] and "--policy" in resolution.notes[1]
    named = policies.resolve(tmp_path, override="org", reader=reader)
    assert named.status == "unloadable" and "org (--policy)" in named.detail
    # A public policy was found, but a private one, maybe stricter, may hide behind the 404.
    public = policies.resolve(tmp_path, reader=_organization("name: acme\n"))
    assert public.gap == "warn" and f"{PRIVATE}: not found" in public.notes[0]
    private = Reader({PRIVATE: _found(PRIVATE), source: _found(source)}, {PRIVATE: "name: acme\n"})
    assert policies.resolve(tmp_path, reader=private).gap is None
    unseen = policies.resolve(tmp_path, override=PRIVATE, reader=_organization("name: acme\n"))
    assert unseen.status == "unloadable" and f"{PRIVATE} (--policy)" in unseen.detail


def test_a_public_policy_that_extends_a_private_one_never_passes_without_it(tmp_path) -> None:
    """How an organization makes every gate fail that can't read its private policy."""
    _checkout(tmp_path)
    reader = Reader(
        {
            ORG: {
                "outcome": "incomplete_chain",
                "error": f"Policy chain incomplete: {PRIVATE} unreachable",
            }
        }
    )
    resolution = policies.resolve(tmp_path, reader=reader)
    assert resolution.status == "unloadable"
    assert resolution.detail.startswith(f"{ORG} (organization) could not be loaded")


@pytest.mark.parametrize(
    "report",
    [
        {"outcome": "cache_miss_fetch_fail", "error": "HTTP 401 fetching policy"},
        {"outcome": "cache_miss_fetch_fail", "error": "403: Access denied"},
        {"outcome": "cache_miss_fetch_fail", "error": "HTTP 429 fetching policy"},
        {"outcome": "cache_miss_fetch_fail", "error": "HTTP 503 fetching policy"},
        {"outcome": "cache_miss_fetch_fail", "error": "Connection error"},
        {"outcome": "cached_stale", "fetch_error": "Timeout"},
        {"outcome": "malformed", "error": "Invalid policy"},
        {"outcome": "garbage_response", "error": "not valid YAML"},
        {"outcome": "hash_mismatch", "error": "pin"},
        {"outcome": "disabled"},
    ],
    ids=lambda report: report.get("error") or report["outcome"],
)
@pytest.mark.parametrize("where", ["organization", "repository"])
def test_only_not_found_means_that_there_is_no_policy(tmp_path, report, where) -> None:
    """The first repository that answers anything else stops the search; nothing passes."""
    _checkout(tmp_path, "factories:\n  require_signed: true\n")
    failing = PRIVATE if where == "organization" else str((tmp_path / "apm-policy.yml").resolve())
    reader = _organization("factories:\n  require_signed: true\n", **{failing: report})
    resolution = policies.resolve(tmp_path, reader=reader)
    assert resolution.status == "unloadable" and not resolution.applies
    assert resolution.detail.startswith(
        f"{PRIVATE} (organization)" if where == "organization" else "apm-policy.yml (repository)"
    )
    assert str(report.get("error") or report.get("fetch_error") or "disabled") in resolution.detail


def test_no_environment_variable_switches_the_policies_off(monkeypatch) -> None:
    from apmx.audit.dependencies import apm_env

    monkeypatch.setenv("APM_POLICY_DISABLE", "1")
    monkeypatch.setenv("GITHUB_APM_PAT", "kept")
    assert "APM_POLICY_DISABLE" not in apm_env() and apm_env()["GITHUB_APM_PAT"] == "kept"


def test_apmx_keys_apm_accepts_but_apmx_cannot_parse_are_unloadable(tmp_path) -> None:
    path = tmp_path / "apm-policy.yml"
    path.write_text("factories:\n  require_sigend: true\n")
    reader = Reader({str(path.resolve()): _found("file:x")})
    resolution = policies.resolve(tmp_path, reader=reader)
    assert resolution.status == "unloadable"
    assert "factories.require_sigend" in resolution.detail


def test_missing_bundled_apm_is_unloadable_not_none(tmp_path) -> None:
    (tmp_path / "apm-policy.yml").write_text("enforcement: block\n")

    def broken(root, source):
        raise policies.PolicyError("bundled APM unavailable: missing")

    resolution = policies.resolve(tmp_path, reader=policies.PolicyReader(status=broken))
    assert resolution.status == "unloadable" and "bundled APM unavailable" in resolution.detail


def test_explicit_policy_that_is_absent_is_unloadable(tmp_path) -> None:
    resolution = policies.resolve(tmp_path, override="acme/policy", reader=Reader({}))
    assert resolution.status == "unloadable"
    assert "acme/policy (--policy)" in resolution.detail and "not found" in resolution.detail


def test_cyclic_extends_is_unloadable(tmp_path) -> None:
    reader = Reader(
        {"acme/a": _found("org:acme/a")},
        {"acme/a": "extends: acme/b\n", "acme/b": "extends: Acme/A\n"},
    )
    resolution = policies.resolve(tmp_path, override="acme/a", reader=reader)
    assert resolution.status == "unloadable" and "cyclic" in resolution.detail


def test_a_pull_request_belongs_to_its_base_repository_not_to_the_checkout(tmp_path) -> None:
    """The checkout is a fork; nothing in its working tree or its remote decides."""
    _checkout(tmp_path, origin="https://github.com/mallory/app.git")
    base = _commit(tmp_path)
    (tmp_path / "apm-policy.yml").write_text("factories:\n  signers: []\n")
    roots = []

    class Status(Reader):
        def _status(self, root, source):
            roots.append(root)
            return super()._status(root, source)

    reader = Status({ORG: _found(ORG)}, {ORG: "factories:\n  require_signed: true\n"})
    resolution = policies.resolve(tmp_path, base=base, remote=APP, reader=reader)
    assert resolution.detail == f"{ORGANIZATION}   factories enforcement block"
    assert resolution.policy.signers is None and resolution.origin == APP
    assert not any("mallory" in str(call) for call in reader.calls)
    # APM ran in an empty project that shares only the base repository's address.
    assert not roots[0].is_relative_to(tmp_path) and not (roots[0] / "apm-policy.yml").exists()
    assert _git(roots[0], "remote", "get-url", "origin") == APP
    resolution.cleanup()
    unnamed = policies.resolve(tmp_path, base=base, reader=reader)
    assert unnamed.status == "unloadable" and "no base repository" in unnamed.detail


def test_a_pull_request_needs_an_address_that_names_the_organization(tmp_path) -> None:
    base = _commit(_checkout(tmp_path))
    unclear = Reader({None: {"outcome": "no_git_remote"}})
    remote = "https://git.example/app.git"
    resolution = policies.resolve(tmp_path, base=base, remote=remote, reader=unclear)
    assert resolution.status == "unloadable"
    assert "can't tell the organization" in resolution.detail
    shouted = APP.replace("github.com", "GitHub.com")
    reader = _organization("name: acme\n")
    assert policies.resolve(tmp_path, base=base, remote=shouted, reader=reader).status == "found"


def test_a_pull_request_refuses_a_policy_option_inside_the_checkout(tmp_path) -> None:
    root = tmp_path / "app"
    root.mkdir()
    outside = tmp_path / "gate.yml"
    outside.write_text("name: outside\n")
    _checkout(root)
    (root / "gate.yml").write_text("factories:\n  signers: []\n")
    (root / "acme").mkdir()
    (root / PRIVATE).symlink_to(outside)  # stands in for the repository the gate names
    base = _commit(root)
    for override in ("gate.yml", "file:gate.yml", PRIVATE):
        resolution = policies.resolve(
            root, override=override, base=base, remote=APP, reader=Reader({})
        )
        assert resolution.status == "unloadable"
        assert "must not name a file in the checkout" in resolution.detail
    reader = Reader({str(outside.resolve()): _found(str(outside), "empty")})
    resolution = policies.resolve(root, override=str(outside), base=base, remote=APP, reader=reader)
    assert resolution.status == "found", resolution.detail


def test_pull_request_reads_the_repository_policy_from_the_base(tmp_path, monkeypatch) -> None:
    _checkout(tmp_path, "enforcement: block\nfactories:\n  require_signed: true\n")
    base = _commit(tmp_path)
    (tmp_path / "apm-policy.yml").write_text("enforcement: off\n")
    reader = _organization("name: acme\n")
    resolution = policies.resolve(tmp_path, base=base, remote=APP, reader=reader)
    assert resolution.policy.require_signed and resolution.policy.enforcement == "block"
    label = f"apm-policy.yml (repository, PR base {base[:12]})"
    assert resolution.detail.startswith(f"{ORGANIZATION} + {label}")
    copy = Path(resolution.apm_policies[label])
    assert copy.read_text().startswith("enforcement: block")
    resolution.cleanup()
    assert not copy.exists()
    git = policies._git
    monkeypatch.setattr(policies, "_git", lambda r, *a: None if a[0] == "show" else git(r, *a))
    broken = policies.resolve(tmp_path, base=base, remote=APP, reader=reader)
    assert broken.status == "unloadable" and label in broken.detail


def test_offline_says_that_the_organization_was_not_checked(tmp_path) -> None:
    """A local audit warns; a pull request's gate must not pass."""
    _checkout(tmp_path, "extends: org\nfactories:\n  require_signed: true\n")
    base = _commit(tmp_path)
    reader = Reader({})
    local = policies.resolve(tmp_path, offline=True, reader=reader)
    assert local.gap == "warn" and local.policy.require_signed
    assert local.detail == (
        "organization policy not checked (offline) + apm-policy.yml (repository)   "
        "factories enforcement block"
    )
    assert "extends org not resolved (offline)" in local.notes[1]
    gate = policies.resolve(tmp_path, offline=True, base=base, remote=APP, reader=reader)
    assert gate.gap == "incomplete"
    assert all(call[0] == "read" for call in reader.calls)


def test_unsupported_remote_policy_hosts_fail_closed(tmp_path) -> None:
    with pytest.raises(policies.PolicyError, match="cannot read factories"):
        policies._read_raw("gitlab.example.com/acme/policy", tmp_path)


# ------------------------------------------------------------------ evaluation


def _policy(**kwargs) -> policies.FactoryPolicy:
    return policies.FactoryPolicy(source="apm-policy.yml", present=True, **kwargs)


def test_factory_allowlist_is_a_gate_unless_staged() -> None:
    allowed = _policy(allow=(("acme/f", DIGEST),))
    verdict = policies.evaluate_factory(allowed, DIGEST, "base")
    assert verdict.status == "pass" and "on factories.allow (acme/f)" in verdict.detail
    assert policies.evaluate_factory(allowed, OTHER, "base").status == "fail"
    staged = _policy(allow=(), enforcement="warn")
    assert policies.evaluate_factory(staged, OTHER, "base").status == "warn"
    assert policies.evaluate_factory(_policy(), OTHER, "base") == policies.Verdict("pass", "base")
    unpinned = policies.evaluate_factory(_policy(allow=(), unpinned=("acme/*",)), DIGEST, "base")
    assert unpinned.status == "fail" and "allow nothing yet" in unpinned.notes[1]


def test_revocation_needs_both_purl_and_body_to_match() -> None:
    binding = {"capability": "style", "purl": PURL, "bodySha256": DIGEST}
    revoked = _policy(revoked=(policies.Revoked(PURL, DIGEST),))
    verdict = policies.evaluate_revocation(revoked, [binding])
    assert verdict.status == "fail" and "capability style is revoked" in verdict.detail
    assert f"bodySha256={DIGEST}" in verdict.notes[0]
    staged = _policy(revoked=(policies.Revoked(PURL, DIGEST),), enforcement="warn")
    assert policies.evaluate_revocation(staged, [binding]).status == "warn"
    for other in (policies.Revoked(PURL, OTHER), policies.Revoked("pkg:github/x/y@1", DIGEST)):
        clean = policies.evaluate_revocation(_policy(revoked=(other,)), [binding])
        assert (
            clean.status == "pass"
            and clean.detail == "0 of 1 capability revoked (1 factories.revoked entry)"
        )
    empty = policies.evaluate_revocation(_policy(), [])
    assert empty.detail == "0 of 0 capabilities revoked; factories.revoked is empty"


def test_policies_that_share_no_signer_trust_nobody() -> None:
    """Adding a signers list must not turn a refusal into "names no signers"."""
    assert policies.evaluate_no_signer(_policy()) is None
    assert policies.evaluate_no_signer(_policy(signers=())).status == "fail"


def test_unsigned_receipts_against_require_signed() -> None:
    assert policies.evaluate_unsigned(_policy()) is None
    assert policies.evaluate_unsigned(_policy(require_signed=True)).status == "fail"
    staged = _policy(require_signed=True, enforcement="warn")
    assert policies.evaluate_unsigned(staged).status == "warn"
