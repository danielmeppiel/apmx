"""Official inventory export is a no-resolution operation over frozen bytes."""

import hashlib
import json
from pathlib import Path

import pytest

from apmx.contracts.models import ContractError, ProcessObservation
from apmx.install import apm_backend

MANIFEST = b"name: consumer\nversion: 1.0.0\n"
LOCK = b"lockfile_version: '1'\ndependencies: []\n"
BOM = b'{"bomFormat":"CycloneDX","specVersion":"1.5","version":1}\n'


@pytest.fixture
def native_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    executable = tmp_path / "apm"
    executable.write_bytes(b"fixture backend")
    executable.chmod(0o700)
    monkeypatch.setattr(apm_backend, "locate_backend", lambda: executable)
    identity = apm_backend.backend_identity(executable)
    calls = []
    failure = {}

    def supervise(request, *, on_bytes, **kwargs):
        calls.append(request)
        assert request.env["APM_NO_SCRIPTS"] == "1"
        if request.argv[-1] == "--version":
            on_bytes("stdout", (apm_backend.expected_version_output() + "\n").encode())
        else:
            assert request.argv[1:6] == (
                "lock",
                "export",
                "--format",
                "cyclonedx",
                "--output",
            )
            assert (request.cwd / "apm.yml").read_bytes() == MANIFEST
            assert (request.cwd / "apm.lock.yaml").read_bytes() == LOCK
            output = Path(request.argv[6])
            assert output.is_absolute() and output.parent == request.cwd
            output.write_bytes(b"not JSON" if failure.get("bom") else BOM)
            if failure.get("input"):
                (request.cwd / "apm.lock.yaml").write_bytes(b"mutated")
            if failure.get("identity"):
                executable.write_bytes(b"changed backend")
            if failure.get("process"):
                return ProcessObservation(2)
            if failure.get("cleanup"):
                return ProcessObservation(0, cleanup_confirmed=False)
            if failure.get("timeout"):
                return ProcessObservation(None, stop_reason="timeout")
        return ProcessObservation(0)

    monkeypatch.setattr(apm_backend, "supervise_process", supervise)
    return identity, calls, failure


def test_official_export_preserves_exact_bytes_and_uses_private_copy(native_export) -> None:
    identity, calls, _ = native_export
    before = (hashlib.sha256(MANIFEST).hexdigest(), hashlib.sha256(LOCK).hexdigest())
    assert apm_backend.export_cyclonedx(MANIFEST, LOCK, expected_backend=identity) == BOM
    assert len(calls) == 2
    assert not calls[-1].cwd.exists()
    assert before == (hashlib.sha256(MANIFEST).hexdigest(), hashlib.sha256(LOCK).hexdigest())


@pytest.mark.parametrize("fault", ["bom", "input", "identity", "process", "cleanup", "timeout"])
def test_export_refuses_changed_inputs_or_incomplete_delivery(native_export, fault: str) -> None:
    identity, calls, failure = native_export
    failure[fault] = True
    with pytest.raises(ContractError):
        apm_backend.export_cyclonedx(MANIFEST, LOCK, expected_backend=identity)
    assert not calls[-1].cwd.exists()


def test_export_refuses_different_recorded_backend_before_export(native_export) -> None:
    identity, calls, _ = native_export
    identity = {**identity, "executable_sha256": "0" * 64}
    with pytest.raises(ContractError):
        apm_backend.export_cyclonedx(MANIFEST, LOCK, expected_backend=identity)
    assert all(request.argv[-1] == "--version" for request in calls)


def test_real_backend_exports_local_package_lock_without_source_resolution(tmp_path: Path) -> None:
    from apmx.contracts.models import ContractLimits

    stage = tmp_path / "installed"
    stage.mkdir()
    source = Path(__file__).resolve().parents[2] / "examples/contracts/packaged-job"
    identity = apm_backend.install(stage, package_ref=str(source), limits=ContractLimits())
    manifest = (stage / "apm.yml").read_bytes()
    lock = (stage / "apm.lock.yaml").read_bytes()
    raw = apm_backend.export_cyclonedx(manifest, lock, expected_backend=identity)
    document = json.loads(raw)
    assert document["bomFormat"] == "CycloneDX"
    assert document["specVersion"] == "1.5"
    assert document["components"]
    assert (stage / "apm.yml").read_bytes() == manifest
    assert (stage / "apm.lock.yaml").read_bytes() == lock


@pytest.mark.parametrize(
    "fields",
    [
        {"repo_url": "../style", "source": "local", "content_hash": "sha256:" + "a" * 64},
        {"repo_url": "team/style", "resolved_commit": "b" * 40},
        {"repo_url": "team/style", "host_type": "gitlab", "resolved_commit": "c" * 40},
        {
            "repo_url": "team/style",
            "source": "registry",
            "resolved_url": "oci://registry.example/team/style",
            "resolved_hash": "sha256:" + "d" * 64,
        },
    ],
)
def test_evidence_binding_matches_official_backend_inventory(fields: dict) -> None:
    from apmx.contracts.evidence import _matches_component
    from apmx.deps.lockfile import LockedDependency, LockFile

    dependency = LockedDependency(**fields)
    lock = LockFile()
    lock.add_dependency(dependency)
    identity = apm_backend.backend_identity(apm_backend.locate_backend())
    raw = apm_backend.export_cyclonedx(MANIFEST, lock.to_yaml().encode(), expected_backend=identity)
    (component,) = json.loads(raw)["components"]
    assert _matches_component(component, dependency)
    assert not _matches_component({**component, "bom-ref": "unrelated"}, dependency)
    assert not _matches_component({**component, "name": "different"}, dependency)
    assert not _matches_component({**component, "purl": component["purl"] + "?extra=1"}, dependency)


def test_packages_of_one_repository_at_one_commit_stay_apart() -> None:
    from apmx.contracts.evidence import _matches_component
    from apmx.deps.lockfile import LockedDependency, LockFile

    lock = LockFile()
    for version, folder in (("1", None), ("2", "skills/style"), ("3", "a b"), ("4", "deep")):
        lock.add_dependency(
            LockedDependency(
                "team/job",
                resolved_commit="b" * 40,
                version=version,
                virtual_path=folder,
                is_virtual=bool(folder),
            )
        )
    identity = apm_backend.backend_identity(apm_backend.locate_backend())
    raw = apm_backend.export_cyclonedx(MANIFEST, lock.to_yaml().encode(), expected_backend=identity)
    components = json.loads(raw)["components"]
    (name,) = {component["purl"] for component in components}
    assert {component["version"]: component["bom-ref"] for component in components} == {
        "1": name,
        "2": f"{name}#skills/style",
        "3": f"{name}#a%20b",
        "4": f"{name}#deep",
    }
    for component in components:
        owners = [dep for dep in lock.dependencies.values() if _matches_component(component, dep)]
        assert component["version"] in [dep.version for dep in owners]
