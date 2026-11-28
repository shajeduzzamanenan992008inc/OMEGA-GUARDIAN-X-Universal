"""Versioned, signed host attestations (ID-14).

An attestation is a canonical JSON document that binds **who** (host identity),
**what** (project identity and file integrity measurements), **where** (coarse
runtime facts) and **when** (issue/expiry/nonce) together under an Ed25519
signature. It exists so a remote peer (or a later operator) can verify that a
manifest really came from a specific project on a specific host, without
trusting the transport or a mutable local file.

Structure (``schema = "ogx-host-attestation/1"``)::

    {
      "schema": "ogx-host-attestation/1",
      "attestation_id": "att_...",
      "nonce": "<base64url, 32 bytes>",
      "issued_at": "2026-11-28T09:00:00+00:00",
      "expires_at": "2026-11-28T09:15:00+00:00",
      "project": {"id": "...", "root_digest": "sha256:..."},
      "host": {"host_id": "...", "binding_hash": "sha256:...", ...},
      "runtime": {"python": "...", "implementation": "...", "system": "...",
                   "machine": "..."},
      "measurements": {"algorithm": "sha256",
                        "files": [{"path": "...", "sha256": "..."}],
                        "aggregate": "sha256:..."},
      "issuer": {"key_id": "ak_...", "algorithm": "ed25519"},
      "signature": {"algorithm": "ed25519", "key_id": "ak_...",
                     "value": "<base64url>"}
    }

Security properties implemented here:

* signatures cover the exact canonical bytes (sorted keys, no whitespace), so
  field reordering or Unicode tricks change the signed payload;
* verification resolves keys only from the caller's explicit trust store —
  never from the document — and refuses revoked keys;
* expiry, future-issue, maximum-age, project-id, host-id and nonce checks are
  mandatory; nonces are consumed exactly once through a replay cache;
* file measurements reject absolute paths, ``..`` traversal, symlinks and
  non-regular files, and are bounded in count and size;
* private keys are 0600 files outside the project tree, rotation keeps old keys
  for verification as ``retired``, and revocation immediately stops acceptance.

Honest limits: Ed25519 via the maintained ``cryptography`` package (optional
``auth`` extra). Trust roots and organization-wide policy are owner decisions
(D2/D3 in ``docs/OWNER_DECISIONS_AND_EXTERNAL_PREREQUISITES.md``); this module
implements the mechanism and refuses to invent an authority. There is no remote
transparency log; a compromised host with the signing key can still sign false
attestations, which is why key custody is an owner decision. See
``docs/ATTESTATION_THREAT_MODEL.md``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import platform
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from ..config import state_dir

SCHEMA = "ogx-host-attestation/1"
KEYRING_SCHEMA = 1
DEFAULT_TTL_SECONDS = 900
MAX_TTL_SECONDS = 24 * 3600
MAX_FILES = 10_000
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
MAX_NONCE_LENGTH = 128
MIN_NONCE_LENGTH = 16
MAX_REPLAY_ENTRIES = 100_000


class AttestationError(RuntimeError):
    code = "attestation_error"


class AttestationDependencyError(AttestationError):
    code = "attestation_dependency_missing"


class AttestationValidationError(AttestationError):
    code = "invalid_attestation"


class SignatureError(AttestationError):
    code = "invalid_signature"


class UntrustedKey(AttestationError):
    code = "untrusted_key"


class RevokedKey(AttestationError):
    code = "revoked_key"


class ReplayDetected(AttestationError):
    code = "replay_detected"


class MeasurementError(AttestationError):
    code = "measurement_mismatch"


class KeyringError(AttestationError):
    code = "keyring_error"


# ----------------------------------------------------------------- utilities
def _crypto():
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError as exc:  # pragma: no cover - explicit dependency test
        raise AttestationDependencyError(
            "Host attestations require the optional 'auth' extra "
            "(pip install 'omega-guardian-x[auth]')."
        ) from exc
    return {
        "InvalidSignature": InvalidSignature,
        "serialization": serialization,
        "ed25519": ed25519,
    }


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64url_bytes(value: Any, *, field: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise AttestationValidationError(f"{field} must be a non-empty base64url string.")
    if len(value) > 16_384:
        raise AttestationValidationError(f"{field} is too long.")
    padded = value + "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise AttestationValidationError(f"{field} is not valid base64url.") from exc


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_time(value: Any, *, field: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise AttestationValidationError(f"{field} must be an ISO-8601 timestamp.")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise AttestationValidationError(f"{field} is not a valid timestamp.") from exc
    if moment.tzinfo is None:
        raise AttestationValidationError(f"{field} must include a timezone.")
    return moment.astimezone(timezone.utc)


def canonical_json(document: Mapping[str, Any]) -> bytes:
    """Canonical signing bytes: sorted keys, no whitespace, UTF-8."""

    return json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _signing_body(document: Mapping[str, Any]) -> bytes:
    body = {key: value for key, value in document.items() if key != "signature"}
    return canonical_json(body)


# ------------------------------------------------------------------- keyring
@dataclass(frozen=True, slots=True)
class KeyInfo:
    key_id: str
    status: str
    created_at: str
    revoked_at: str | None
    algorithm: str = "ed25519"

    def to_dict(self) -> dict[str, Any]:
        return {
            "key_id": self.key_id,
            "status": self.status,
            "created_at": self.created_at,
            "revoked_at": self.revoked_at,
            "algorithm": self.algorithm,
        }


class AttestationKeyring:
    """Ed25519 signing keys with rotation and revocation (0600 private files)."""

    def __init__(self, directory: Path | str | None = None) -> None:
        self.directory = Path(directory) if directory is not None else (
            state_dir() / "enterprise" / "attestation-keys"
        )

    # ------------------------------------------------------------ persistence
    def _index_path(self) -> Path:
        return self.directory / "index.json"

    def _load(self) -> dict[str, Any]:
        if self.directory.exists() and self.directory.is_symlink():
            raise KeyringError("Attestation key directory must not be a symlink.")
        if not self._index_path().exists():
            return {"schema": KEYRING_SCHEMA, "active_key_id": None, "keys": {}}
        if self._index_path().is_symlink():
            raise KeyringError("Attestation key index must not be a symlink.")
        try:
            data = json.loads(self._index_path().read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise KeyringError("Attestation key index is unreadable or corrupt.") from exc
        if not isinstance(data, dict) or data.get("schema") != KEYRING_SCHEMA:
            raise KeyringError("Unsupported attestation key-index schema.")
        if not isinstance(data.get("keys"), dict):
            raise KeyringError("Attestation key index is malformed.")
        return data

    def _save(self, data: dict[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        scratch = self.directory / f".{secrets.token_hex(8)}.index.tmp"
        payload = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
        descriptor = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(scratch, self._index_path())
        except BaseException:
            try:
                scratch.unlink()
            except OSError:  # pragma: no cover
                pass
            raise

    # -------------------------------------------------------------- lifecycle
    def create_key(self) -> str:
        crypto = _crypto()
        if self.directory.exists() and self.directory.is_symlink():
            raise KeyringError("Attestation key directory must not be a symlink.")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = self._load()
        if len(data["keys"]) >= 32:
            raise KeyringError("Too many attestation keys; revoke one before rotating.")
        private_key = crypto["ed25519"].Ed25519PrivateKey.generate()
        public_raw = private_key.public_key().public_bytes(
            encoding=crypto["serialization"].Encoding.Raw,
            format=crypto["serialization"].PublicFormat.Raw,
        )
        key_id = "ak_" + secrets.token_hex(8)
        key_path = self.directory / f"{key_id}.pem"
        pem = private_key.private_bytes(
            encoding=crypto["serialization"].Encoding.PEM,
            format=crypto["serialization"].PrivateFormat.PKCS8,
            encryption_algorithm=crypto["serialization"].NoEncryption(),
        )
        descriptor = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(pem)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(key_path, 0o600)
        except OSError:  # pragma: no cover - Windows ACLs
            pass
        previous = data.get("active_key_id")
        if isinstance(previous, str) and previous in data["keys"]:
            data["keys"][previous]["status"] = "retired"
        data["keys"][key_id] = {
            "status": "active",
            "created_at": _iso(_now()),
            "revoked_at": None,
            "public_key": _b64url(public_raw),
            "algorithm": "ed25519",
        }
        data["active_key_id"] = key_id
        self._save(data)
        return key_id

    def rotate(self) -> str:
        return self.create_key()

    def revoke(self, key_id: str) -> None:
        data = self._load()
        entry = data["keys"].get(str(key_id))
        if not isinstance(entry, dict):
            raise KeyringError("Unknown attestation key.")
        entry["status"] = "revoked"
        entry["revoked_at"] = _iso(_now())
        if data.get("active_key_id") == key_id:
            data["active_key_id"] = None
        self._save(data)

    def active_key_id(self) -> str:
        data = self._load()
        key_id = data.get("active_key_id")
        if not isinstance(key_id, str) or key_id not in data["keys"]:
            return self.create_key()
        return key_id

    def _private_key(self, key_id: str):
        crypto = _crypto()
        data = self._load()
        entry = data["keys"].get(key_id)
        if not isinstance(entry, dict):
            raise KeyringError("Unknown attestation key.")
        if entry.get("status") == "revoked":
            raise RevokedKey("Attestation key has been revoked.")
        path = self.directory / f"{key_id}.pem"
        if path.is_symlink() or not path.exists():
            raise KeyringError("Attestation private key file is missing or unsafe.")
        try:
            return crypto["serialization"].load_pem_private_key(
                path.read_bytes(), password=None
            )
        except (OSError, ValueError, TypeError) as exc:
            raise KeyringError("Attestation private key is unreadable.") from exc

    # ------------------------------------------------------------ sign/verify
    def sign(self, payload: bytes) -> dict[str, Any]:
        return self.sign_with(self.active_key_id(), payload)

    def sign_with(self, key_id: str, payload: bytes) -> dict[str, Any]:
        """Sign with one explicit key id (used to bind ``issuer`` before signing)."""

        if not isinstance(payload, (bytes, bytearray)):
            raise KeyringError("Attestation payload must be bytes.")
        private_key = self._private_key(str(key_id))
        signature = private_key.sign(bytes(payload))
        return {"algorithm": "ed25519", "key_id": str(key_id), "value": _b64url(signature)}

    def public_keys(self) -> dict[str, Any]:
        crypto = _crypto()
        data = self._load()
        keys: dict[str, Any] = {}
        for key_id, entry in data["keys"].items():
            if not isinstance(entry, dict) or entry.get("status") == "revoked":
                continue
            raw = _b64url_bytes(entry.get("public_key"), field="public_key")
            if len(raw) != 32:
                raise KeyringError("Stored attestation public key has the wrong length.")
            keys[key_id] = crypto["ed25519"].Ed25519PublicKey.from_public_bytes(raw)
        return keys

    def describe(self) -> dict[str, Any]:
        data = self._load()
        return {
            "directory": str(self.directory),
            "active_key_id": data.get("active_key_id"),
            "keys": [
                KeyInfo(
                    key_id=key_id,
                    status=str(entry.get("status", "unknown")),
                    created_at=str(entry.get("created_at", "")),
                    revoked_at=entry.get("revoked_at"),
                ).to_dict()
                for key_id, entry in sorted(data["keys"].items())
                if isinstance(entry, dict)
            ],
        }

    def export_trust(self) -> dict[str, Any]:
        """Export public keys in the format ``load_trust_store`` accepts."""

        data = self._load()
        keys = []
        for key_id, entry in sorted(data["keys"].items()):
            if not isinstance(entry, dict) or entry.get("status") == "revoked":
                continue
            keys.append({
                "key_id": key_id,
                "algorithm": "ed25519",
                "public_key": entry.get("public_key"),
                "status": entry.get("status"),
            })
        return {"schema": "ogx-attestation-trust/1", "keys": keys}


def load_trust_store(path: Path | str) -> dict[str, Any]:
    """Load public trust keys exported by a keyring (never private material)."""

    raw = Path(path).read_bytes()
    if len(raw) > 1024 * 1024:
        raise AttestationValidationError("Trust store file is too large.")
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AttestationValidationError("Trust store is not valid JSON.") from exc
    if isinstance(document, dict) and isinstance(document.get("keys"), list):
        entries = document["keys"]
    elif isinstance(document, list):
        entries = document
    else:
        raise AttestationValidationError("Trust store must contain a 'keys' array.")
    crypto = _crypto()
    result: dict[str, Any] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise AttestationValidationError("Trust-store keys must be objects.")
        if entry.get("d") is not None or entry.get("private_key") is not None:
            raise AttestationValidationError("Trust store must not contain private keys.")
        if entry.get("algorithm", "ed25519") != "ed25519":
            continue
        key_id = entry.get("key_id")
        if not isinstance(key_id, str) or not key_id:
            raise AttestationValidationError("Trust-store keys require a key_id.")
        raw_key = _b64url_bytes(entry.get("public_key"), field="public_key")
        if len(raw_key) != 32:
            raise AttestationValidationError("Ed25519 public keys are exactly 32 bytes.")
        result[key_id] = crypto["ed25519"].Ed25519PublicKey.from_public_bytes(raw_key)
    if not result:
        raise AttestationValidationError("Trust store contains no usable Ed25519 keys.")
    return result


# -------------------------------------------------------------------- replay
class ReplayCache:
    """Single-use nonce cache with optional JSON persistence.

    Without ``path`` the cache is process-local. That still prevents duplicate
    acceptance within a running service, but not across restarts; a durable
    shared nonce store is an external dependency for multi-instance deployments.
    """

    def __init__(self, path: Path | str | None = None, *,
                 max_entries: int = MAX_REPLAY_ENTRIES,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path) if path is not None else None
        self.max_entries = int(max_entries)
        self._clock = clock
        self._entries: dict[str, float] = {}
        self._loaded = False

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if self.path is None or not self.path.exists():
            return
        if self.path.is_symlink():
            raise ReplayDetected("Replay cache must not be a symlink.")
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ReplayDetected("Replay cache is unreadable or corrupt.") from exc
        entries = document.get("entries") if isinstance(document, dict) else None
        if not isinstance(entries, dict):
            raise ReplayDetected("Replay cache is malformed.")
        self._entries = {
            str(key): float(value) for key, value in entries.items()
            if isinstance(value, (int, float))
        }

    def _save(self) -> None:
        if self.path is None:
            return
        if self.path.parent.exists() and self.path.parent.is_symlink():
            raise ReplayDetected("Replay-cache directory must not be a symlink.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        document = {"schema": 1, "entries": self._entries}
        scratch = self.path.with_name(f".{secrets.token_hex(8)}.replay.tmp")
        descriptor = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(json.dumps(document, sort_keys=True).encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(scratch, self.path)
        except BaseException:
            try:
                scratch.unlink()
            except OSError:  # pragma: no cover
                pass
            raise

    def check_and_store(self, nonce: str, expires_at: float) -> None:
        value = str(nonce or "")
        if not MIN_NONCE_LENGTH <= len(value) <= MAX_NONCE_LENGTH:
            raise AttestationValidationError("Attestation nonce has an unacceptable length.")
        self._load()
        now = self._clock()
        if len(self._entries) >= self.max_entries:
            self._entries = {
                key: expiry for key, expiry in self._entries.items() if expiry > now
            }
            if len(self._entries) >= self.max_entries:
                raise ReplayDetected("Replay cache capacity is exhausted.")
        if value in self._entries and self._entries[value] > now:
            raise ReplayDetected("Attestation nonce has already been used.")
        self._entries[value] = float(expires_at)
        self._save()

    def purge(self) -> int:
        self._load()
        now = self._clock()
        before = len(self._entries)
        self._entries = {
            key: expiry for key, expiry in self._entries.items() if expiry > now
        }
        removed = before - len(self._entries)
        if removed:
            self._save()
        return removed


_DEFAULT_REPLAY_CACHE = ReplayCache()


# ------------------------------------------------------------- measurements
def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_FILE_BYTES:
                raise MeasurementError(f"File exceeds the measurement size limit: {path.name}")
            digest.update(chunk)
    return digest.hexdigest()


def measure_files(project_root: Path | str,
                  files: Iterable[str | Path]) -> tuple[list[dict[str, str]], str]:
    """Hash declared project files, refusing escapes, symlinks and surprises."""

    root = Path(project_root).resolve()
    if not root.is_dir():
        raise MeasurementError("Project root is not a directory.")
    measurements: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in files:
        if isinstance(item, Path):
            candidate = item
        else:
            text = str(item)
            if not text or len(text) > 1024:
                raise MeasurementError("A measurement path is empty or too long.")
            candidate = root / text
        if candidate.is_symlink():
            raise MeasurementError("Measurement paths must not be symlinks.")
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise MeasurementError(f"Measurement path is unreadable: {candidate.name}") from exc
        try:
            relative = resolved.relative_to(root)
        except ValueError as exc:
            raise MeasurementError("Measurement path escapes the project root.") from exc
        if not resolved.is_file():
            raise MeasurementError("Measurement paths must be regular files, not links.")
        if candidate.is_absolute() and not candidate.is_relative_to(root):
            raise MeasurementError("Absolute measurement paths must be inside the project.")
        key = relative.as_posix()
        if key in seen:
            continue
        if len(measurements) >= MAX_FILES:
            raise MeasurementError("Too many measured files.")
        seen.add(key)
        measurements.append({"path": key, "sha256": _sha256_file(resolved)})
    measurements.sort(key=lambda entry: entry["path"])
    aggregate = hashlib.sha256()
    for entry in measurements:
        aggregate.update(entry["path"].encode("utf-8"))
        aggregate.update(b"\x00")
        aggregate.update(entry["sha256"].encode("ascii"))
        aggregate.update(b"\n")
    if not measurements:
        raise MeasurementError("At least one measurement is required.")
    return measurements, "sha256:" + aggregate.hexdigest()


def _host_binding(host: Mapping[str, Any] | Any) -> dict[str, Any]:
    if hasattr(host, "to_dict"):
        host = host.to_dict()
    if not isinstance(host, Mapping):
        raise AttestationValidationError("Host identity must be a mapping.")
    host_id = host.get("host_id")
    binding_hash = host.get("binding_hash")
    if not isinstance(host_id, str) or not host_id:
        raise AttestationValidationError("Host identity is missing host_id.")
    if not isinstance(binding_hash, str) or not binding_hash.startswith("sha256:"):
        raise AttestationValidationError("Host identity is missing a binding hash.")
    return {
        "host_id": host_id,
        "binding_hash": binding_hash,
        "binding_kind": str(host.get("binding_kind") or "unknown"),
        "platform": {
            str(key)[:64]: str(value)[:128]
            for key, value in dict(host.get("platform") or {}).items()
        },
    }


def runtime_facts() -> dict[str, str]:
    return {
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "system": platform.system(),
        "machine": platform.machine(),
    }


# ------------------------------------------------------------------- create
def create_attestation(*, project_root: Path | str, project_id: str,
                       host: Mapping[str, Any] | Any, keyring: AttestationKeyring,
                       files: Iterable[str | Path], ttl_seconds: int = DEFAULT_TTL_SECONDS,
                       nonce: str | None = None, issued_at: datetime | None = None,
                       runtime: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Measure files and sign a versioned host attestation."""

    cleaned_project = str(project_id or "").strip()
    if not cleaned_project or len(cleaned_project) > 255:
        raise ValueError("A project id of 1..255 characters is required.")
    ttl = int(ttl_seconds)
    if not 30 <= ttl <= MAX_TTL_SECONDS:
        raise ValueError(f"Attestation TTL must be between 30 and {MAX_TTL_SECONDS} seconds.")
    issued = (issued_at or _now()).astimezone(timezone.utc).replace(microsecond=0)
    expires = issued + timedelta(seconds=ttl)
    value = nonce or _b64url(secrets.token_bytes(32))
    if not MIN_NONCE_LENGTH <= len(value) <= MAX_NONCE_LENGTH:
        raise ValueError("Attestation nonce has an unacceptable length.")
    measurements, aggregate = measure_files(project_root, files)
    key_id = keyring.active_key_id()
    body = {
        "schema": SCHEMA,
        "attestation_id": "att_" + secrets.token_hex(12),
        "nonce": value,
        "issued_at": _iso(issued),
        "expires_at": _iso(expires),
        "project": {"id": cleaned_project, "root_digest": aggregate},
        "host": _host_binding(host),
        "runtime": dict(runtime or runtime_facts()),
        "measurements": {
            "algorithm": "sha256",
            "files": measurements,
            "aggregate": aggregate,
            "count": len(measurements),
        },
        "issuer": {"key_id": key_id, "algorithm": "ed25519"},
    }
    body["signature"] = keyring.sign_with(key_id, canonical_json(body))
    return body


# ------------------------------------------------------------------- verify
def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AttestationValidationError(message)


def verify_attestation(document: Mapping[str, Any], *,
                       trust: Mapping[str, Any] | AttestationKeyring,
                       now: datetime | None = None,
                       max_age_seconds: int | None = None,
                       expected_project_id: str | None = None,
                       expected_project_digest: str | None = None,
                       expected_host_id: str | None = None,
                       project_root: Path | str | None = None,
                       verify_measurements: bool = True,
                       replay_cache: ReplayCache | None = None,
                       revoked_keys: Iterable[str] = ()) -> dict[str, Any]:
    """Verify a signed attestation and return a bounded verification report.

    ``trust`` is an explicit key set (``key_id -> Ed25519PublicKey``) or an
    ``AttestationKeyring`` whose public keys are trusted. Keys named by the
    document itself are never used.
    """

    if not isinstance(document, Mapping):
        raise AttestationValidationError("Attestation must be a JSON object.")
    encoded = canonical_json(document)
    if len(encoded) > MAX_DOCUMENT_BYTES:
        raise AttestationValidationError("Attestation exceeds the accepted size.")
    _require(document.get("schema") == SCHEMA, "Unsupported attestation schema.")
    _require(isinstance(document.get("attestation_id"), str)
             and document["attestation_id"].startswith("att_"),
             "Attestation id is missing or malformed.")
    issued = _parse_time(document.get("issued_at"), field="issued_at")
    expires = _parse_time(document.get("expires_at"), field="expires_at")
    _require(expires > issued, "Attestation expiry must be after its issue time.")
    _require((expires - issued).total_seconds() <= MAX_TTL_SECONDS,
             "Attestation lifetime exceeds the accepted maximum.")
    current = (now or _now()).astimezone(timezone.utc)
    _require(current < expires, "Attestation has expired.")
    _require(issued <= current + timedelta(seconds=60),
             "Attestation was issued in the future.")
    if max_age_seconds is not None:
        _require((current - issued).total_seconds() <= int(max_age_seconds),
                 "Attestation is older than the accepted maximum age.")

    project = document.get("project")
    _require(isinstance(project, Mapping) and isinstance(project.get("id"), str)
             and bool(project["id"]), "Attestation project identity is missing.")
    if expected_project_id is not None:
        _require(project["id"] == expected_project_id,
                 "Attestation is bound to a different project.")
    if expected_project_digest is not None:
        _require(project.get("root_digest") == expected_project_digest,
                 "Attestation project digest does not match.")

    host = document.get("host")
    _require(isinstance(host, Mapping) and isinstance(host.get("host_id"), str)
             and bool(host["host_id"]), "Attestation host identity is missing.")
    _require(isinstance(host.get("binding_hash"), str)
             and str(host["binding_hash"]).startswith("sha256:"),
             "Attestation host binding hash is missing.")
    if expected_host_id is not None:
        _require(host["host_id"] == expected_host_id,
                 "Attestation was issued by a different host.")

    signature = document.get("signature")
    _require(isinstance(signature, Mapping), "Attestation signature is missing.")
    _require(signature.get("algorithm") == "ed25519",
             "Only Ed25519 attestation signatures are accepted.")
    key_id = signature.get("key_id")
    _require(isinstance(key_id, str) and bool(key_id), "Signature key id is missing.")
    issuer = document.get("issuer")
    _require(isinstance(issuer, Mapping) and issuer.get("key_id") == key_id,
             "Signature key id does not match the issuer.")
    if key_id in set(revoked_keys):
        raise RevokedKey("Attestation key is revoked by the verification policy.")

    if isinstance(trust, AttestationKeyring):
        keys = trust.public_keys()
    elif isinstance(trust, Mapping):
        keys = dict(trust)
    else:  # pragma: no cover - type guard
        raise AttestationValidationError("Trust must be a key mapping or keyring.")
    public_key = keys.get(key_id)
    if public_key is None:
        raise UntrustedKey("Attestation key is not in the trust store.")

    crypto = _crypto()
    raw_signature = _b64url_bytes(signature.get("value"), field="signature")
    if len(raw_signature) != 64:
        raise SignatureError("Ed25519 signatures are exactly 64 bytes.")
    try:
        public_key.verify(raw_signature, _signing_body(document))
    except crypto["InvalidSignature"] as exc:
        raise SignatureError("Attestation signature verification failed.") from exc
    except (ValueError, TypeError) as exc:
        raise SignatureError("Attestation signature could not be verified.") from exc

    measurements = document.get("measurements")
    _require(isinstance(measurements, Mapping), "Attestation measurements are missing.")
    _require(measurements.get("algorithm") == "sha256",
             "Only sha256 measurements are accepted.")
    entries = measurements.get("files")
    _require(isinstance(entries, list) and entries, "Measurements must be a non-empty list.")
    _require(len(entries) <= MAX_FILES, "Too many measurements.")
    normalized: dict[str, str] = {}
    for entry in entries:
        _require(isinstance(entry, Mapping), "Measurement entries must be objects.")
        path = entry.get("path")
        digest = entry.get("sha256")
        _require(isinstance(path, str) and path and len(path) <= 1024,
                 "Measurement path is malformed.")
        _require(not Path(path).is_absolute() and ".." not in Path(path).parts,
                 "Measurement path must be project-relative and traversal-free.")
        _require(isinstance(digest, str) and len(digest) == 64
                 and all(character in "0123456789abcdef" for character in digest),
                 "Measurement digest is malformed.")
        _require(path not in normalized, "Duplicate measurement path.")
        normalized[path] = digest
    aggregate = hashlib.sha256()
    for path in sorted(normalized):
        aggregate.update(path.encode("utf-8"))
        aggregate.update(b"\x00")
        aggregate.update(normalized[path].encode("ascii"))
        aggregate.update(b"\n")
    expected_aggregate = "sha256:" + aggregate.hexdigest()
    _require(measurements.get("aggregate") == expected_aggregate,
             "Measurement aggregate does not match the listed files.")
    _require(project.get("root_digest") == expected_aggregate,
             "Project root digest does not match the measurements.")

    verified_files: list[str] = []
    if verify_measurements:
        if project_root is None:
            raise MeasurementError("project_root is required to verify measurements.")
        root = Path(project_root).resolve()
        for path, digest in sorted(normalized.items()):
            candidate = (root / path).resolve()
            try:
                candidate.relative_to(root)
            except ValueError as exc:
                raise MeasurementError("Measurement path escapes the project root.") from exc
            if candidate.is_symlink() or not candidate.is_file():
                raise MeasurementError(f"Measured file is missing or unsafe: {path}")
            actual = _sha256_file(candidate)
            if not hmac.compare_digest(actual, digest):
                raise MeasurementError(f"Measured file has changed: {path}")
            verified_files.append(path)

    cache = replay_cache if replay_cache is not None else _DEFAULT_REPLAY_CACHE
    nonce = document.get("nonce")
    _require(isinstance(nonce, str), "Attestation nonce is missing.")
    cache.check_and_store(nonce, expires.timestamp())

    return {
        "valid": True,
        "schema": SCHEMA,
        "attestation_id": document["attestation_id"],
        "project_id": project["id"],
        "project_digest": expected_aggregate,
        "host_id": host["host_id"],
        "key_id": key_id,
        "issued_at": _iso(issued),
        "expires_at": _iso(expires),
        "files_verified": len(verified_files),
        "measurements_verified": bool(verify_measurements),
        "nonce_consumed": True,
    }


def load_attestation(path: Path | str) -> dict[str, Any]:
    raw = Path(path).read_bytes()
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise AttestationValidationError("Attestation file exceeds the accepted size.")
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AttestationValidationError("Attestation file is not valid JSON.") from exc
    if not isinstance(document, dict):
        raise AttestationValidationError("Attestation file must contain a JSON object.")
    return document


__all__ = [
    "AttestationDependencyError",
    "AttestationError",
    "AttestationKeyring",
    "AttestationValidationError",
    "KeyInfo",
    "KeyringError",
    "MeasurementError",
    "ReplayCache",
    "ReplayDetected",
    "RevokedKey",
    "SCHEMA",
    "SignatureError",
    "UntrustedKey",
    "canonical_json",
    "create_attestation",
    "load_attestation",
    "load_trust_store",
    "measure_files",
    "runtime_facts",
    "verify_attestation",
]
