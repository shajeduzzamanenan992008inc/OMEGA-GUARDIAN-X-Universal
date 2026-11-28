"""OIDC relying-party tests against a real local test IdP (ENT-03).

The fixture is an actual HTTP server on loopback implementing discovery, JWKS,
authorization and token endpoints. It verifies PKCE and client authentication,
so the test exercises the network path and not a mocked function call. No
external identity provider is contacted and none is claimed.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

# `cryptography` ships only with the optional [auth]/[saml] extras, and the
# base install is stdlib-only, so skip instead of failing collection.
pytest.importorskip("cryptography", reason="OIDC tests need the omega-guardian-x[auth] extra")

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from ogx.enterprise.oidc import (
    AuthError,
    InvalidJwt,
    JwksCache,
    JwtPolicy,
    LoginFailed,
    LoginThrottle,
    OidcClient,
    OidcConfig,
    PkcePair,
    ProviderConfigError,
    SignatureVerificationError,
    StateMismatch,
    ThrottledError,
    UnknownSigningKey,
    audit,
    b64url_encode,
    generate_pkce_pair,
    parse_jwt,
    sanitize_audit_fields,
    verify_jwt,
)

REDIRECT_URI = "http://127.0.0.1:9/callback"
CLIENT_ID = "ogx-test-client"
CLIENT_SECRET = "s3cr3t-value"


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _jwt(header: dict[str, Any], claims: dict[str, Any], sign) -> str:
    head = _b64(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    body = _b64(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{head}.{body}".encode("ascii")
    return f"{head}.{body}.{_b64(sign(signing_input))}"


def _at_hash(access_token: str) -> str:
    return _b64(hashlib.sha256(access_token.encode("ascii")).digest()[:16])


class LocalIdp:
    """Minimal standards-shaped OIDC provider for loopback tests."""

    def __init__(self) -> None:
        self.key = ed25519.Ed25519PrivateKey.generate()
        self.kid = "test-key-1"
        self.jwks_kid = "test-key-1"
        self.issuer = ""
        self.codes: dict[str, dict[str, Any]] = {}
        self.jwks_fetches = 0
        self.redirect_token = False
        self.force_nonce: str | None = None
        self.force_claims: dict[str, Any] = {}
        self.exp_delta = 300
        self.require_secret = False
        self.received_authorization: dict[str, str] | None = None
        self.received_basic: str | None = None
        self.received_code_verifier: str | None = None

    # ------------------------------------------------------------- documents
    def jwks(self) -> dict[str, Any]:
        raw = self.key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return {"keys": [{
            "kty": "OKP", "crv": "Ed25519", "kid": self.jwks_kid,
            "x": _b64(raw), "use": "sig", "alg": "EdDSA",
        }]}

    def discovery(self) -> dict[str, Any]:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": self.issuer + "/authorize",
            "token_endpoint": self.issuer + "/token",
            "jwks_uri": self.issuer + "/jwks",
            "end_session_endpoint": self.issuer + "/logout",
            "id_token_signing_alg_values_supported": ["EdDSA"],
            "response_types_supported": ["code"],
            "subject_types_supported": ["public"],
        }

    # ---------------------------------------------------------- authorization
    def authorize(self, params: dict[str, str]) -> str:
        if params.get("response_type") != "code":
            raise ValueError("unsupported response_type")
        if params.get("client_id") != CLIENT_ID:
            raise ValueError("unknown client")
        if params.get("redirect_uri") != REDIRECT_URI:
            raise ValueError("redirect_uri mismatch")
        if params.get("code_challenge_method") != "S256":
            raise ValueError("PKCE S256 is required")
        if not params.get("state") or not params.get("nonce"):
            raise ValueError("state and nonce are required")
        self.received_authorization = dict(params)
        code = secrets.token_urlsafe(24)
        self.codes[code] = {
            "nonce": params["nonce"],
            "challenge": params["code_challenge"],
            "redirect_uri": params["redirect_uri"],
            "client_id": params["client_id"],
        }
        return code

    # ----------------------------------------------------------------- tokens
    def id_token(self, nonce: str, access_token: str) -> str:
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "aud": CLIENT_ID,
            "sub": "user-1",
            "iat": now,
            "exp": now + self.exp_delta,
            "nonce": self.force_nonce if self.force_nonce is not None else nonce,
            "email": "alice@example.com",
            "email_verified": True,
            "name": "Alice Example",
            "preferred_username": "alice",
            "amr": ["pwd", "mfa"],
            "auth_time": now,
            "at_hash": _at_hash(access_token),
        }
        claims.update(self.force_claims)
        return _jwt({"alg": "EdDSA", "typ": "JWT", "kid": self.kid}, claims, self.key.sign)


class _Handler(BaseHTTPRequestHandler):
    server_version = "OGXTestIdP/1"

    def __init__(self, *args, idp: LocalIdp, **kwargs) -> None:
        self.idp = idp
        super().__init__(*args, **kwargs)

    def log_message(self, *args) -> None:  # silence the test output
        return

    def _json(self, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/.well-known/openid-configuration":
            self._json(200, self.idp.discovery())
        elif parsed.path == "/jwks":
            self.idp.jwks_fetches += 1
            self._json(200, self.idp.jwks())
        elif parsed.path == "/authorize":
            params = {key: values[0] for key, values in urllib.parse.parse_qs(parsed.query).items()}
            try:
                code = self.idp.authorize(params)
            except ValueError as exc:
                self._json(400, {"error": "invalid_request", "detail": str(exc)})
                return
            location = (
                params["redirect_uri"] + "?" + urllib.parse.urlencode(
                    {"code": code, "state": params["state"]})
            )
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        form = {key: values[0] for key, values in urllib.parse.parse_qs(raw.decode()).items()}
        if parsed.path == "/logout":
            self._json(200, {"ok": True})
            return
        if parsed.path != "/token":
            self._json(404, {"error": "not_found"})
            return
        if self.idp.redirect_token:
            self.send_response(302)
            self.send_header("Location", self.idp.issuer + "/token")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if form.get("grant_type") != "authorization_code":
            self._json(400, {"error": "unsupported_grant_type"})
            return
        record = self.idp.codes.pop(form.get("code", ""), None)
        if record is None:
            self._json(400, {"error": "invalid_grant"})
            return
        if form.get("client_id") != record["client_id"]:
            self._json(400, {"error": "invalid_client"})
            return
        if form.get("redirect_uri") != record["redirect_uri"]:
            self._json(400, {"error": "invalid_grant"})
            return
        verifier = form.get("code_verifier", "")
        self.idp.received_code_verifier = verifier
        challenge = _b64(hashlib.sha256(verifier.encode("ascii")).digest())
        if not secrets.compare_digest(challenge, record["challenge"]):
            self._json(400, {"error": "invalid_grant"})
            return
        if self.idp.require_secret:
            self.idp.received_basic = self.headers.get("Authorization")
            expected = "Basic " + base64.b64encode(
                f"{CLIENT_ID}:{CLIENT_SECRET}".encode("ascii")).decode("ascii")
            if not self.idp.received_basic or not secrets.compare_digest(
                self.idp.received_basic, expected
            ):
                self._json(401, {"error": "invalid_client"})
                return
        access_token = "at_" + secrets.token_urlsafe(24)
        self._json(200, {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": 300,
            "id_token": self.idp.id_token(record["nonce"], access_token),
        })


@pytest.fixture()
def idp():
    provider = LocalIdp()
    server = ThreadingHTTPServer(("127.0.0.1", 0), lambda *a, **k: _Handler(*a, idp=provider, **k))
    provider.issuer = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield provider
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _config(idp: LocalIdp, *, secret: str | None = None) -> OidcConfig:
    return OidcConfig.from_discovery(
        idp.issuer, CLIENT_ID, REDIRECT_URI, client_secret=secret)


def _complete(client: OidcClient, idp: LocalIdp):
    start = client.begin_login()
    params = {
        key: values[0]
        for key, values in urllib.parse.parse_qs(
            urllib.parse.urlsplit(start.authorization_url).query).items()
    }
    code = idp.authorize(params)
    return client.complete_login({"code": code, "state": start.state}), params, start


# ------------------------------------------------------------------ discovery
def test_discovery_matches_the_issuer_and_reports_secure_endpoints(idp):
    config = _config(idp)
    assert config.issuer == idp.issuer
    assert config.jwks_uri == idp.issuer + "/jwks"
    assert config.end_session_endpoint == idp.issuer + "/logout"
    assert config.algorithms == ("EdDSA",)


def test_discovery_refuses_an_issuer_mismatch():
    def fetcher(url, **kwargs):
        return json.dumps({
            "issuer": "https://evil.example",
            "authorization_endpoint": "https://evil.example/authorize",
            "token_endpoint": "https://evil.example/token",
            "jwks_uri": "https://evil.example/jwks",
        }).encode("utf-8")

    with pytest.raises(ProviderConfigError):
        OidcConfig.from_discovery(
            "https://issuer.example", CLIENT_ID, "https://app.example/cb", fetcher=fetcher)


def test_configuration_refuses_plain_http_outside_loopback():
    with pytest.raises(ProviderConfigError):
        OidcConfig.from_discovery(
            "http://idp.example", CLIENT_ID, "https://app.example/cb",
            fetcher=lambda *a, **k: b"{}")
    with pytest.raises(ValueError):
        OidcConfig(
            issuer="https://issuer.example", client_id=CLIENT_ID,
            redirect_uri="https://app.example/cb",
            authorization_endpoint="https://issuer.example/authorize",
            token_endpoint="https://issuer.example/token",
            jwks_uri="https://issuer.example/jwks",
            scopes=("profile",),
        )



# --------------------------------------------------------------- happy path
def test_authorization_code_flow_with_pkce_and_nonce(idp):
    client = OidcClient(_config(idp))
    identity, params, _start = _complete(client, idp)

    assert identity.subject == "user-1"
    assert identity.email == "alice@example.com"
    assert identity.email_verified is True
    assert "mfa" in identity.amr
    assert params["code_challenge_method"] == "S256"
    assert params["response_type"] == "code"
    assert params["scope"] == "openid profile email"
    # PKCE: the verifier sent to the token endpoint hashes to the challenge.
    assert idp.received_code_verifier
    assert _b64(hashlib.sha256(
        idp.received_code_verifier.encode("ascii")).digest()) == params["code_challenge"]


def test_confidential_client_uses_basic_authentication(idp):
    idp.require_secret = True
    client = OidcClient(_config(idp, secret=CLIENT_SECRET))
    identity, _params, _start = _complete(client, idp)
    assert identity.subject == "user-1"
    assert idp.received_basic
    decoded = base64.b64decode(idp.received_basic.split(" ", 1)[1]).decode("ascii")
    assert decoded == f"{CLIENT_ID}:{CLIENT_SECRET}"


def test_public_client_does_not_send_a_secret(idp):
    client = OidcClient(_config(idp))
    _complete(client, idp)
    assert idp.received_basic is None


# --------------------------------------------------------------- attack paths
def test_state_is_single_use(idp):
    client = OidcClient(_config(idp))
    start = client.begin_login()
    params = {
        key: values[0] for key, values in urllib.parse.parse_qs(
            urllib.parse.urlsplit(start.authorization_url).query).items()
    }
    code = idp.authorize(params)
    client.complete_login({"code": code, "state": start.state})
    with pytest.raises(StateMismatch, match="unknown or already used"):
        client.complete_login({"code": code, "state": start.state})


def test_unknown_and_expired_state_are_refused(idp):
    client = OidcClient(_config(idp))
    with pytest.raises(StateMismatch):
        client.complete_login({"code": "x", "state": "a" * 64})

    clock = {"now": 1000.0}
    expiring = OidcClient(_config(idp), clock=lambda: clock["now"])
    start = expiring.begin_login()
    clock["now"] += expiring.config.login_ttl_seconds + 1
    with pytest.raises(StateMismatch, match="expired"):
        expiring.complete_login({"code": "x", "state": start.state})


def test_provider_error_is_reported_without_details(idp):
    client = OidcClient(_config(idp))
    with pytest.raises(LoginFailed):
        client.complete_login({"error": "access_denied", "state": "whatever"})


def test_wrong_nonce_is_refused(idp):
    idp.force_nonce = "not-the-nonce"
    client = OidcClient(_config(idp))
    with pytest.raises(InvalidJwt, match="nonce"):
        _complete(client, idp)


def test_expired_id_token_is_refused(idp):
    idp.exp_delta = -3600
    client = OidcClient(_config(idp))
    with pytest.raises(InvalidJwt, match="expired"):
        _complete(client, idp)


def test_unknown_signing_key_is_refused(idp):
    idp.kid = "unknown-key"
    client = OidcClient(_config(idp))
    with pytest.raises(UnknownSigningKey):
        _complete(client, idp)


def test_jwks_rotation_is_picked_up_after_the_refresh_interval(idp):
    clock = {"now": 1000.0}
    config = _config(idp)
    cache = JwksCache(config.jwks_uri, clock=lambda: clock["now"])
    client = OidcClient(config, jwks=cache)
    _complete(client, idp)
    assert idp.jwks_fetches == 1

    idp.key = ed25519.Ed25519PrivateKey.generate()
    idp.kid = "test-key-2"
    idp.jwks_kid = "test-key-2"
    clock["now"] += 60
    _complete(client, idp)
    assert idp.jwks_fetches == 2


def test_token_endpoint_redirect_is_not_followed(idp):
    idp.redirect_token = True
    client = OidcClient(_config(idp))
    with pytest.raises(LoginFailed):
        _complete(client, idp)


def test_forced_refresh_is_rate_limited_against_kid_storms(idp):
    config = _config(idp)
    cache = JwksCache(config.jwks_uri, clock=lambda: 1000.0)
    client = OidcClient(config, jwks=cache)
    _complete(client, idp)
    fetches = idp.jwks_fetches
    with pytest.raises(UnknownSigningKey):
        cache.get("does-not-exist", "EdDSA")
    assert idp.jwks_fetches == fetches  # no refresh storm inside the interval


# -------------------------------------------------------- JWT unit coverage
def _claims(**overrides):
    now = int(time.time())
    claims = {"iss": "https://issuer.example", "aud": "client-1", "sub": "user-1",
              "iat": now, "exp": now + 300}
    claims.update(overrides)
    return claims


def test_rs256_and_es256_signatures_verify():
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_token = _jwt(
        {"alg": "RS256", "typ": "JWT", "kid": "rsa-1"}, _claims(),
        lambda data: rsa_key.sign(data, padding.PKCS1v15(), hashes.SHA256()))
    policy = JwtPolicy(issuer="https://issuer.example", audience="client-1",
                       max_age_seconds=None)
    claims = verify_jwt(rsa_token, policy, lambda kid, alg: rsa_key.public_key())
    assert claims["sub"] == "user-1"

    ec_key = ec.generate_private_key(ec.SECP256R1())
    header = _b64(json.dumps({"alg": "ES256", "typ": "JWT", "kid": "ec-1"}).encode())
    body = _b64(json.dumps(_claims()).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    r, s = decode_dss_signature(ec_key.sign(signing_input, ec.ECDSA(hashes.SHA256())))
    raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    es_token = f"{header}.{body}.{_b64(raw)}"
    assert verify_jwt(es_token, policy, lambda kid, alg: ec_key.public_key())["sub"] == "user-1"


def test_algorithm_confusion_and_weak_headers_are_refused():
    key = ed25519.Ed25519PrivateKey.generate()
    policy = JwtPolicy(issuer="https://issuer.example", audience="client-1",
                       max_age_seconds=None)
    token = _jwt({"alg": "RS256", "kid": "k"}, _claims(), key.sign)
    with pytest.raises(AuthError):
        verify_jwt(token, policy, lambda kid, alg: key.public_key())

    none_token = _jwt({"alg": "none"}, _claims(), lambda data: b"")
    with pytest.raises(InvalidJwt):
        parse_jwt(none_token)

    hs_token = _jwt({"alg": "HS256"}, _claims(), lambda data: b"\x01" * 32)
    with pytest.raises(InvalidJwt):
        parse_jwt(hs_token)

    for forbidden in ("jku", "x5u", "jwk", "x5c"):
        token = _jwt({"alg": "EdDSA", "kid": "k", forbidden: "https://evil.example/keys"},
                     _claims(), key.sign)
        with pytest.raises(InvalidJwt):
            parse_jwt(token)

    crit = _jwt({"alg": "EdDSA", "kid": "k", "crit": ["exp"]}, _claims(), key.sign)
    with pytest.raises(InvalidJwt, match="crit"):
        parse_jwt(crit)


def test_claim_rules_audience_azp_and_max_age():
    key = ed25519.Ed25519PrivateKey.generate()
    now = int(time.time())
    policy = JwtPolicy(issuer="https://issuer.example", audience="client-1",
                       max_age_seconds=60)
    base = {"iss": "https://issuer.example", "aud": ["client-1", "other"],
            "sub": "user-1", "iat": now, "exp": now + 300}
    token = _jwt({"alg": "EdDSA", "kid": "k"}, base, key.sign)
    with pytest.raises(InvalidJwt, match="azp"):
        verify_jwt(token, policy, lambda kid, alg: key.public_key())

    with_azp = dict(base, azp="client-1")
    token = _jwt({"alg": "EdDSA", "kid": "k"}, with_azp, key.sign)
    assert verify_jwt(token, policy, lambda kid, alg: key.public_key())["sub"] == "user-1"

    stale = dict(_claims(iat=now - 3600), azp="client-1")
    token = _jwt({"alg": "EdDSA", "kid": "k"}, stale, key.sign)
    with pytest.raises(InvalidJwt, match="maximum age"):
        verify_jwt(token, policy, lambda kid, alg: key.public_key())

    missing_subject = dict(_claims(), sub="")
    token = _jwt({"alg": "EdDSA", "kid": "k"}, missing_subject, key.sign)
    with pytest.raises(InvalidJwt, match="subject"):
        verify_jwt(token, policy, lambda kid, alg: key.public_key())


def test_tampered_signature_is_refused():
    key = ed25519.Ed25519PrivateKey.generate()
    token = _jwt({"alg": "EdDSA", "kid": "k"}, _claims(), key.sign)
    head, body, signature = token.split(".")
    tampered = f"{head}.{body}.{signature[:-2]}{'AA' if signature[-2:] != 'AA' else 'BB'}"
    policy = JwtPolicy(issuer="https://issuer.example", audience="client-1",
                       max_age_seconds=None)
    with pytest.raises(SignatureVerificationError):
        verify_jwt(tampered, policy, lambda kid, alg: key.public_key())


def test_duplicate_json_keys_are_refused():
    header = _b64(json.dumps({"alg": "EdDSA", "kid": "k"}).encode())
    payload = _b64(b'{"iss":"https://issuer.example","sub":"a","sub":"b"}')
    from ogx.enterprise.oidc import b64url_decode

    assert b64url_decode(payload)
    with pytest.raises(AuthError):
        parse_jwt(f"{header}.{payload}.c2ln")


# ------------------------------------------------------------------ helpers
def test_pkce_pair_shape():
    pair = generate_pkce_pair()
    assert isinstance(pair, PkcePair)
    assert 43 <= len(pair.verifier) <= 128
    assert all(character.isalnum() or character in "-._~" for character in pair.verifier)
    assert pair.challenge == b64url_encode(
        hashlib.sha256(pair.verifier.encode("ascii")).digest())
    assert pair.method == "S256"


def test_login_throttle_locks_and_resets():
    clock = {"now": 100.0}
    throttle = LoginThrottle(max_failures=3, window_seconds=60, lockout_seconds=120,
                             clock=lambda: clock["now"])
    for _ in range(3):
        throttle.record_failure("ip:203.0.113.7")
    with pytest.raises(ThrottledError) as excinfo:
        throttle.check("ip:203.0.113.7")
    assert excinfo.value.retry_after >= 1
    clock["now"] += 121
    throttle.check("ip:203.0.113.7")
    throttle.record_success("ip:203.0.113.7")
    throttle.check("ip:203.0.113.7")
    with pytest.raises(ValueError):
        throttle.check("")


def test_audit_events_never_carry_secrets():
    captured: list[dict[str, Any]] = []
    record = audit(
        captured.append, "auth.login.failed", outcome="failure",
        subject="alice@example.com", method="oidc", reason="invalid_token",
        token="SECRET-TOKEN", code="SECRET-CODE", assertion="SECRET-ASSERTION",
        remote_addr="203.0.113.7",
    )
    serialized = json.dumps(record)
    assert "SECRET" not in serialized
    assert captured == [record]
    assert record["outcome"] == "failure"
    assert record["subject"] == "alice@example.com"

    cleaned = sanitize_audit_fields({
        "token": "x", "client_secret": "y", "nested": {"password": "z"},
        "safe": "value", "long": "a" * 1000,
    })
    assert "token" not in cleaned and "client_secret" not in cleaned
    assert len(cleaned["safe"]) == 5
    assert len(cleaned["long"]) == 512
