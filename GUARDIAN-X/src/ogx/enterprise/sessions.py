"""Interactive login sessions for authenticated humans (ENT-03).

Service tokens (``service_identity.py``) authenticate machines. This module
authenticates *people* after an OIDC/SAML login or a password+TOTP login, and
is the only thing the REST API should trust for a human bearer credential.

Design rules:

* a session token is returned exactly once; only ``sha256(secret)`` is stored;
* sessions carry the authenticated subject, tenant, roles, the authentication
  method and whether MFA was completed at login;
* a session expires both on **idle timeout** and on an **absolute cap**, so a
  stolen token cannot be kept alive forever by activity;
* revocation is immediate (single session or every session of a subject), which
  is what logout and "sign out everywhere" use;
* the store is a 0600 JSON file under ``OGX_HOME`` with atomic replacement and
  symlink refusal, and it is bounded so a local attacker cannot grow it without
  limit;
* no method logs, returns or persists the raw secret.

The store is intentionally local: multi-instance deployments need a shared
session store (PostgreSQL/Redis) and that is listed as an external dependency in
``docs/OWNER_DECISIONS_AND_EXTERNAL_PREREQUISITES.md``.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ..config import state_dir

SESSION_PREFIX = "ogxss"
SESSION_SCHEMA_VERSION = 1
SESSION_SECRET_BYTES = 32
DEFAULT_IDLE_SECONDS = 8 * 3600
DEFAULT_ABSOLUTE_SECONDS = 12 * 3600
MIN_SESSION_SECONDS = 60
MAX_SESSION_SECONDS = 7 * 24 * 3600
MAX_SESSIONS = 5000
MAX_TOKEN_LENGTH = 256

#: Roles accepted on a session. Mirrors ``authz.ROLES``; importing it keeps the
#: two lists from drifting.
from .authz import ROLES  # noqa: E402  (kept next to the constants above)

AUTH_METHODS = ("oidc", "saml", "password", "service")


class SessionError(RuntimeError):
    """A session token is malformed, unknown, expired, idle or revoked."""

    code = "invalid_session"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Session:
    """The credential handed to a caller, including the one-time raw token."""

    token: str
    session_id: str
    subject: str
    tenant_id: str | None
    roles: tuple[str, ...]
    auth_method: str
    mfa_verified: bool
    display_name: str
    email: str | None
    created_at: str
    expires_at: str
    absolute_expires_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "session_id": self.session_id,
            "subject": self.subject,
            "tenant_id": self.tenant_id,
            "roles": list(self.roles),
            "auth_method": self.auth_method,
            "mfa_verified": self.mfa_verified,
            "display_name": self.display_name,
            "email": self.email,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "absolute_expires_at": self.absolute_expires_at,
            "warning": "This session token is shown once and is not recoverable.",
        }


@dataclass(frozen=True, slots=True)
class SessionRecord:
    """A stored session as seen by the server (never contains the secret)."""

    session_id: str
    subject: str
    tenant_id: str | None
    roles: tuple[str, ...]
    auth_method: str
    mfa_verified: bool
    display_name: str
    email: str | None
    created_at: str
    last_seen_at: str
    expires_at: str
    absolute_expires_at: str
    revoked_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "subject": self.subject,
            "tenant_id": self.tenant_id,
            "roles": list(self.roles),
            "auth_method": self.auth_method,
            "mfa_verified": self.mfa_verified,
            "display_name": self.display_name,
            "email": self.email,
            "created_at": self.created_at,
            "last_seen_at": self.last_seen_at,
            "expires_at": self.expires_at,
            "absolute_expires_at": self.absolute_expires_at,
            "revoked_at": self.revoked_at,
        }


def _validate_ttl(name: str, value: int | float) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer number of seconds.") from exc
    if not MIN_SESSION_SECONDS <= seconds <= MAX_SESSION_SECONDS:
        raise ValueError(
            f"{name} must be between {MIN_SESSION_SECONDS} and {MAX_SESSION_SECONDS} seconds."
        )
    return seconds


class SessionStore:
    """File-backed session store with idle and absolute expiry."""

    def __init__(self, path: Path | str | None = None, *,
                 idle_seconds: int = DEFAULT_IDLE_SECONDS,
                 absolute_seconds: int = DEFAULT_ABSOLUTE_SECONDS,
                 max_sessions: int = MAX_SESSIONS,
                 clock: Callable[[], datetime] = _now) -> None:
        self.path = Path(path) if path is not None else (
            state_dir() / "enterprise" / "sessions.json"
        )
        self.idle_seconds = _validate_ttl("Idle timeout", idle_seconds)
        self.absolute_seconds = _validate_ttl("Absolute lifetime", absolute_seconds)
        if self.idle_seconds > self.absolute_seconds:
            raise ValueError("Idle timeout cannot exceed the absolute session lifetime.")
        if not 1 <= int(max_sessions) <= 1_000_000:
            raise ValueError("max_sessions is outside the accepted range.")
        self.max_sessions = int(max_sessions)
        self._clock = clock

    # ------------------------------------------------------------ persistence
    def _empty(self) -> dict[str, Any]:
        return {"schema": SESSION_SCHEMA_VERSION, "sessions": {}}

    def _read(self) -> dict[str, Any]:
        if self.path.is_symlink():
            raise SessionError("Session store must not be a symlink.")
        if not self.path.exists():
            return self._empty()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SessionError("Session store is unreadable or corrupt.") from exc
        if not isinstance(data, dict) or data.get("schema") != SESSION_SCHEMA_VERSION:
            raise SessionError("Unsupported session-store schema.")
        if not isinstance(data.get("sessions"), dict):
            raise SessionError("Session store is malformed.")
        return data

    def _write(self, data: dict[str, Any]) -> None:
        if self.path.parent.exists() and self.path.parent.is_symlink():
            raise SessionError("Session-store directory must not be a symlink.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        scratch = self.path.with_name(f".{secrets.token_hex(8)}.sessions.tmp")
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
            except OSError:  # pragma: no cover - already replaced/removed
                pass
            raise
        try:
            os.chmod(self.path, 0o600)
        except OSError:  # pragma: no cover - Windows ACLs do not map to POSIX modes
            pass

    # -------------------------------------------------------------- lifecycle
    @staticmethod
    def _new_token() -> tuple[str, str, str]:
        session_id = secrets.token_hex(16)
        secret = secrets.token_urlsafe(SESSION_SECRET_BYTES)
        return f"{SESSION_PREFIX}.{session_id}.{secret}", session_id, secret

    @staticmethod
    def parse_token(token: str) -> tuple[str, str]:
        value = str(token or "").strip()
        if len(value) > MAX_TOKEN_LENGTH:
            raise SessionError("Session token is malformed.")
        parts = value.split(".")
        if len(parts) != 3 or parts[0] != SESSION_PREFIX:
            raise SessionError("Session token is malformed.")
        session_id, secret = parts[1], parts[2]
        if len(session_id) != 32 or any(c not in "0123456789abcdef" for c in session_id):
            raise SessionError("Session token is malformed.")
        if len(secret) < 32:
            raise SessionError("Session token is malformed.")
        return session_id, secret

    def create(self, subject: str, *, tenant_id: str | None = None,
               roles: tuple[str, ...] | list[str] = ("viewer",),
               auth_method: str = "oidc", mfa_verified: bool = False,
               display_name: str = "", email: str | None = None,
               idle_seconds: int | None = None,
               absolute_seconds: int | None = None) -> Session:
        cleaned_subject = str(subject or "").strip()
        if not cleaned_subject or len(cleaned_subject) > 255:
            raise ValueError("A session requires a subject of 1..255 characters.")
        cleaned_roles = tuple(str(role) for role in roles)
        if not cleaned_roles:
            raise ValueError("A session requires at least one role.")
        unknown = sorted(set(cleaned_roles) - set(ROLES))
        if unknown:
            raise ValueError(f"Unsupported session role(s): {', '.join(unknown)}")
        if auth_method not in AUTH_METHODS:
            raise ValueError(f"Unsupported authentication method: {auth_method}")
        cleaned_email = str(email).strip()[:320] if email else None
        idle = _validate_ttl("Idle timeout", idle_seconds or self.idle_seconds)
        absolute = _validate_ttl("Absolute lifetime", absolute_seconds or self.absolute_seconds)
        if idle > absolute:
            raise ValueError("Idle timeout cannot exceed the absolute session lifetime.")

        now = self._clock()
        data = self._read()
        self._prune(data, now)
        if len(data["sessions"]) >= self.max_sessions:
            raise SessionError("Session-store capacity is exhausted; revoke sessions first.")

        token, session_id, secret = self._new_token()
        session = Session(
            token=token,
            session_id=session_id,
            subject=cleaned_subject,
            tenant_id=tenant_id,
            roles=cleaned_roles,
            auth_method=auth_method,
            mfa_verified=bool(mfa_verified),
            display_name=str(display_name or "")[:255],
            email=cleaned_email,
            created_at=_iso(now),
            expires_at=_iso(now.replace(microsecond=0) + _delta(idle)),
            absolute_expires_at=_iso(now.replace(microsecond=0) + _delta(absolute)),
        )
        data["sessions"][session_id] = {
            "token_hash": hash_secret(secret),
            "subject": session.subject,
            "tenant_id": session.tenant_id,
            "roles": list(session.roles),
            "auth_method": session.auth_method,
            "mfa_verified": session.mfa_verified,
            "display_name": session.display_name,
            "email": session.email,
            "created_at": session.created_at,
            "last_seen_at": session.created_at,
            "expires_at": session.expires_at,
            "absolute_expires_at": session.absolute_expires_at,
            "revoked_at": None,
        }
        self._write(data)
        return session

    def resolve(self, token: str) -> SessionRecord:
        """Validate a session token and refresh its idle window."""

        session_id, secret = self.parse_token(token)
        data = self._read()
        entry = data["sessions"].get(session_id)
        if not isinstance(entry, dict):
            raise SessionError("Session is not recognised.")
        if not secrets.compare_digest(str(entry.get("token_hash")), hash_secret(secret)):
            raise SessionError("Session is not recognised.")
        if entry.get("revoked_at"):
            raise SessionError("Session has been revoked.")
        now = self._clock()
        absolute = _parse(entry.get("absolute_expires_at"))
        idle_expiry = _parse(entry.get("expires_at"))
        last_seen = _parse(entry.get("last_seen_at")) or _parse(entry.get("created_at"))
        if absolute is None or idle_expiry is None or last_seen is None:
            raise SessionError("Session record is malformed.")
        if now >= absolute:
            self._remove(data, session_id)
            self._write(data)
            raise SessionError("Session has reached its absolute lifetime.")
        if now >= idle_expiry or (now - last_seen).total_seconds() > self.idle_seconds:
            self._remove(data, session_id)
            self._write(data)
            raise SessionError("Session expired after inactivity.")
        entry["last_seen_at"] = _iso(now)
        entry["expires_at"] = _iso(now + _delta(self.idle_seconds))
        self._write(data)
        return SessionRecord(
            session_id=session_id,
            subject=str(entry.get("subject", "")),
            tenant_id=entry.get("tenant_id"),
            roles=tuple(entry.get("roles") or ()),
            auth_method=str(entry.get("auth_method", "")),
            mfa_verified=bool(entry.get("mfa_verified")),
            display_name=str(entry.get("display_name", "")),
            email=entry.get("email"),
            created_at=str(entry.get("created_at", "")),
            last_seen_at=str(entry.get("last_seen_at", "")),
            expires_at=str(entry.get("expires_at", "")),
            absolute_expires_at=str(entry.get("absolute_expires_at", "")),
            revoked_at=entry.get("revoked_at"),
        )

    def revoke(self, token: str) -> dict[str, Any]:
        session_id, _ = self.parse_token(token)
        data = self._read()
        entry = data["sessions"].get(session_id)
        if not isinstance(entry, dict):
            return {"revoked": False, "session_id": session_id}
        if not entry.get("revoked_at"):
            entry["revoked_at"] = _iso(self._clock())
            self._write(data)
        return {"revoked": True, "session_id": session_id,
                "subject": entry.get("subject"), "revoked_at": entry["revoked_at"]}

    def revoke_all(self, subject: str) -> int:
        cleaned = str(subject or "").strip()
        if not cleaned:
            raise ValueError("A subject is required.")
        data = self._read()
        now = _iso(self._clock())
        revoked = 0
        for entry in data["sessions"].values():
            if entry.get("subject") == cleaned and not entry.get("revoked_at"):
                entry["revoked_at"] = now
                revoked += 1
        if revoked:
            self._write(data)
        return revoked

    def list_sessions(self, subject: str | None = None) -> list[dict[str, Any]]:
        data = self._read()
        if self._prune(data, self._clock()):
            self._write(data)
        records = []
        for session_id, entry in sorted(data["sessions"].items()):
            if subject is not None and entry.get("subject") != str(subject).strip():
                continue
            record = SessionRecord(
                session_id=session_id,
                subject=str(entry.get("subject", "")),
                tenant_id=entry.get("tenant_id"),
                roles=tuple(entry.get("roles") or ()),
                auth_method=str(entry.get("auth_method", "")),
                mfa_verified=bool(entry.get("mfa_verified")),
                display_name=str(entry.get("display_name", "")),
                email=entry.get("email"),
                created_at=str(entry.get("created_at", "")),
                last_seen_at=str(entry.get("last_seen_at", "")),
                expires_at=str(entry.get("expires_at", "")),
                absolute_expires_at=str(entry.get("absolute_expires_at", "")),
                revoked_at=entry.get("revoked_at"),
            )
            records.append(record.to_dict())
        return records

    # ---------------------------------------------------------------- helpers
    def _prune(self, data: dict[str, Any], now: datetime) -> int:
        expired = []
        for session_id, entry in data["sessions"].items():
            absolute = _parse(entry.get("absolute_expires_at"))
            idle = _parse(entry.get("expires_at"))
            if entry.get("revoked_at") or absolute is None or idle is None:
                expired.append(session_id)
            elif now >= absolute or now >= idle:
                expired.append(session_id)
        for session_id in expired:
            data["sessions"].pop(session_id, None)
        return len(expired)

    @staticmethod
    def _remove(data: dict[str, Any], session_id: str) -> None:
        data["sessions"].pop(session_id, None)


def _delta(seconds: int) -> timedelta:
    return timedelta(seconds=int(seconds))


__all__ = [
    "AUTH_METHODS",
    "DEFAULT_ABSOLUTE_SECONDS",
    "DEFAULT_IDLE_SECONDS",
    "MAX_SESSIONS",
    "SESSION_PREFIX",
    "Session",
    "SessionError",
    "SessionRecord",
    "SessionStore",
    "hash_secret",
]
