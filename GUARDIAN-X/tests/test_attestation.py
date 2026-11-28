"""Signed host attestation tests (ID-14)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

# Attestations sign with `cryptography`, which ships only with the optional
# [auth] extra; the base install is stdlib-only, so skip without it.
pytest.importorskip("cryptography", reason="Attestation tests need the omega-guardian-x[auth] extra")

from ogx import cli
from ogx.enterprise.attestation import (
    AttestationKeyring,
    AttestationValidationError,
    MeasurementError,
    ReplayCache,
    ReplayDetected,
    RevokedKey,
    SignatureError,
    UntrustedKey,
    canonical_json,
    create_attestation,
    load_attestation,
    load_trust_store,
    measure_files,
    verify_attestation,
)

HOST = {
    "host_id": "11111111-1111-1111-1111-111111111111",
    "binding_hash": "sha256:" + "a" * 64,
    "binding_kind": "strong",
    "platform": {"system": "Windows", "machine": "AMD64"},
}


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "sub").mkdir(parents=True)
    (root / "a.txt").write_text("hello", encoding="utf-8")
    (root / "sub" / "b.txt").write_text("world", encoding="utf-8")
    return root


def _keyring(tmp_path: Path) -> AttestationKeyring:
    return AttestationKeyring(tmp_path / "keys")


def _document(tmp_path: Path, keyring: AttestationKeyring | None = None,
              root: Path | None = None, **overrides):
    root = root or _project(tmp_path)
    return create_attestation(
        project_root=root, project_id="proj-1", host=HOST,
        keyring=keyring or _keyring(tmp_path),
        files=overrides.pop("files", ["a.txt", "sub/b.txt"]),
        **overrides,
    )


def test_create_and_verify_binds_project_host_and_files(tmp_path):
    root = _project(tmp_path)
    keyring = _keyring(tmp_path)
    document = _document(tmp_path, keyring, root)
    assert document["schema"] == "ogx-host-attestation/1"
    assert document["host"]["host_id"] == HOST["host_id"]
    assert document["measurements"]["count"] == 2
    assert document["signature"]["algorithm"] == "ed25519"

    report = verify_attestation(
        document, trust=keyring, project_root=root,
        expected_project_id="proj-1", expected_host_id=HOST["host_id"],
    )
    assert report["valid"] is True
    assert report["files_verified"] == 2
    assert report["project_digest"] == document["project"]["root_digest"]
    assert report["key_id"] == document["issuer"]["key_id"]


def test_canonical_json_is_order_independent(tmp_path):
    assert canonical_json({"b": 1, "a": {"y": 2, "x": 3}}) == canonical_json(
        {"a": {"x": 3, "y": 2}, "b": 1})


def test_any_document_tampering_breaks_the_signature(tmp_path):
    root = _project(tmp_path)
    keyring = _keyring(tmp_path)
    document = _document(tmp_path, keyring, root)
    for mutation in (
        lambda d: d["project"].__setitem__("id", "proj-2"),
        lambda d: d["host"].__setitem__("host_id", "other-host"),
        lambda d: d["measurements"].__setitem__("aggregate", "sha256:" + "0" * 64),
        lambda d: d["measurements"]["files"][0].__setitem__("sha256", "0" * 64),
        lambda d: d["measurements"].__setitem__("count", 99),
    ):
        tampered = json.loads(json.dumps(document))
        mutation(tampered)
        with pytest.raises(SignatureError):
            verify_attestation(tampered, trust=keyring, project_root=root,
                               replay_cache=ReplayCache())


def test_changed_file_fails_measurement_verification(tmp_path):
    root = _project(tmp_path)
    keyring = _keyring(tmp_path)
    document = _document(tmp_path, keyring, root)
    (root / "a.txt").write_text("changed", encoding="utf-8")
    with pytest.raises(MeasurementError, match="changed"):
        verify_attestation(document, trust=keyring, project_root=root,
                           replay_cache=ReplayCache())


def test_untrusted_and_revoked_keys_are_refused(tmp_path):
    root = _project(tmp_path)
    keyring = _keyring(tmp_path)
    document = _document(tmp_path, keyring, root)
    stranger = _keyring(tmp_path / "other")

    with pytest.raises(UntrustedKey):
        verify_attestation(document, trust=stranger, project_root=root,
                           replay_cache=ReplayCache())

    key_id = document["issuer"]["key_id"]
    trust = keyring.export_trust()
    mapping = load_trust_store(_write(tmp_path / "trust.json", trust))
    assert verify_attestation(
        document, trust=mapping, project_root=root,
        replay_cache=ReplayCache())["valid"] is True

    keyring.revoke(key_id)
    with pytest.raises((UntrustedKey, RevokedKey)):
        verify_attestation(document, trust=keyring, project_root=root,
                           replay_cache=ReplayCache())
    with pytest.raises(RevokedKey):
        verify_attestation(document, trust=mapping, project_root=root,
                           replay_cache=ReplayCache(), revoked_keys=[key_id])


def test_rotation_keeps_old_attestations_verifiable(tmp_path):
    root = _project(tmp_path)
    keyring = _keyring(tmp_path)
    document = _document(tmp_path, keyring, root)
    old_key = document["issuer"]["key_id"]
    new_key = keyring.rotate()
    assert new_key != old_key
    assert verify_attestation(
        document, trust=keyring, project_root=root,
        replay_cache=ReplayCache())["valid"] is True

    document["runtime"]["python"] = "0.0.0"  # tamper: signature no longer matches
    with pytest.raises(SignatureError):
        verify_attestation(document, trust=keyring, project_root=root,
                           replay_cache=ReplayCache())


def test_expiry_future_issue_and_max_age(tmp_path):
    root = _project(tmp_path)
    keyring = _keyring(tmp_path)
    now = datetime.now(timezone.utc)

    expired = _document(tmp_path, keyring, root,
                        issued_at=now - timedelta(hours=2), ttl_seconds=60)
    with pytest.raises(AttestationValidationError, match="expired"):
        verify_attestation(expired, trust=keyring, project_root=root,
                           replay_cache=ReplayCache())

    future = _document(tmp_path, keyring, root,
                       issued_at=now + timedelta(hours=1), ttl_seconds=60)
    with pytest.raises(AttestationValidationError, match="future"):
        verify_attestation(future, trust=keyring, project_root=root,
                           replay_cache=ReplayCache())

    fresh = _document(tmp_path, keyring, root)
    with pytest.raises(AttestationValidationError, match="maximum age"):
        verify_attestation(fresh, trust=keyring, project_root=root,
                           max_age_seconds=0, replay_cache=ReplayCache())


def test_project_and_host_binding_mismatch(tmp_path):
    root = _project(tmp_path)
    keyring = _keyring(tmp_path)
    document = _document(tmp_path, keyring, root)
    with pytest.raises(AttestationValidationError, match="different project"):
        verify_attestation(document, trust=keyring, project_root=root,
                           expected_project_id="proj-2", replay_cache=ReplayCache())
    with pytest.raises(AttestationValidationError, match="different host"):
        verify_attestation(document, trust=keyring, project_root=root,
                           expected_host_id="other", replay_cache=ReplayCache())
    with pytest.raises(AttestationValidationError, match="project digest"):
        verify_attestation(document, trust=keyring, project_root=root,
                           expected_project_digest="sha256:" + "0" * 64,
                           replay_cache=ReplayCache())


def test_nonce_replay_is_refused(tmp_path):
    root = _project(tmp_path)
    keyring = _keyring(tmp_path)
    cache = ReplayCache(tmp_path / "replay.json")
    document = _document(tmp_path, keyring, root, nonce="n" * 32)
    verify_attestation(document, trust=keyring, project_root=root, replay_cache=cache)
    with pytest.raises(ReplayDetected):
        verify_attestation(document, trust=keyring, project_root=root, replay_cache=cache)

    # A fresh cache still refuses replay within the same process-global store?
    # No: a separate cache is a separate replay boundary, which is exactly why
    # durable/shared nonce storage is documented as an external dependency.
    other = ReplayCache()
    verify_attestation(document, trust=keyring, project_root=root, replay_cache=other)


def test_measurements_reject_traversal_symlinks_and_missing_files(tmp_path):
    root = _project(tmp_path)
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")
    with pytest.raises(MeasurementError, match="escapes"):
        measure_files(root, ["../outside.txt"])
    with pytest.raises(MeasurementError):
        measure_files(root, ["missing.txt"])
    with pytest.raises(MeasurementError):
        measure_files(root, ["sub"])
    with pytest.raises(MeasurementError):
        measure_files(root, [])

    link = root / "link.txt"
    try:
        os.symlink(root / "a.txt", link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not available on this host")
    with pytest.raises(MeasurementError, match="symlink"):
        measure_files(root, ["link.txt"])


def test_duplicate_and_absolute_measurement_paths(tmp_path):
    root = _project(tmp_path)
    measurements, _ = measure_files(root, ["a.txt", "a.txt", root / "a.txt"])
    assert len(measurements) == 1
    with pytest.raises(MeasurementError):
        measure_files(root, [str(tmp_path / "outside.txt")])


def test_verification_without_measurement_rehash(tmp_path):
    root = _project(tmp_path)
    keyring = _keyring(tmp_path)
    document = _document(tmp_path, keyring, root)
    report = verify_attestation(
        document, trust=keyring, verify_measurements=False,
        replay_cache=ReplayCache())
    assert report["measurements_verified"] is False
    assert report["files_verified"] == 0


def test_trust_export_contains_only_public_material(tmp_path):
    keyring = _keyring(tmp_path)
    keyring.create_key()
    trust = keyring.export_trust()
    serialized = json.dumps(trust)
    assert "public_key" in serialized
    assert "private" not in serialized
    assert all("public_key" in key for key in trust["keys"])


def test_keyring_files_are_private_and_describe_hides_material(tmp_path):
    keyring = _keyring(tmp_path)
    key_id = keyring.create_key()
    description = keyring.describe()
    assert description["active_key_id"] == key_id
    serialized = json.dumps(description)
    assert "PRIVATE KEY" not in serialized
    pem_files = list((tmp_path / "keys").glob("*.pem"))
    assert len(pem_files) == 1
    contents = pem_files[0].read_text(encoding="utf-8")
    assert "PRIVATE KEY" in contents
    assert "private_key" not in serialized


def test_load_attestation_rejects_bad_json(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(AttestationValidationError):
        load_attestation(path)


def _write(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_cli_creates_and_verifies_an_attestation(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OGX_HOME", str(tmp_path / "home"))
    root = _project(tmp_path)
    keys = tmp_path / "keys"
    out = tmp_path / "attestation.json"

    assert cli.main([
        "enterprise", "attestation-key-init", "--key-directory", str(keys),
    ]) == 0
    capsys.readouterr()

    assert cli.main([
        "enterprise", "attestation-create", "--root", str(root),
        "--project-id", "proj-1", "--files", "a.txt,sub/b.txt",
        "--key-directory", str(keys), "--out", str(out),
    ]) == 0
    capsys.readouterr()
    document = json.loads(out.read_text(encoding="utf-8"))
    assert document["project"]["id"] == "proj-1"

    assert cli.main([
        "enterprise", "attestation-verify", "--file", str(out),
        "--root", str(root), "--project-id", "proj-1",
        "--key-directory", str(keys),
    ]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["valid"] is True

    assert cli.main([
        "enterprise", "attestation-verify", "--file", str(out),
        "--root", str(root), "--project-id", "different",
        "--key-directory", str(keys),
    ]) == 2
