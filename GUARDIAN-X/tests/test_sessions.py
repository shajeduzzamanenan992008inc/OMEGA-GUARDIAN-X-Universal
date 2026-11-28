"""Interactive session lifecycle tests (ENT-03)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ogx.enterprise.sessions import SessionError, SessionStore

START = datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, moment: datetime = START) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, seconds: int) -> None:
        self.moment += timedelta(seconds=seconds)


def _store(tmp_path: Path, clock: Clock, **kwargs) -> SessionStore:
    return SessionStore(tmp_path / "sessions.json", clock=clock, **kwargs)


def test_session_round_trip_carries_authentication_context(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock, idle_seconds=600, absolute_seconds=3600)
    session = store.create(
        "alice@example.com", tenant_id="org-1", roles=("admin",),
        auth_method="oidc", mfa_verified=True, display_name="Alice",
        email="alice@example.com",
    )
    assert session.token.startswith("ogxss.")
    record = store.resolve(session.token)
    assert record.subject == "alice@example.com"
    assert record.tenant_id == "org-1"
    assert record.roles == ("admin",)
    assert record.auth_method == "oidc"
    assert record.mfa_verified is True
    assert record.email == "alice@example.com"


def test_session_store_never_persists_the_raw_token(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    session = store.create("bob@example.com", roles=("viewer",))
    raw = (tmp_path / "sessions.json").read_text(encoding="utf-8")
    assert session.token not in raw
    assert session.token.split(".")[2] not in raw
    data = json.loads(raw)
    entry = data["sessions"][session.session_id]
    assert entry["token_hash"] != session.token
    assert "token" not in entry


def test_tampered_or_malformed_tokens_are_refused(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    session = store.create("carol@example.com", roles=("viewer",))
    header, session_id, secret = session.token.split(".")
    with pytest.raises(SessionError):
        store.resolve(f"{header}.{session_id}.{'A' * len(secret)}")
    with pytest.raises(SessionError):
        store.resolve(f"{header}.{session_id}")
    with pytest.raises(SessionError):
        store.resolve("not-a-token")
    with pytest.raises(SessionError):
        store.resolve(session.token + "x" * 500)


def test_idle_expiry_and_activity_refresh(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock, idle_seconds=60, absolute_seconds=600)
    session = store.create("dave@example.com", roles=("viewer",))
    clock.advance(50)
    store.resolve(session.token)          # refreshes the idle window
    clock.advance(50)
    store.resolve(session.token)          # still inside the refreshed window
    clock.advance(61)
    with pytest.raises(SessionError, match="inactivity"):
        store.resolve(session.token)


def test_absolute_lifetime_caps_activity(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock, idle_seconds=100, absolute_seconds=300)
    session = store.create("erin@example.com", roles=("viewer",))
    for _ in range(4):
        clock.advance(50)
        store.resolve(session.token)
    clock.advance(101)
    with pytest.raises(SessionError, match="absolute"):
        store.resolve(session.token)


def test_revocation_is_immediate_and_revoke_all_is_scoped(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    first = store.create("frank@example.com", roles=("viewer",))
    second = store.create("frank@example.com", roles=("developer",))
    other = store.create("grace@example.com", roles=("viewer",))

    assert store.revoke(first.token)["revoked"] is True
    with pytest.raises(SessionError, match="revoked"):
        store.resolve(first.token)
    assert store.revoke(first.token)["revoked"] is True  # idempotent

    assert store.revoke_all("frank@example.com") == 1
    with pytest.raises(SessionError):
        store.resolve(second.token)
    assert store.resolve(other.token).subject == "grace@example.com"


def test_sessions_are_never_returned_with_tokens(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    session = store.create("henry@example.com", roles=("viewer",))
    listing = store.list_sessions("henry@example.com")
    assert len(listing) == 1
    assert listing[0]["session_id"] == session.session_id
    assert "token" not in listing[0]
    assert "token_hash" not in listing[0]


def test_session_input_validation(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    with pytest.raises(ValueError):
        store.create("", roles=("viewer",))
    with pytest.raises(ValueError):
        store.create("x@example.com", roles=())
    with pytest.raises(ValueError):
        store.create("x@example.com", roles=("superuser",))
    with pytest.raises(ValueError):
        store.create("x@example.com", auth_method="magic")
    with pytest.raises(ValueError):
        SessionStore(tmp_path / "x.json", idle_seconds=600, absolute_seconds=60)
    with pytest.raises(ValueError):
        SessionStore(tmp_path / "x.json", idle_seconds=1)


def test_corrupt_store_fails_closed(tmp_path):
    clock = Clock()
    path = tmp_path / "sessions.json"
    path.write_text("{not json", encoding="utf-8")
    store = SessionStore(path, clock=clock)
    with pytest.raises(SessionError, match="corrupt"):
        store.create("x@example.com", roles=("viewer",))


def test_capacity_is_bounded(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock, max_sessions=2)
    store.create("a@example.com", roles=("viewer",))
    store.create("b@example.com", roles=("viewer",))
    with pytest.raises(SessionError, match="capacity"):
        store.create("c@example.com", roles=("viewer",))


def test_session_store_symlink_is_refused(tmp_path):
    target = tmp_path / "real.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not available on this host")
    with pytest.raises(SessionError, match="symlink"):
        SessionStore(link, clock=Clock()).create("x@example.com", roles=("viewer",))


def test_expired_sessions_are_pruned_from_disk(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock, idle_seconds=60, absolute_seconds=120)
    session = store.create("ivy@example.com", roles=("viewer",))
    clock.advance(130)
    assert store.list_sessions() == []
    data = json.loads((tmp_path / "sessions.json").read_text(encoding="utf-8"))
    assert session.session_id not in data["sessions"]
