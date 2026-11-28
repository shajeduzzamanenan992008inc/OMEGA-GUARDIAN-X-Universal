"""TOTP and recovery-code tests (ENT-03)."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ogx.enterprise.crypto import LocalKeyring
from ogx.enterprise.mfa import (
    InvalidMfaCode,
    MfaAlreadyEnrolled,
    MfaNotEnrolled,
    MfaPolicy,
    MfaReplay,
    MfaService,
    MfaStore,
    generate_recovery_codes,
    generate_totp_secret,
    hotp,
    normalize_recovery_code,
    otpauth_uri,
    totp,
    verify_totp,
)
from ogx.enterprise.oidc import LoginThrottle, ThrottledError

SEED = b"12345678901234567890"


def _service(tmp_path: Path, **kwargs) -> MfaService:
    return MfaService(
        store=MfaStore(tmp_path / "mfa.json"),
        kms=LocalKeyring(tmp_path / "kms.json"),
        **kwargs,
    )


def _activate(service: MfaService, subject: str = "alice@example.com"):
    enrollment = service.enroll(subject)
    codes = service.confirm(subject, totp(enrollment.secret))
    return enrollment, codes


# --------------------------------------------------------------- RFC vectors
def test_hotp_rfc4226_vectors():
    expected = ["755224", "287082", "359152", "969429", "338314",
                "254676", "287922", "162583", "399871", "520489"]
    assert [hotp(SEED, counter) for counter in range(10)] == expected


@pytest.mark.parametrize(
    ("at", "expected"),
    [(59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"),
     (1234567890, "89005924"), (2000000000, "69279037"),
     (20000000000, "65353130")],
)
def test_totp_rfc6238_sha1_vectors(at, expected):
    assert totp(SEED, at=at, digits=8) == expected


def test_totp_verification_window_and_replay():
    now = 1_700_000_000
    code = totp(SEED, at=now)
    accepted = verify_totp(SEED, code, at=now)
    assert accepted.valid and accepted.drift_steps == 0

    # A code one step ahead is accepted inside the ±1 window ...
    ahead = totp(SEED, at=now + 30)
    assert verify_totp(SEED, ahead, at=now).valid

    # ... but never twice (counter must strictly increase).
    replay = verify_totp(SEED, code, at=now, last_counter=accepted.counter)
    assert replay.valid is False and replay.reason == "replay"

    # Malformed codes are rejected without raising.
    assert verify_totp(SEED, "12345", at=now).reason == "malformed"
    assert verify_totp(SEED, "abcdef", at=now).reason == "malformed"
    assert verify_totp(SEED, "000000", at=now).reason in {"mismatch", "malformed"}


def test_totp_digest_and_secret_validation():
    assert len(totp(SEED, at=59, digits=6, algorithm="sha256")) == 6
    with pytest.raises(ValueError):
        hotp(SEED, -1)
    with pytest.raises(ValueError):
        hotp("not base32!", 0)
    with pytest.raises(ValueError):
        totp(SEED, at=59, digits=4)
    with pytest.raises(ValueError):
        totp(SEED, at=59, algorithm="md5")


def test_otpauth_uri_and_secret_shape():
    secret = generate_totp_secret()
    assert len(secret) == 32
    uri = otpauth_uri(secret, account_name="alice@example.com", issuer="OGX")
    assert uri.startswith("otpauth://totp/")
    assert "secret=" + secret in uri
    assert "issuer=OGX" in uri
    assert "code_challenge" not in uri


# ------------------------------------------------------------- enrollment
def test_enrollment_requires_confirmation_before_activation(tmp_path):
    service = _service(tmp_path)
    enrollment = service.enroll("alice@example.com")
    status = service.status("alice@example.com")
    assert status.enrolled and not status.active
    with pytest.raises(MfaNotEnrolled):
        service.verify("alice@example.com", totp(enrollment.secret))

    codes = service.confirm("alice@example.com", totp(enrollment.secret))
    assert len(codes) == 10
    assert service.status("alice@example.com").active
    with pytest.raises(MfaAlreadyEnrolled):
        service.enroll("alice@example.com")


def test_wrong_confirmation_code_does_not_activate(tmp_path):
    service = _service(tmp_path)
    enrollment = service.enroll("alice@example.com")
    with pytest.raises(InvalidMfaCode):
        service.confirm("alice@example.com", "000000")
    assert service.status("alice@example.com").active is False
    # The seed survives a failed confirmation, so the real code still works.
    service.confirm("alice@example.com", totp(enrollment.secret))
    assert service.status("alice@example.com").active is True


def test_verification_rejects_replayed_totp(tmp_path):
    service = _service(tmp_path)
    enrollment, _ = _activate(service)
    # Use the next step so the acceptance window admits a counter newer than the
    # one consumed during confirmation, then replay exactly that code.
    code = totp(enrollment.secret, at=time.time() + 30)
    assert service.verify("alice@example.com", code) is True
    with pytest.raises(MfaReplay):
        service.verify("alice@example.com", code)


def test_recovery_codes_are_single_use(tmp_path):
    service = _service(tmp_path)
    _, codes = _activate(service)
    assert service.verify_recovery_code("alice@example.com", codes[0]) is True
    assert service.status("alice@example.com").recovery_codes_remaining == 9
    with pytest.raises(InvalidMfaCode):
        service.verify_recovery_code("alice@example.com", codes[0])
    # Codes are case- and separator-insensitive for the user's convenience.
    assert service.verify_recovery_code(
        "alice@example.com", codes[1].lower().replace("-", " ")) is True


def test_recovery_code_normalization_and_generation():
    codes = generate_recovery_codes(5)
    assert len(codes) == len(set(codes)) == 5
    for code in codes:
        assert len(normalize_recovery_code(code)) == 10
    assert normalize_recovery_code("abcde-fghij").startswith("ABCDE")
    assert normalize_recovery_code("O0I1L")  # ambiguous characters are mapped
    with pytest.raises(ValueError):
        generate_recovery_codes(0)


def test_recovery_code_regeneration_invalidates_old_codes(tmp_path):
    service = _service(tmp_path)
    _, codes = _activate(service)
    fresh = service.regenerate_recovery_codes("alice@example.com", count=3)
    assert len(fresh) == 3
    with pytest.raises(InvalidMfaCode):
        service.verify_recovery_code("alice@example.com", codes[0])
    assert service.verify_recovery_code("alice@example.com", fresh[0]) is True


def test_disable_erases_seed_and_blocks_verification(tmp_path):
    service = _service(tmp_path)
    enrollment, codes = _activate(service)
    assert service.disable("alice@example.com") is True
    status = service.status("alice@example.com")
    assert not status.active and status.recovery_codes_remaining == 0
    with pytest.raises(MfaNotEnrolled):
        service.verify("alice@example.com", totp(enrollment.secret))
    raw = (tmp_path / "mfa.json").read_text(encoding="utf-8")
    assert enrollment.secret not in raw
    assert codes[0] not in raw


def test_seed_and_recovery_codes_are_not_stored_in_clear(tmp_path):
    service = _service(tmp_path)
    enrollment, codes = _activate(service)
    raw = (tmp_path / "mfa.json").read_text(encoding="utf-8")
    assert enrollment.secret not in raw
    for code in codes:
        assert code not in raw
        assert normalize_recovery_code(code) not in raw
    document = json.loads(raw)
    record = document["subjects"]["alice@example.com"]
    assert "totp" in record and record["totp"]
    assert record["recovery_codes"][0]["hash"] != normalize_recovery_code(codes[0])


def test_status_never_returns_the_seed(tmp_path):
    service = _service(tmp_path)
    _activate(service)
    payload = service.status("alice@example.com").to_dict()
    assert "secret" not in payload and "totp" not in payload


def test_mfa_policy_modes():
    assert MfaPolicy(mode="off").applies_to(("owner",)) is False
    assert MfaPolicy(mode="admins").applies_to(("admin",)) is True
    assert MfaPolicy(mode="admins").applies_to(("developer",)) is False
    assert MfaPolicy(mode="all").applies_to(("viewer",)) is True
    assert MfaPolicy(mode="all").require_enrollment(("viewer",), enrolled=False) is True
    assert MfaPolicy(mode="all").require_enrollment(("viewer",), enrolled=True) is False
    with pytest.raises(ValueError):
        MfaPolicy(mode="sometimes")


def test_repeated_failures_lock_the_enrollment(tmp_path):
    clock = {"now": 1000.0}
    throttle = LoginThrottle(
        max_failures=3, window_seconds=60, lockout_seconds=120,
        clock=lambda: clock["now"],
    )
    service = _service(tmp_path, throttle=throttle)
    _activate(service)
    for _ in range(3):
        with pytest.raises(InvalidMfaCode):
            service.verify("alice@example.com", "000000")
    with pytest.raises(ThrottledError):
        service.verify("alice@example.com", "000000")


def test_mfa_store_rejects_symlinks_and_corruption(tmp_path):
    import os

    path = tmp_path / "mfa.json"
    path.write_text("{broken", encoding="utf-8")
    service = MfaService(store=MfaStore(path), kms=LocalKeyring(tmp_path / "kms.json"))
    with pytest.raises(Exception):
        service.enroll("alice@example.com")

    real = tmp_path / "real.json"
    real.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    try:
        os.symlink(real, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not available on this host")
    with pytest.raises(Exception):
        MfaStore(link).get("alice@example.com")


def test_seed_uses_the_configured_kms_provider(tmp_path):
    service = _service(tmp_path)
    enrollment = service.enroll("alice@example.com")
    record = MfaStore(tmp_path / "mfa.json").get("alice@example.com")
    assert isinstance(record["totp"], str)
    assert enrollment.secret not in record["totp"]
    # A different keyring cannot decrypt the seed, so verification fails shut.
    other = MfaService(
        store=MfaStore(tmp_path / "mfa.json"), kms=LocalKeyring(tmp_path / "other.json"))
    with pytest.raises(Exception):
        other.confirm("alice@example.com", totp(enrollment.secret))
