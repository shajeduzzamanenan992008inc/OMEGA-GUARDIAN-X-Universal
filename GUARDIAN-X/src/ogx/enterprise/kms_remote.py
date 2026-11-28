"""HTTPS envelope-KMS adapter and integration harness seam.

The local keyring is a development provider.  Production deployments that need
managed key custody can front an HSM or cloud KMS with a small envelope service
and point this adapter at it.  The wire contract is deliberately narrow and
mirrors :class:`ogx.enterprise.crypto.LocalKeyring`:

``POST /v1/encrypt``   ``{purpose, plaintext_b64, aad_b64}`` -> envelope
``POST /v1/decrypt``   ``{purpose, envelope, aad_b64}`` -> ``{plaintext_b64}``
``POST /v1/rotate``    ``{purpose}`` -> ``{key_id}``
``POST /v1/revoke``    ``{key_id}`` -> ``{revoked: true}``
``GET  /v1/describe``  -> provider description without key material

Security properties of this adapter:

* HTTPS only, except explicit loopback HTTP for local harnesses;
* redirects are refused rather than followed;
* URLs with userinfo are rejected and never logged;
* bounded request/response sizes and timeouts;
* bearer credentials come from configuration/environment and are never
  included in descriptions, errors or audits;
* every envelope is re-validated locally, so a compromised or buggy remote
  cannot silently change the algorithm, purpose or associated data.

This adapter does not claim that the remote service is an HSM, that its keys are
hardware-backed, or that a live integration was verified.  It is the code and
contract needed to exercise one.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import ssl
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import urlsplit

from .crypto import (
    ALGORITHM,
    ENVELOPE_VERSION,
    AuthenticationFailed,
    InvalidEnvelope,
    KMSError,
    KMSProvider,
)

MAX_REQUEST_BYTES = 2_097_152
MAX_RESPONSE_BYTES = 2_097_152
MAX_TIMEOUT_SECONDS = 60
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
Transport = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, dict[str, str], bytes]]


class RemoteKMSError(KMSError):
    """The remote KMS could not be reached or returned an unusable response."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def _b64encode(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _b64decode(value: Any, *, field: str) -> bytes:
    if not isinstance(value, str):
        raise InvalidEnvelope(f"Envelope {field} must be base64 text.")
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError) as exc:
        raise InvalidEnvelope(f"Envelope {field} is not valid base64.") from exc


def _validate_endpoint(endpoint: str) -> str:
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ValueError("Remote KMS endpoint is required.")
    parsed = urlsplit(endpoint.strip())
    if parsed.username or parsed.password:
        raise ValueError("Remote KMS endpoint must not embed credentials.")
    if parsed.fragment:
        raise ValueError("Remote KMS endpoint must not contain a fragment.")
    if parsed.scheme == "https":
        if not parsed.hostname:
            raise ValueError("Remote KMS endpoint must include a host.")
    elif parsed.scheme == "http":
        if parsed.hostname not in _LOOPBACK_HOSTS:
            raise ValueError("Plain HTTP is allowed only for loopback KMS harnesses.")
    else:
        raise ValueError("Remote KMS endpoint must use https:// (or loopback http://).")
    return endpoint.strip().rstrip("/")


def _default_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        _NoRedirect(),
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            payload = response.read(MAX_RESPONSE_BYTES + 1)
            return response.status, dict(response.headers.items()), payload
    except urllib.error.HTTPError as exc:
        payload = b""
        try:
            payload = exc.read(MAX_RESPONSE_BYTES + 1)
        except OSError:
            payload = b""
        return exc.code, dict(exc.headers.items()) if exc.headers else {}, payload
    except urllib.error.URLError as exc:
        raise RemoteKMSError(f"Remote KMS request failed: {type(exc.reason).__name__}") from exc
    except TimeoutError as exc:
        raise RemoteKMSError("Remote KMS request timed out.") from exc


class RemoteKMSProvider(KMSProvider):
    """Envelope KMS client for an HTTPS gateway in front of managed key custody."""

    def __init__(
        self,
        endpoint: str,
        *,
        token: str | None = None,
        timeout: float = 10.0,
        transport: Transport | None = None,
    ) -> None:
        self.endpoint = _validate_endpoint(endpoint)
        self._token = token or None
        if not isinstance(timeout, (int, float)) or not 0 < float(timeout) <= MAX_TIMEOUT_SECONDS:
            raise ValueError(f"timeout must be between 0 and {MAX_TIMEOUT_SECONDS} seconds.")
        self.timeout = float(timeout)
        self._transport = transport or _default_transport

    @classmethod
    def from_env(cls, prefix: str = "OGX_KMS") -> "RemoteKMSProvider":
        endpoint = os.environ.get(f"{prefix}_URL", "").strip()
        if not endpoint:
            raise ValueError(f"{prefix}_URL is not configured.")
        token = os.environ.get(f"{prefix}_TOKEN", "").strip() or None
        return cls(endpoint, token=token)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ogx-remote-kms/1",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = None
        if payload is not None:
            body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            if len(body) > MAX_REQUEST_BYTES:
                raise ValueError("Remote KMS request exceeds the size limit.")
        try:
            status, _headers, data = self._transport(
                method, f"{self.endpoint}{path}", self._headers(), body, self.timeout
            )
        except RemoteKMSError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport boundary
            raise RemoteKMSError(f"Remote KMS transport failed: {type(exc).__name__}") from exc
        if len(data) > MAX_RESPONSE_BYTES:
            raise RemoteKMSError("Remote KMS response exceeds the size limit.")
        if not 200 <= status < 300:
            # Never echo the body: it may contain provider diagnostics or keys.
            raise RemoteKMSError(f"Remote KMS returned HTTP {status}.")
        try:
            decoded = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RemoteKMSError("Remote KMS returned a non-JSON response.") from exc
        if not isinstance(decoded, dict):
            raise RemoteKMSError("Remote KMS returned a non-object response.")
        return decoded

    @staticmethod
    def _validate_envelope(envelope: dict[str, Any], *, purpose: str, aad: bytes) -> None:
        if not isinstance(envelope, dict):
            raise InvalidEnvelope("Envelope must be a JSON object.")
        if envelope.get("v") != ENVELOPE_VERSION:
            raise InvalidEnvelope("Unsupported envelope version.")
        if envelope.get("alg") != ALGORITHM:
            raise InvalidEnvelope("Unsupported envelope algorithm.")
        if envelope.get("purpose") != purpose:
            raise InvalidEnvelope("Envelope purpose does not match the requested purpose.")
        if envelope.get("aad_sha256") != hashlib.sha256(aad).hexdigest():
            raise AuthenticationFailed("Associated data does not match the envelope.")
        if not isinstance(envelope.get("key_id"), str) or not envelope["key_id"]:
            raise InvalidEnvelope("Envelope is missing a key id.")
        _b64decode(envelope.get("nonce"), field="nonce")
        _b64decode(envelope.get("ciphertext"), field="ciphertext")

    def encrypt(self, plaintext: bytes, *, purpose: str, aad: bytes = b"") -> dict[str, Any]:
        if isinstance(plaintext, str):
            plaintext = plaintext.encode("utf-8")
        if not isinstance(plaintext, (bytes, bytearray)):
            raise ValueError("plaintext must be bytes.")
        if not isinstance(purpose, str) or not purpose or len(purpose) > 128:
            raise ValueError("purpose must be a non-empty string of at most 128 characters.")
        if not isinstance(aad, (bytes, bytearray)):
            raise ValueError("aad must be bytes.")
        response = self._request(
            "POST",
            "/v1/encrypt",
            {"purpose": purpose, "plaintext_b64": _b64encode(bytes(plaintext)), "aad_b64": _b64encode(bytes(aad))},
        )
        self._validate_envelope(response, purpose=purpose, aad=bytes(aad))
        return response

    def decrypt(self, envelope: dict[str, Any], *, purpose: str, aad: bytes = b"") -> bytes:
        if not isinstance(purpose, str) or not purpose:
            raise ValueError("purpose must be a non-empty string.")
        if not isinstance(aad, (bytes, bytearray)):
            raise ValueError("aad must be bytes.")
        self._validate_envelope(envelope, purpose=purpose, aad=bytes(aad))
        response = self._request(
            "POST",
            "/v1/decrypt",
            {"purpose": purpose, "envelope": envelope, "aad_b64": _b64encode(bytes(aad))},
        )
        return _b64decode(response.get("plaintext_b64"), field="plaintext_b64")

    def rotate(self, purpose: str) -> str:
        if not isinstance(purpose, str) or not purpose or len(purpose) > 128:
            raise ValueError("purpose must be a non-empty string of at most 128 characters.")
        response = self._request("POST", "/v1/rotate", {"purpose": purpose})
        key_id = response.get("key_id")
        if not isinstance(key_id, str) or not key_id:
            raise RemoteKMSError("Remote KMS returned no key id for rotation.")
        return key_id

    def revoke(self, key_id: str) -> None:
        if not isinstance(key_id, str) or not key_id:
            raise ValueError("key_id must be a non-empty string.")
        response = self._request("POST", "/v1/revoke", {"key_id": key_id})
        if response.get("revoked") is not True:
            raise RemoteKMSError("Remote KMS did not confirm key revocation.")

    def describe(self) -> dict[str, Any]:
        response = self._request("GET", "/v1/describe", None)
        if "key_material" in response or "private_key" in response:
            raise RemoteKMSError("Remote KMS description exposed key material; refusing it.")
        return {
            **response,
            "provider": "remote_http_kms",
            "endpoint": self.endpoint,
            "production_ready": False,
            "note": (
                "Adapter only: key custody, HSM backing, availability and audit are "
                "properties of the remote service, not proven by this client."
            ),
        }


__all__ = [
    "MAX_RESPONSE_BYTES",
    "RemoteKMSError",
    "RemoteKMSProvider",
    "Transport",
]
