"""Offline verification for portable second-machine migration manifests."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ogx.migration import (
    MigrationError,
    _manifest_digest,
    build_manifest,
    import_manifest,
    load_manifest,
    validate_manifest,
    verify_manifest,
    write_manifest,
)
from ogx.pap.host_identity import (
    create_host_identity,
    load_host_identity,
    verify_host_identity,
)
from ogx.pap.identity import create_identity

BINDING_A = {
    "kind": "hostname+user",
    "binding_hash": "sha256:" + "a" * 64,
    "system": "Linux",
    "machine": "x86_64",
    "node": "machine-a",
    "user": "alice",
}
BINDING_B = {
    "kind": "hostname+user",
    "binding_hash": "sha256:" + "b" * 64,
    "system": "Windows",
    "machine": "AMD64",
    "node": "machine-b",
    "user": "bob",
}
BINDING_C = {
    "kind": "hostname+user",
    "binding_hash": "sha256:" + "c" * 64,
    "system": "Darwin",
    "machine": "arm64",
    "node": "machine-c",
    "user": "carol",
}


def _project(tmp_path: Path, name: str = "project") -> Path:
    root = tmp_path / name
    root.mkdir()
    create_identity(root, project_name=name, ogx_version="test")
    (root / ".guardian-x" / "config.json").write_text('{"mode": "safe"}\n', encoding="utf-8")
    (root / ".guardian-x" / "policy.json").write_text('{"allow": []}\n', encoding="utf-8")
    return root


def _copy(tmp_path: Path, source: Path, name: str = "dest") -> Path:
    destination = tmp_path / name
    shutil.copytree(source, destination)
    return destination


def test_manifest_roundtrip_and_digest(tmp_path):
    root = _project(tmp_path)
    manifest = build_manifest(root)

    validate_manifest(manifest)
    assert manifest["schema_version"] == "ogx.machine-manifest/1"
    assert manifest["project"]["project_id"]
    assert manifest["manifest_hash"] == _manifest_digest(manifest)
    paths = {entry["path"] for entry in manifest["config"]}
    assert ".guardian-x/identity.json" in paths
    assert ".guardian-x/config.json" in paths

    destination = tmp_path / "manifest.json"
    write_manifest(manifest, destination)
    loaded = load_manifest(destination)
    assert loaded == manifest


def test_machine_local_and_secret_files_are_excluded(tmp_path):
    root = _project(tmp_path)
    guardian = root / ".guardian-x"
    for name, content in {
        "host.json": "{}",
        "kms-keys.json": "{}",
        ".env": "SECRET=1",
        "id_ed25519": "key",
        "registry.db": "db",
    }.items():
        (guardian / name).write_text(content, encoding="utf-8")
    manifest = build_manifest(root)
    paths = {entry["path"] for entry in manifest["config"]}
    assert not any(name in paths for name in ("host.json", "kms-keys.json", ".env"))
    assert not any(path.endswith((".db", ".key")) for path in paths)
    assert "host.json" in manifest["excluded_state"]


def test_tampered_manifest_is_rejected(tmp_path):
    manifest = build_manifest(_project(tmp_path))
    manifest["project"]["project_name"] = "attacker"
    with pytest.raises(MigrationError) as excinfo:
        validate_manifest(manifest)
    assert excinfo.value.code == "digest_mismatch"


def test_traversal_and_absolute_paths_are_rejected(tmp_path):
    manifest = build_manifest(_project(tmp_path))
    for bad in ("../outside", "/etc/passwd", "C:/Windows/system.ini", "a/../../b", "~/x"):
        candidate = json.loads(json.dumps(manifest))
        candidate["config"][0]["path"] = bad
        with pytest.raises(MigrationError) as excinfo:
            validate_manifest(candidate)
        assert excinfo.value.code in {"invalid_path", "digest_mismatch"}


def test_unsupported_schema_is_rejected(tmp_path):
    manifest = build_manifest(_project(tmp_path))
    manifest["schema_version"] = "ogx.machine-manifest/999"
    with pytest.raises(MigrationError) as excinfo:
        validate_manifest(manifest)
    assert excinfo.value.code == "unsupported_schema"


def test_verify_preserves_identity_across_a_copy(tmp_path):
    source = _project(tmp_path)
    manifest = build_manifest(source)
    destination = _copy(tmp_path, source)
    report = verify_manifest(manifest, destination)
    assert report["ok"] is True
    assert report["project"]["match"] is True
    assert report["runtime"]["compatible"] is True
    assert len(report["config_verified"]) == len(manifest["config"])


def test_changed_config_is_detected(tmp_path):
    source = _project(tmp_path)
    manifest = build_manifest(source)
    destination = _copy(tmp_path, source)
    (destination / ".guardian-x" / "config.json").write_text('{"mode": "evil"}\n', encoding="utf-8")
    with pytest.raises(MigrationError) as excinfo:
        verify_manifest(manifest, destination)
    assert excinfo.value.code == "config_mismatch"


def test_wrong_project_identity_is_refused(tmp_path):
    source = _project(tmp_path)
    manifest = build_manifest(source)
    other = tmp_path / "other"
    other.mkdir()
    create_identity(other, project_name="other", ogx_version="test")
    with pytest.raises(MigrationError) as excinfo:
        verify_manifest(manifest, other)
    assert excinfo.value.code == "project_identity_mismatch"


def test_foreign_host_is_read_only_until_adopted(tmp_path):
    project = _project(tmp_path)
    source_state = tmp_path / "state-a"
    create_host_identity(source_state, confirm=True, binding=BINDING_A)
    manifest = build_manifest(project, state_root=source_state)
    assert manifest["source_host"]["host_id"]
    assert manifest["source_host"]["binding_kind"] == "hostname+user"

    destination_state = tmp_path / "state-b"
    create_host_identity(destination_state, confirm=True, binding=BINDING_A)

    before = verify_host_identity(state_root=destination_state, binding=BINDING_B)
    assert before["state"] == "foreign_or_renamed"
    assert before["access"] == "read_only"

    report = verify_manifest(manifest, project, state_root=destination_state, binding=BINDING_B)
    assert report["host"]["state_before"] == "foreign_or_renamed"
    assert report["host"]["action"] == "required"
    assert report["host"]["write_access"] is False

    adopted = import_manifest(
        manifest,
        _copy(tmp_path, project),
        state_root=destination_state,
        binding=BINDING_B,
        adopt_host=True,
        confirm=True,
    )
    assert adopted["host"]["action"] == "adopted"
    assert adopted["host"]["write_access"] is True
    after_identity = load_host_identity(destination_state)
    assert after_identity is not None
    assert after_identity.binding_hash == BINDING_B["binding_hash"]


def test_import_requires_confirmation(tmp_path):
    project = _project(tmp_path)
    manifest = build_manifest(project)
    with pytest.raises(MigrationError) as excinfo:
        import_manifest(manifest, project)
    assert excinfo.value.code == "confirmation_required"


def test_runtime_mismatch_is_reported_as_a_warning(tmp_path):
    project = _project(tmp_path)
    manifest = build_manifest(project)
    manifest["runtime"]["python"] = "3.7"
    manifest["runtime"]["ogx_version"] = "0.0.0"
    manifest["manifest_hash"] = _manifest_digest(manifest)
    report = verify_manifest(manifest, project)
    assert report["runtime"]["compatible"] is False
    assert any("Python" in warning for warning in report["warnings"])


def test_manifest_size_limit_and_symlink_refusal(tmp_path):
    big = tmp_path / "big.json"
    big.write_text("x" * (300_000), encoding="utf-8")
    with pytest.raises(MigrationError) as excinfo:
        load_manifest(big)
    assert excinfo.value.code in {"invalid_manifest", "manifest_too_large"}


def test_cli_export_verify_and_guarded_import(tmp_path, capsys):
    from ogx.cli import main

    project = _project(tmp_path)
    state_a = tmp_path / "cli-state-a"
    create_host_identity(state_a, confirm=True, binding=BINDING_A)
    manifest_path = tmp_path / "manifest.json"
    assert main(["migration", "export", str(project), "--output", str(manifest_path),
                 "--state-root", str(state_a)]) == 0
    assert manifest_path.is_file()

    destination = _copy(tmp_path, project)
    state_b = tmp_path / "cli-state-b"
    create_host_identity(state_b, confirm=True, binding=BINDING_A)
    assert main(["migration", "verify", str(destination), str(manifest_path),
                 "--state-root", str(state_b)]) == 0
    assert main(["migration", "import", str(destination), str(manifest_path),
                 "--state-root", str(state_b)]) == 2
    assert main(["migration", "import", str(destination), str(manifest_path),
                 "--state-root", str(state_b), "--adopt-host", "--confirm"]) == 0
    capsys.readouterr()


def test_symlinked_workspace_is_refused(tmp_path):
    source = _project(tmp_path)
    manifest = build_manifest(source)
    link = tmp_path / "link"
    try:
        link.symlink_to(source, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable on this host")
    with pytest.raises(MigrationError) as excinfo:
        verify_manifest(manifest, link)
    assert excinfo.value.code == "invalid_project"
