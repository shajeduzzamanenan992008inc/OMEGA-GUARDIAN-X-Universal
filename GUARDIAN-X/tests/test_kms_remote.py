"""Offline contract tests for the remote envelope-KMS adapter.

The transport is injectable, so protocol, envelope and safety behaviour are
verified without network access.  One loopback HTTP server additionally
exercises the real urllib transport path.
"""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from ogx.enterprise.crypto import AuthenticationFailed, InvalidEnvelope, LocalKeyring
from ogx.enterprise.kms_remote import (
    MAX_RESPONSE_BYTES,
    RemoteKMSError,
    RemoteKMSProvider,
    _validate_endpoint,
)


class FakeKMS:
    def __init__(self, ring: LocalKeyring) -> None:
        self.ring = ring
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self.force_status: int | None = None
        self.force_body: bytes | None = None
        self.describe_extra: dict = {}

    def transport(self, method, url, headers, body, timeout):  # noqa: ANN001
        parsed = urlsplit(url)
        self.calls.append((method, parsed.path, dict(headers)))
        if self.force_status is not None:
            return self.force_status, {}, self.force_body or b""
        payload = json.loads(body.decode("utf-8")) if body else {}
        if parsed.path == "/v1/encrypt":
            envelope = self.ring.encrypt(
                base64.b64decode(payload["plaintext_b64"]),
                purpose=payload["purpose"],
                aad=base64.b64decode(payload["aad_b64"]),
            )
            return 200, {}, json.dumps(envelope).encode("utf-8")
        if parsed.path == "/v1/decrypt":
            plaintext = self.ring.decrypt(
                payload["envelope"],
                purpose=payload["purpose"],
                aad=base64.b64decode(payload["aad_b64"]),
            )
            return 200, {}, json.dumps(
                {"plaintext_b64": base64.b64encode(plaintext).decode("ascii")}
            ).encode("utf-8")
        if parsed.path == "/v1/rotate":
            return 200, {}, json.dumps({"key_id": self.ring.rotate(payload["purpose"])}).encode()
        if parsed.path == "/v1/revoke":
            self.ring.revoke(payload["key_id"])
            return 200, {}, json.dumps({"revoked": True}).encode()
        if parsed.path == "/v1/describe":
            return 200, {}, json.dumps({**self.ring.describe(), **self.describe_extra}).encode()
        return 404, {}, b"{}"


@pytest.fixture()
def fake(tmp_path: Path):
    ring = LocalKeyring(tmp_path / "keys.json")
    server = FakeKMS(ring)
    provider = RemoteKMSProvider("https://kms.example.invalid", token="secret-token",
                                 transport=server.transport)
    return provider, server


def test_encrypt_decrypt_roundtrip(fake):
    provider, server = fake
    envelope = provider.encrypt(b"top secret", purpose="tenant-secrets", aad=b"org-1")
    assert envelope["purpose"] == "tenant-secrets"
    assert envelope["v"] == 1
    assert provider.decrypt(envelope, purpose="tenant-secrets", aad=b"org-1") == b"top secret"
    assert server.calls[0][0] == "POST"
    assert server.calls[0][1] == "/v1/encrypt"


def test_token_is_sent_as_bearer_and_not_in_description(fake):
    provider, server = fake
    provider.encrypt(b"x", purpose="p")
    assert server.calls[0][2]["Authorization"] == "Bearer secret-token"
    description = provider.describe()
    serialized = json.dumps(description)
    assert "secret-token" not in serialized
    assert description["provider"] == "remote_http_kms"
    assert description["production_ready"] is False


def test_purpose_and_aad_mismatch_are_rejected_before_the_request(fake):
    provider, server = fake
    envelope = provider.encrypt(b"x", purpose="p", aad=b"a")
    calls = len(server.calls)
    with pytest.raises(InvalidEnvelope):
        provider.decrypt(envelope, purpose="other", aad=b"a")
    with pytest.raises(AuthenticationFailed):
        provider.decrypt(envelope, purpose="p", aad=b"b")
    assert len(server.calls) == calls


def test_tampered_envelope_is_rejected(fake):
    provider, _ = fake
    envelope = provider.encrypt(b"x", purpose="p")
    envelope["alg"] = "plaintext"
    with pytest.raises(InvalidEnvelope):
        provider.decrypt(envelope, purpose="p")
    envelope = provider.encrypt(b"x", purpose="p")
    envelope["ciphertext"] = "not-base64!"
    with pytest.raises(InvalidEnvelope):
        provider.decrypt(envelope, purpose="p")


def test_http_errors_do_not_echo_the_body(fake):
    provider, server = fake
    server.force_status = 500
    server.force_body = b'{"error": "key material: ABCDEF"}'
    with pytest.raises(RemoteKMSError) as excinfo:
        provider.encrypt(b"x", purpose="p")
    assert "ABCDEF" not in str(excinfo.value)
    assert "500" in str(excinfo.value)


def test_oversized_response_is_refused(fake):
    provider, server = fake
    server.force_status = 200
    server.force_body = b"{" + b"x" * (MAX_RESPONSE_BYTES + 10) + b"}"
    with pytest.raises(RemoteKMSError) as excinfo:
        provider.encrypt(b"x", purpose="p")
    assert "size limit" in str(excinfo.value)


def test_rotate_and_revoke(fake):
    provider, _ = fake
    envelope = provider.encrypt(b"x", purpose="p")
    rotated = provider.rotate("p")
    assert isinstance(rotated, str) and rotated
    provider.revoke(envelope["key_id"])
    with pytest.raises(RemoteKMSError):
        provider.decrypt(envelope, purpose="p")


def test_describe_refuses_key_material(fake):
    provider, server = fake
    server.describe_extra = {"key_material": "abc"}
    with pytest.raises(RemoteKMSError):
        provider.describe()


def test_endpoint_validation():
    assert _validate_endpoint("https://kms.example.invalid/") == "https://kms.example.invalid"
    assert _validate_endpoint("http://127.0.0.1:8080") == "http://127.0.0.1:8080"
    for bad in (
        "http://kms.example.invalid",
        "ftp://kms.example.invalid",
        "https://user:pass@kms.example.invalid",
        "https://kms.example.invalid/#fragment",
        "",
    ):
        with pytest.raises(ValueError):
            _validate_endpoint(bad)


def test_timeout_and_purpose_bounds(fake):
    provider, _ = fake
    with pytest.raises(ValueError):
        RemoteKMSProvider("https://kms.example.invalid", timeout=0)
    with pytest.raises(ValueError):
        RemoteKMSProvider("https://kms.example.invalid", timeout=61)
    with pytest.raises(ValueError):
        provider.encrypt(b"x", purpose="")
    with pytest.raises(ValueError):
        provider.encrypt(b"x", purpose="p" * 129)


def test_from_env(monkeypatch, fake):
    monkeypatch.setenv("OGX_KMS_URL", "https://kms.example.invalid")
    monkeypatch.setenv("OGX_KMS_TOKEN", "env-token")
    provider = RemoteKMSProvider.from_env()
    assert provider.endpoint == "https://kms.example.invalid"
    monkeypatch.delenv("OGX_KMS_URL")
    with pytest.raises(ValueError):
        RemoteKMSProvider.from_env()


class _Handler(BaseHTTPRequestHandler):
    ring: LocalKeyring

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        return

    def _reply(self, payload: dict, status: int = 200) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):  # noqa: N802 - stdlib naming
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if self.path == "/v1/encrypt":
            envelope = self.ring.encrypt(
                base64.b64decode(payload["plaintext_b64"]),
                purpose=payload["purpose"],
                aad=base64.b64decode(payload["aad_b64"]),
            )
            return self._reply(envelope)
        if self.path == "/v1/decrypt":
            plaintext = self.ring.decrypt(
                payload["envelope"],
                purpose=payload["purpose"],
                aad=base64.b64decode(payload["aad_b64"]),
            )
            return self._reply({"plaintext_b64": base64.b64encode(plaintext).decode("ascii")})
        if self.path == "/v1/rotate":
            return self._reply({"key_id": self.ring.rotate(payload["purpose"])})
        if self.path == "/v1/revoke":
            self.ring.revoke(payload["key_id"])
            return self._reply({"revoked": True})
        return self._reply({}, status=404)

    def do_GET(self):  # noqa: N802 - stdlib naming
        if self.path == "/v1/describe":
            return self._reply(self.ring.describe())
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/v1/describe")
            self.end_headers()
            return None
        return self._reply({}, status=404)


@pytest.fixture()
def loopback(tmp_path: Path):
    ring = LocalKeyring(tmp_path / "keys.json")
    handler = type("Handler", (_Handler,), {"ring": ring})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", ring
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_real_urllib_transport_roundtrip(loopback):
    endpoint, _ = loopback
    provider = RemoteKMSProvider(endpoint, timeout=5)
    envelope = provider.encrypt(b"loopback", purpose="p", aad=b"a")
    assert provider.decrypt(envelope, purpose="p", aad=b"a") == b"loopback"
    assert provider.rotate("p")
    description = provider.describe()
    assert description["endpoint"] == endpoint


def test_redirects_are_refused(loopback):
    endpoint, _ = loopback
    provider = RemoteKMSProvider(endpoint, timeout=5)
    with pytest.raises(RemoteKMSError) as excinfo:
        provider._request("GET", "/redirect", None)
    assert "HTTP 302" in str(excinfo.value)
