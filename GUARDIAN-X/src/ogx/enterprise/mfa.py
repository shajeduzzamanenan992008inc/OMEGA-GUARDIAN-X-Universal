"""Multi-factor authentication: TOTP and single-use recovery codes (ENT-03).

Implements RFC 4226 (HOTP) and RFC 6238 (TOTP) with SHA-1/256/512, a ±1 step
acceptance window, strict replay protection (a counter can never be accepted
twice) and constant-time code comparison. Recovery codes are generated from a
50-bit Crockford-style alphabet, stored only as per-code ``scrypt`` hashes, and
consumed exactly once.

The TOTP seed is a credential: it is sealed with the project's envelope
encryption (``crypto.EnvelopeCipher``, purpose ``mfa-totp``, AAD = subject) and
never written in clear text, logged, returned by ``status`` or included in audit
events. ``enroll`` is the only call that returns the seed, exactly once, because
the user must scan it.

Honest limits: this module does not implement WebAuthn/passkeys or push MFA.
The local keyring used by the default provider is a development/test KMS, so a
host attacker who can read both the key file and the MFA store can recover the
seed; production deployments must plug a managed KMS/HSM into
``ogx.enterprise.crypto.KMSProvider``. Lockout state is in-process; a scaled
deployment needs a shared throttle. These limits are recorded in
``docs/ENTERPRISE_AUTHENTICATION.md``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import struct
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..config import state_dir
from .crypto import EnvelopeCipher, KMSProvider, LocalKeyring
from .oidc import LoginThrottle

MFA_SCHEMA_VERSION = 1
TOTP_SECRET_BYTES = 20
TOTP_DIGITS = 6
TOTP_STEP_SECONDS = 30
TOTP_WINDOW = 1
SUPPORTED_TOTP_DIGESTS = {"sha1": hashlib.sha1, "sha256": hashlib.sha256,
                          "sha512": hashlib.sha512}
RECOVERY_CODE_COUNT = 10
RECOVERY_CODE_LENGTH = 10
RECOVERY_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
RECOVERY_SCRYPT_N = 2 ** 14
RECOVERY_SCRYPT_R = 8
RECOVERY_SCRYPT_P = 1
MAX_SUBJECT_LENGTH = 255
MAX_STORED_RECORDS = 10_000


class MfaError(RuntimeError):
    """Base class for MFA failures."""

    code = "mfa_failed"


class MfaNotEnrolled(MfaError):
    code = "mfa_not_enrolled"


class MfaAlreadyEnrolled(MfaError):
    code = "mfa_already_enrolled"


class InvalidMfaCode(MfaError):
    code = "invalid_mfa_code"


class MfaReplay(MfaError):
    code = "mfa_replay"


class MfaStoreError(MfaError):
    code = "mfa_store_error"


# ----------------------------------------------------------------------- TOTP
def generate_totp_secret() -> str:
    """Return a new 160-bit Base32 seed without padding."""

    return base64.b32encode(secrets.token_bytes(TOTP_SECRET_BYTES)).decode("ascii").rstrip("=")


def _secret_bytes(secret: str | bytes) -> bytes:
    if isinstance(secret, bytes):
        raw = secret
    else:
        text = "".join(str(secret or "").split()).upper().rstrip("=")
        if not text:
            raise ValueError("A TOTP seed is required.")
        text += "=" * (-len(text) % 8)
        try:
            raw = base64.b32decode(text, casefold=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("TOTP seed is not valid Base32.") from exc
    if len(raw) < 10:
        raise ValueError("TOTP seed is too short.")
    return raw


def hotp(secret: str | bytes, counter: int, *, digits: int = TOTP_DIGITS,
         algorithm: str = "sha1") -> str:
    """RFC 4226 HOTP value for ``counter``."""

    if isinstance(counter, bool) or not isinstance(counter, int):
        raise ValueError("HOTP counter must be an integer.")
    if not 0 <= counter <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("HOTP counter is outside the accepted range.")
    if not 6 <= int(digits) <= 10:
        raise ValueError("HOTP digits must be between 6 and 10.")
    digest = SUPPORTED_TOTP_DIGESTS.get(str(algorithm).lower().replace("-", ""))
    if digest is None:
        raise ValueError(f"Unsupported TOTP digest: {algorithm}")
    mac = hmac.new(_secret_bytes(secret), struct.pack(">Q", counter), digest).digest()
    offset = mac[-1] & 0x0F
    truncated = (
        ((mac[offset] & 0x7F) << 24)
        | (mac[offset + 1] << 16)
        | (mac[offset + 2] << 8)
        | mac[offset + 3]
    )
    return str(truncated % (10 ** int(digits))).zfill(int(digits))


def totp(secret: str | bytes, *, at: float | None = None, step: int = TOTP_STEP_SECONDS,
         digits: int = TOTP_DIGITS, algorithm: str = "sha1") -> str:
    """RFC 6238 TOTP value for the step containing ``at`` (unix seconds)."""

    if not 1 <= int(step) <= 3600:
        raise ValueError("TOTP step must be between 1 and 3600 seconds.")
    current = datetime.now(timezone.utc).timestamp() if at is None else float(at)
    return hotp(secret, int(current // int(step)), digits=digits, algorithm=algorithm)


@dataclass(frozen=True, slots=True)
class TotpVerification:
    valid: bool
    counter: int | None = None
    drift_steps: int = 0
    reason: str = ""


def verify_totp(secret: str | bytes, code: str, *, at: float | None = None,
                step: int = TOTP_STEP_SECONDS, digits: int = TOTP_DIGITS,
                window: int = TOTP_WINDOW, algorithm: str = "sha1",
                last_counter: int | None = None) -> TotpVerification:
    """Verify a TOTP code with replay protection.

    ``last_counter`` is the last accepted counter for this enrollment; a code
    whose counter is less than or equal to it is a replay and is refused even if
    it is otherwise valid (including inside the acceptance window).
    """

    text = str(code or "").replace(" ", "")
    if len(text) != int(digits) or not text.isdigit():
        return TotpVerification(False, reason="malformed")
    if not 0 <= int(window) <= 10:
        raise ValueError("TOTP window must be between 0 and 10 steps.")
    current_step = int((datetime.now(timezone.utc).timestamp() if at is None else float(at))
                       // int(step))
    matched: int | None = None
    for offset in range(-int(window), int(window) + 1):
        candidate_counter = current_step + offset
        if candidate_counter < 0:
            continue
        expected = hotp(secret, candidate_counter, digits=digits, algorithm=algorithm)
        if secrets.compare_digest(expected, text):
            matched = candidate_counter
            break
    if matched is None:
        return TotpVerification(False, reason="mismatch")
    if last_counter is not None and matched <= int(last_counter):
        return TotpVerification(False, matched, matched - current_step, "replay")
    return TotpVerification(True, matched, matched - current_step, "ok")


def otpauth_uri(secret: str, *, account_name: str, issuer: str = "OMEGA GUARDIAN X",
                digits: int = TOTP_DIGITS, step: int = TOTP_STEP_SECONDS,
                algorithm: str = "sha1") -> str:
    """Build an ``otpauth://totp`` enrollment URI for authenticator apps."""

    account = str(account_name or "").strip()
    if not account:
        raise ValueError("An account name is required for an otpauth URI.")
    label = urllib.parse.quote(f"{issuer}:{account}", safe="")
    query = urllib.parse.urlencode({
        "secret": secret,
        "issuer": issuer,
        "algorithm": algorithm.upper().replace("-", ""),
        "digits": int(digits),
        "period": int(step),
    })
    return f"otpauth://totp/{label}?{query}"


# ------------------------------------------------------------- recovery codes
def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """Generate human-transferable single-use codes (50 bits each)."""

    if not 1 <= int(count) <= 50:
        raise ValueError("Recovery-code count must be between 1 and 50.")
    codes: list[str] = []
    while len(codes) < int(count):
        raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(RECOVERY_CODE_LENGTH))
        formatted = f"{raw[:5]}-{raw[5:]}"
        if formatted not in codes:
            codes.append(formatted)
    return codes


def normalize_recovery_code(code: str) -> str:
    """Uppercase and remove separators/ambiguous characters from a code."""

    value = str(code or "").upper()
    translation = {ord("I"): "1", ord("L"): "1", ord("O"): "0", ord("U"): "V"}
    value = value.translate(translation)
    cleaned = "".join(character for character in value if character.isalnum())
    return cleaned


def _hash_recovery_code(code: str, salt: bytes) -> str:
    normalized = normalize_recovery_code(code)
    if len(normalized) != RECOVERY_CODE_LENGTH:
        raise ValueError("Recovery code has the wrong length.")
    digest = hashlib.scrypt(
        normalized.encode("ascii"), salt=salt,
        n=RECOVERY_SCRYPT_N, r=RECOVERY_SCRYPT_R, p=RECOVERY_SCRYPT_P,
        dklen=32, maxmem=128 * 1024 * 1024,
    )
    return digest.hex()


def _new_recovery_records(count: int) -> tuple[list[str], list[dict[str, Any]]]:
    codes = generate_recovery_codes(count)
    records = []
    for code in codes:
        salt = secrets.token_bytes(16)
        records.append({
            "id": secrets.token_hex(8),
            "salt": salt.hex(),
            "hash": _hash_recovery_code(code, salt),
            "created_at": _now_iso(),
            "used_at": None,
        })
    return codes, records


# -------------------------------------------------------------------- policy
@dataclass(frozen=True, slots=True)
class MfaPolicy:
    """Administrator-configurable MFA enforcement."""

    mode: str = "off"              # off | admins | all
    allow_recovery_codes: bool = True

    def __post_init__(self) -> None:
        if self.mode not in {"off", "admins", "all"}:
            raise ValueError("MFA mode must be 'off', 'admins' or 'all'.")

    def applies_to(self, roles: tuple[str, ...] | list[str]) -> bool:
        if self.mode == "off":
            return False
        if self.mode == "all":
            return True
        return any(role in {"owner", "admin"} for role in roles)

    def require_enrollment(self, roles: tuple[str, ...] | list[str],
                           enrolled: bool) -> bool:
        """Return True when this principal must enroll or cannot proceed."""

        return self.applies_to(roles) and not enrolled

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "allow_recovery_codes": self.allow_recovery_codes}


# --------------------------------------------------------------------- store
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat(timespec="seconds")


def _validate_subject(subject: str) -> str:
    value = str(subject or "").strip()
    if not value or len(value) > MAX_SUBJECT_LENGTH:
        raise ValueError("An MFA subject of 1..255 characters is required.")
    return value


class MfaStore:
    """File-backed MFA enrollment records (never contains a clear-text seed)."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else (
            state_dir() / "enterprise" / "mfa.json"
        )

    def _empty(self) -> dict[str, Any]:
        return {"schema": MFA_SCHEMA_VERSION, "subjects": {}}

    def _read(self) -> dict[str, Any]:
        if self.path.is_symlink():
            raise MfaStoreError("MFA store must not be a symlink.")
        if not self.path.exists():
            return self._empty()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MfaStoreError("MFA store is unreadable or corrupt.") from exc
        if not isinstance(data, dict) or data.get("schema") != MFA_SCHEMA_VERSION:
            raise MfaStoreError("Unsupported MFA store schema.")
        if not isinstance(data.get("subjects"), dict):
            raise MfaStoreError("MFA store is malformed.")
        return data

    def _write(self, data: dict[str, Any]) -> None:
        if self.path.parent.exists() and self.path.parent.is_symlink():
            raise MfaStoreError("MFA store directory must not be a symlink.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        scratch = self.path.with_name(f".{secrets.token_hex(8)}.mfa.tmp")
        payload = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
        descriptor = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(scratch, self.path)
        except BaseException:
            try:
                scratch.unlink()
            except OSError:  # pragma: no cover - already replaced
                pass
            raise
        try:
            os.chmod(self.path, 0o600)
        except OSError:  # pragma: no cover - Windows ACLs
            pass

    def get(self, subject: str) -> dict[str, Any] | None:
        return self._read()["subjects"].get(_validate_subject(subject))

    def put(self, subject: str, record: dict[str, Any]) -> None:
        data = self._read()
        if len(data["subjects"]) >= MAX_STORED_RECORDS and subject not in data["subjects"]:
            raise MfaStoreError("MFA store capacity is exhausted.")
        data["subjects"][_validate_subject(subject)] = record
        self._write(data)

    def delete(self, subject: str) -> bool:
        data = self._read()
        removed = data["subjects"].pop(_validate_subject(subject), None)
        if removed is not None:
            self._write(data)
        return removed is not None

    def subjects(self) -> list[str]:
        return sorted(self._read()["subjects"])


@dataclass(frozen=True, slots=True)
class MfaEnrollment:
    secret: str
    otpauth_uri: str


@dataclass(frozen=True, slots=True)
class MfaStatus:
    subject: str
    enrolled: bool
    active: bool
    confirmed_at: str | None
    recovery_codes_remaining: int
    created_at: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject": self.subject,
            "enrolled": self.enrolled,
            "active": self.active,
            "confirmed_at": self.confirmed_at,
            "recovery_codes_remaining": self.recovery_codes_remaining,
            "created_at": self.created_at,
        }


class MfaService:
    """Enrollment and verification of TOTP plus single-use recovery codes."""

    def __init__(self, *, store: MfaStore | None = None,
                 kms: KMSProvider | None = None,
                 throttle: LoginThrottle | None = None,
                 clock: Callable[[], datetime] = _now) -> None:
        self.store = store or MfaStore()
        self.kms = kms or LocalKeyring()
        self.cipher = EnvelopeCipher(self.kms, purpose="mfa-totp")
        self.throttle = throttle
        self._clock = clock

    # -------------------------------------------------------------- enroll
    def enroll(self, subject: str, *, account_name: str | None = None,
               issuer_name: str = "OMEGA GUARDIAN X") -> MfaEnrollment:
        subject = _validate_subject(subject)
        existing = self.store.get(subject)
        if existing is not None and existing.get("confirmed_at"):
            raise MfaAlreadyEnrolled("MFA is already active for this subject.")
        secret = generate_totp_secret()
        envelope = self.cipher.seal(secret, aad=subject.encode("utf-8"))
        record = {
            "totp": envelope,
            "digits": TOTP_DIGITS,
            "step": TOTP_STEP_SECONDS,
            "algorithm": "sha1",
            "created_at": self._clock().isoformat(timespec="seconds"),
            "confirmed_at": None,
            "last_counter": None,
            "recovery_codes": [],
            "disabled_at": None,
        }
        self.store.put(subject, record)
        return MfaEnrollment(
            secret=secret,
            otpauth_uri=otpauth_uri(secret, account_name=account_name or subject,
                                    issuer=issuer_name),
        )

    def confirm(self, subject: str, code: str, *, count: int = RECOVERY_CODE_COUNT) -> list[str]:
        subject = _validate_subject(subject)
        record = self.store.get(subject)
        if record is None:
            raise MfaNotEnrolled("No MFA enrollment exists for this subject.")
        if record.get("confirmed_at"):
            raise MfaAlreadyEnrolled("MFA is already active for this subject.")
        if record.get("disabled_at"):
            raise MfaNotEnrolled("MFA enrollment was disabled; enroll again.")
        secret = self._seed(subject, record)
        verification = verify_totp(secret, code, digits=int(record["digits"]),
                                   step=int(record["step"]),
                                   algorithm=str(record["algorithm"]))
        if not verification.valid:
            self._failure(subject)
            raise InvalidMfaCode("TOTP code is not valid.")
        codes, records = _new_recovery_records(count)
        record["confirmed_at"] = self._clock().isoformat(timespec="seconds")
        record["last_counter"] = verification.counter
        record["recovery_codes"] = records
        self.store.put(subject, record)
        self._success(subject)
        return codes

    # -------------------------------------------------------------- verify
    def verify(self, subject: str, code: str) -> bool:
        subject = _validate_subject(subject)
        record = self.store.get(subject)
        if record is None or not record.get("confirmed_at") or record.get("disabled_at"):
            raise MfaNotEnrolled("MFA is not active for this subject.")
        self._check_throttle(subject)
        secret = self._seed(subject, record)
        verification = verify_totp(
            secret, code, digits=int(record["digits"]), step=int(record["step"]),
            algorithm=str(record["algorithm"]), last_counter=record.get("last_counter"),
        )
        if not verification.valid:
            self._failure(subject)
            if verification.reason == "replay":
                raise MfaReplay("TOTP code has already been used.")
            raise InvalidMfaCode("TOTP code is not valid.")
        record["last_counter"] = verification.counter
        self.store.put(subject, record)
        self._success(subject)
        return True

    def verify_recovery_code(self, subject: str, code: str) -> bool:
        subject = _validate_subject(subject)
        record = self.store.get(subject)
        if record is None or not record.get("confirmed_at") or record.get("disabled_at"):
            raise MfaNotEnrolled("MFA is not active for this subject.")
        self._check_throttle(subject)
        try:
            normalized = normalize_recovery_code(code)
            if len(normalized) != RECOVERY_CODE_LENGTH:
                raise ValueError("wrong length")
            normalized.encode("ascii")
        except (ValueError, UnicodeEncodeError):
            self._failure(subject)
            raise InvalidMfaCode("Recovery code is not valid.")
        matched_id: str | None = None
        for entry in record.get("recovery_codes") or []:
            if entry.get("used_at"):
                continue
            try:
                salt = bytes.fromhex(str(entry["salt"]))
                expected = str(entry["hash"])
                candidate = _hash_recovery_code(normalized, salt)
            except (KeyError, ValueError, TypeError):
                continue
            if hmac.compare_digest(expected, candidate):
                matched_id = str(entry.get("id"))
                break
        if matched_id is None:
            self._failure(subject)
            raise InvalidMfaCode("Recovery code is not valid.")
        now = self._clock().isoformat(timespec="seconds")
        for entry in record["recovery_codes"]:
            if entry.get("id") == matched_id:
                entry["used_at"] = now
        self.store.put(subject, record)
        self._success(subject)
        return True

    # ------------------------------------------------------------- lifecycle
    def disable(self, subject: str) -> bool:
        subject = _validate_subject(subject)
        record = self.store.get(subject)
        if record is None:
            return False
        record["disabled_at"] = self._clock().isoformat(timespec="seconds")
        record["totp"] = None
        record["recovery_codes"] = []
        record["confirmed_at"] = None
        record["last_counter"] = None
        self.store.put(subject, record)
        return True

    def status(self, subject: str) -> MfaStatus:
        subject = _validate_subject(subject)
        record = self.store.get(subject) or {}
        remaining = sum(
            1 for entry in record.get("recovery_codes") or [] if not entry.get("used_at")
        )
        return MfaStatus(
            subject=subject,
            enrolled=bool(record),
            active=bool(record.get("confirmed_at")) and not record.get("disabled_at"),
            confirmed_at=record.get("confirmed_at"),
            recovery_codes_remaining=remaining,
            created_at=record.get("created_at"),
        )

    def regenerate_recovery_codes(self, subject: str,
                                  count: int = RECOVERY_CODE_COUNT) -> list[str]:
        subject = _validate_subject(subject)
        record = self.store.get(subject)
        if record is None or not record.get("confirmed_at") or record.get("disabled_at"):
            raise MfaNotEnrolled("MFA is not active for this subject.")
        codes, records = _new_recovery_records(count)
        record["recovery_codes"] = records
        self.store.put(subject, record)
        return codes

    # --------------------------------------------------------------- helpers
    def _seed(self, subject: str, record: dict[str, Any]) -> str:
        envelope = record.get("totp")
        if not isinstance(envelope, str):
            raise MfaNotEnrolled("No TOTP seed is stored for this subject.")
        try:
            return self.cipher.open(envelope, aad=subject.encode("utf-8"))
        except Exception as exc:  # pragma: no cover - provider failure path
            raise MfaStoreError("Stored TOTP seed could not be decrypted.") from exc

    def _check_throttle(self, subject: str) -> None:
        if self.throttle is not None:
            self.throttle.check(f"mfa:{subject}")

    def _failure(self, subject: str) -> None:
        if self.throttle is not None:
            self.throttle.record_failure(f"mfa:{subject}")

    def _success(self, subject: str) -> None:
        if self.throttle is not None:
            self.throttle.record_success(f"mfa:{subject}")


__all__ = [
    "InvalidMfaCode",
    "MfaAlreadyEnrolled",
    "MfaEnrollment",
    "MfaError",
    "MfaNotEnrolled",
    "MfaPolicy",
    "MfaReplay",
    "MfaService",
    "MfaStatus",
    "MfaStore",
    "MfaStoreError",
    "RECOVERY_CODE_COUNT",
    "SUPPORTED_TOTP_DIGESTS",
    "TotpVerification",
    "generate_recovery_codes",
    "generate_totp_secret",
    "hotp",
    "normalize_recovery_code",
    "otpauth_uri",
    "sanitize_audit_fields",
    "totp",
    "verify_totp",
]
