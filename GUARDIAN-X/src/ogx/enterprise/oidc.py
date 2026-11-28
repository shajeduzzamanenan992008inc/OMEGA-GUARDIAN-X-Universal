"""OpenID Connect relying party: authorization code + PKCE, ID-token validation

(ENT-03).

This module implements the *relying-party* half of OIDC without trusting any
token-supplied key material:

* authorization-code flow with **PKCE S256 only** (``plain`` is refused),
  single-use ``state`` and ``nonce``;
* discovery (``/.well-known/openid-configuration``) with an exact issuer match;
* ID-token validation: allow-listed asymmetric JWS algorithms only
  (RS256/384/512, ES256/384/512, EdDSA), ``kid``-selected JWKS keys fetched over
  TLS with a bounded cache and one forced refresh on rotation, and exact
  ``iss``/``aud``/``azp``/``exp``/``iat``/``nbf``/``nonce`` checks;
* strict JSON (duplicate keys are rejected), bounded token/response sizes and
  no redirect following on back-channel requests;
* login throttling with lockout, and audit events that never carry tokens,
  codes, assertions or secrets.

Signing primitives come from the maintained ``cryptography`` package, exposed as
the optional ``auth`` extra (``pip install 'omega-guardian-x[auth]'``). The base
install stays stdlib-only; importing this module without the extra is possible,
but creating or verifying a JWT raises :class:`AuthDependencyError` instead of
silently accepting an unsigned token.

Honest limits: this is a library, not a running identity service. No external
IdP has been contacted in this repository's evidence; the integration test runs
against a local test IdP over loopback HTTP. ``at_hash``/``c_hash`` are checked
when present. Token exchange uses ``client_secret_basic`` for confidential
clients and no secret for public clients; mTLS and private-key-JWT client
authentication are not implemented.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import string
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping

MAX_JWT_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_JWKS_BYTES = 512 * 1024
MAX_JWKS_KEYS = 100
DEFAULT_HTTP_TIMEOUT = 10.0
DEFAULT_JWKS_TTL = 300
MIN_JWKS_REFRESH_INTERVAL = 15
DEFAULT_LOGIN_TTL = 600
DEFAULT_ID_TOKEN_MAX_AGE = 600
MAX_PENDING_LOGINS = 2048
MAX_STATE_LENGTH = 512
MAX_CODE_LENGTH = 8192
MAX_SUBJECT_LENGTH = 255

SUPPORTED_ALGORITHMS = (
    "RS256", "RS384", "RS512",
    "ES256", "ES384", "ES512",
    "EdDSA",
)
_PUBLIC_KEY_ALGORITHMS = frozenset(SUPPORTED_ALGORITHMS)

BASE64URL_ALPHABET = frozenset(string.ascii_letters + string.digits + "-_")


# --------------------------------------------------------------------- errors
class AuthError(RuntimeError):
    """Base class for authentication failures (never echoes secret material)."""

    code = "authentication_failed"


class AuthDependencyError(AuthError):
    """The optional ``cryptography`` extra is required and is not installed."""

    code = "auth_dependency_missing"


class InvalidJwt(AuthError):
    """The token is malformed, uses a refused algorithm, or fails validation."""

    code = "invalid_token"


class SignatureVerificationError(InvalidJwt):
    code = "invalid_signature"


class UnknownSigningKey(InvalidJwt):
    code = "unknown_signing_key"


class JwksError(AuthError):
    code = "jwks_unavailable"


class StateMismatch(AuthError):
    """The OAuth state is missing, unknown, expired or already used."""

    code = "invalid_state"


class LoginFailed(AuthError):
    """The identity provider rejected the login or returned an error."""

    code = "login_failed"


class ThrottledError(AuthError):
    """Too many failed attempts; the caller is temporarily locked out."""

    code = "locked_out"

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"Too many failed authentication attempts; retry in {retry_after}s.")
        self.retry_after = int(retry_after)


class ProviderConfigError(AuthError):
    code = "invalid_provider_configuration"


# ------------------------------------------------------------------ utilities
def b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def b64url_decode(value: str, *, field: str = "value") -> bytes:
    if not isinstance(value, str) or not value:
        raise InvalidJwt(f"JWT {field} is empty or not a string.")
    if any(character not in BASE64URL_ALPHABET for character in value):
        raise InvalidJwt(f"JWT {field} is not valid base64url.")
    padded = value + "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise InvalidJwt(f"JWT {field} is not valid base64url.") from exc


def _strict_json(raw: bytes | str, *, what: str) -> Any:
    """Parse JSON while refusing duplicate object keys."""

    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        seen: set[str] = set()
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in seen:
                raise ValueError(f"duplicate key {key!r}")
            seen.add(key)
            result[key] = value
        return result

    try:
        return json.loads(raw, object_pairs_hook=reject_duplicates)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        raise AuthError(f"{what} is not valid JSON.") from exc


def _is_loopback(host: str) -> bool:
    return host in {"127.0.0.1", "::1", "localhost"} or host.startswith("127.")


def _require_secure_url(url: str, *, what: str, allow_loopback: bool = True) -> str:
    if not isinstance(url, str) or not url:
        raise ProviderConfigError(f"{what} must be an absolute URL.")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"https", "http"}:
        raise ProviderConfigError(f"{what} must use https.")
    if parsed.username or parsed.password:
        raise ProviderConfigError(f"{what} must not embed credentials.")
    if parsed.fragment:
        raise ProviderConfigError(f"{what} must not contain a fragment.")
    if parsed.scheme == "http" and not (allow_loopback and _is_loopback(parsed.hostname or "")):
        raise ProviderConfigError(
            f"{what} must use https (plain http is allowed only for loopback test IdPs)."
        )
    if not parsed.hostname:
        raise ProviderConfigError(f"{what} must include a host.")
    return url


def _utc(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


# ----------------------------------------------------------------------- HTTP
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        # Returning None makes urllib surface the redirect as HTTPError instead
        # of following it to a possibly attacker-controlled location.
        return None


def default_http_post(url: str, form: Mapping[str, str], headers: Mapping[str, str],
                      timeout: float = DEFAULT_HTTP_TIMEOUT) -> tuple[int, bytes, Mapping[str, str]]:
    """POST ``form`` as ``application/x-www-form-urlencoded`` without redirects."""

    _require_secure_url(url, what="token endpoint")
    body = urllib.parse.urlencode(dict(form)).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    request.add_header("Accept", "application/json")
    for key, value in headers.items():
        request.add_header(key, value)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            payload = response.read(MAX_RESPONSE_BYTES + 1)
            status = int(response.status)
            response_headers = dict(response.headers.items())
    except urllib.error.HTTPError as exc:
        payload = exc.read(MAX_RESPONSE_BYTES + 1)
        raise LoginFailed(f"Token endpoint returned HTTP {exc.code}.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LoginFailed("Token endpoint is unreachable.") from exc
    if len(payload) > MAX_RESPONSE_BYTES:
        raise LoginFailed("Token endpoint response exceeded the accepted size.")
    return status, payload, response_headers


def default_http_get(url: str, *, timeout: float = DEFAULT_HTTP_TIMEOUT,
                     max_bytes: int = MAX_JWKS_BYTES) -> bytes:
    _require_secure_url(url, what="identity-provider document")
    request = urllib.request.Request(url, method="GET")
    request.add_header("Accept", "application/json")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            payload = response.read(max_bytes + 1)
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AuthError("Identity-provider document is unreachable.") from exc
    if len(payload) > max_bytes:
        raise AuthError("Identity-provider document exceeded the accepted size.")
    return payload


# -------------------------------------------------------------------- JWKS
def _crypto():
    try:
        from cryptography.hazmat.primitives import hashes, serialization  # noqa: F401
        from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa  # noqa: F401
        from cryptography.exceptions import InvalidSignature  # noqa: F401
    except ImportError as exc:  # pragma: no cover - exercised by an explicit unit test
        raise AuthDependencyError(
            "OIDC JWT verification requires the optional 'auth' extra "
            "(pip install 'omega-guardian-x[auth]')."
        ) from exc
    return {
        "hashes": hashes,
        "ec": ec,
        "ed25519": ed25519,
        "padding": padding,
        "rsa": rsa,
    }


def _b64_int(value: Any, *, field_name: str) -> int:
    if not isinstance(value, str):
        raise JwksError(f"JWK {field_name} must be a base64url string.")
    raw = b64url_decode(value, field=field_name)
    if not raw or len(raw) > 1024:
        raise JwksError(f"JWK {field_name} has an unacceptable length.")
    return int.from_bytes(raw, "big")


def public_key_from_jwk(jwk: Mapping[str, Any]):
    """Build a ``cryptography`` public key from a JWK (no private material)."""

    if not isinstance(jwk, Mapping):
        raise JwksError("JWK must be an object.")
    kty = jwk.get("kty")
    if jwk.get("d") is not None:
        raise JwksError("JWKS must not contain private key material.")
    crypto = _crypto()
    if kty == "RSA":
        modulus = _b64_int(jwk.get("n"), field_name="n")
        exponent = _b64_int(jwk.get("e"), field_name="e")
        if modulus.bit_length() < 2048:
            raise JwksError("RSA signing keys must be at least 2048 bits.")
        return crypto["rsa"].RSAPublicNumbers(exponent, modulus).public_key()
    if kty == "EC":
        curve_name = jwk.get("crv")
        curves = {
            "P-256": crypto["ec"].SECP256R1(),
            "P-384": crypto["ec"].SECP384R1(),
            "P-521": crypto["ec"].SECP521R1(),
        }
        curve = curves.get(str(curve_name))
        if curve is None:
            raise JwksError("Unsupported EC curve in JWKS.")
        x = _b64_int(jwk.get("x"), field_name="x")
        y = _b64_int(jwk.get("y"), field_name="y")
        return crypto["ec"].EllipticCurvePublicNumbers(x, y, curve).public_key()
    if kty == "OKP":
        if jwk.get("crv") != "Ed25519":
            raise JwksError("Unsupported OKP curve in JWKS.")
        raw = b64url_decode(jwk.get("x"), field="x")
        if len(raw) != 32:
            raise JwksError("Ed25519 JWK must carry a 32-byte public key.")
        return crypto["ed25519"].Ed25519PublicKey.from_public_bytes(raw)
    raise JwksError("Unsupported JWK key type.")


@dataclass
class JwksCache:
    """Bounded, TTL-cached JWKS with a single forced refresh on unknown ``kid``."""

    uri: str
    fetcher: Callable[..., bytes] = default_http_get
    ttl_seconds: int = DEFAULT_JWKS_TTL
    max_keys: int = MAX_JWKS_KEYS
    clock: Callable[[], float] = time.monotonic
    _keys: dict[str, Mapping[str, Any]] = field(default_factory=dict, init=False, repr=False)
    _fetched_at: float = field(default=0.0, init=False, repr=False)
    _last_attempt: float = field(default=0.0, init=False, repr=False)

    def __post_init__(self) -> None:
        self.uri = _require_secure_url(self.uri, what="jwks_uri")
        if not 1 <= int(self.max_keys) <= 1000:
            raise ValueError("max_keys must be between 1 and 1000.")

    # ------------------------------------------------------------------ fetch
    def _load(self, *, force: bool) -> None:
        now = self.clock()
        if not force and self._keys and now - self._fetched_at < self.ttl_seconds:
            return
        if force and now - self._last_attempt < MIN_JWKS_REFRESH_INTERVAL and self._keys:
            # Refuse a refresh storm keyed by attacker-chosen ``kid`` values.
            return
        self._last_attempt = now
        raw = self.fetcher(self.uri, max_bytes=MAX_JWKS_BYTES)
        document = _strict_json(raw, what="JWKS response")
        if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
            raise JwksError("JWKS document must be an object with a 'keys' array.")
        keys = document["keys"]
        if len(keys) > self.max_keys or len(keys) == 0:
            raise JwksError("JWKS document has an unacceptable number of keys.")
        indexed: dict[str, Mapping[str, Any]] = {}
        ambiguous: set[str] = set()
        for entry in keys:
            if not isinstance(entry, Mapping):
                raise JwksError("JWKS entries must be objects.")
            if entry.get("use") not in (None, "sig"):
                continue
            operations = entry.get("key_ops")
            if operations is not None and (
                not isinstance(operations, list) or "verify" not in operations
            ):
                continue
            key_id = entry.get("kid")
            if not isinstance(key_id, str) or not key_id or len(key_id) > 256:
                continue
            if key_id in indexed:
                ambiguous.add(key_id)
                continue
            indexed[key_id] = entry
        for key_id in ambiguous:
            indexed.pop(key_id, None)
        self._keys = indexed
        self._fetched_at = self.clock()

    # ------------------------------------------------------------------ lookup
    def get(self, kid: str | None, algorithm: str) -> Any:
        if algorithm not in _PUBLIC_KEY_ALGORITHMS:
            raise InvalidJwt("JWT algorithm is not accepted.")
        self._load(force=False)
        candidates = [
            (key_id, jwk) for key_id, jwk in self._keys.items()
            if kid is None or key_id == kid
        ]
        if not candidates:
            self._load(force=True)
            candidates = [
                (key_id, jwk) for key_id, jwk in self._keys.items()
                if kid is None or key_id == kid
            ]
        if kid is not None:
            candidates = [(key_id, jwk) for key_id, jwk in candidates if key_id == kid]
        if len(candidates) > 1:
            candidates = [
                (key_id, jwk) for key_id, jwk in candidates
                if self._key_matches_algorithm(jwk, algorithm)
            ]
        if not candidates:
            raise UnknownSigningKey("No trusted JWKS key matches the token.")
        if len(candidates) > 1:
            raise UnknownSigningKey("JWKS key selection is ambiguous.")
        _, jwk = candidates[0]
        if not self._key_matches_algorithm(jwk, algorithm):
            raise InvalidJwt("JWKS key type does not match the JWT algorithm.")
        return public_key_from_jwk(jwk)

    @staticmethod
    def _key_matches_algorithm(jwk: Mapping[str, Any], algorithm: str) -> bool:
        declared = jwk.get("alg")
        if declared is not None and declared != algorithm:
            return False
        kty = jwk.get("kty")
        if algorithm.startswith("RS"):
            return kty == "RSA"
        if algorithm.startswith("ES"):
            expected = {"ES256": "P-256", "ES384": "P-384", "ES512": "P-521"}[algorithm]
            return kty == "EC" and jwk.get("crv") == expected
        if algorithm == "EdDSA":
            return kty == "OKP" and jwk.get("crv") == "Ed25519"
        return False


# ------------------------------------------------------------------ JWT verify
@dataclass(frozen=True, slots=True)
class JwtPolicy:
    issuer: str
    audience: str
    algorithms: tuple[str, ...] = SUPPORTED_ALGORITHMS
    leeway_seconds: int = 60
    max_age_seconds: int | None = DEFAULT_ID_TOKEN_MAX_AGE
    require_nonce: str | None = None

    def __post_init__(self) -> None:
        if not self.issuer or not self.audience:
            raise ValueError("JWT policy requires an issuer and an audience.")
        if not self.algorithms:
            raise ValueError("JWT policy requires at least one accepted algorithm.")
        unknown = sorted(set(self.algorithms) - set(SUPPORTED_ALGORITHMS))
        if unknown:
            raise ValueError(f"Unsupported JWT algorithm(s): {', '.join(unknown)}")
        if self.leeway_seconds < 0 or self.leeway_seconds > 600:
            raise ValueError("JWT leeway must be between 0 and 600 seconds.")
        if self.max_age_seconds is not None and self.max_age_seconds < 1:
            raise ValueError("max_age_seconds must be positive.")


@dataclass(frozen=True, slots=True)
class ParsedJwt:
    header: Mapping[str, Any]
    claims: Mapping[str, Any]
    signing_input: bytes
    signature: bytes
    algorithm: str
    key_id: str | None


def parse_jwt(token: str) -> ParsedJwt:
    if not isinstance(token, str) or not token:
        raise InvalidJwt("Token must be a non-empty string.")
    if len(token.encode("utf-8")) > MAX_JWT_BYTES:
        raise InvalidJwt("Token exceeds the accepted size.")
    parts = token.split(".")
    if len(parts) != 3:
        raise InvalidJwt("Token is not a compact JWS.")
    header_raw, payload_raw, signature_raw = parts
    header = _strict_json(b64url_decode(header_raw, field="header"), what="JWT header")
    claims = _strict_json(b64url_decode(payload_raw, field="payload"), what="JWT payload")
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise InvalidJwt("JWT header and payload must be JSON objects.")
    algorithm = header.get("alg")
    if not isinstance(algorithm, str) or algorithm not in _PUBLIC_KEY_ALGORITHMS:
        raise InvalidJwt("JWT algorithm is missing or not accepted.")
    if header.get("crit") is not None:
        raise InvalidJwt("JWT 'crit' headers are not supported.")
    for forbidden in ("jku", "x5u", "jwk", "x5c"):
        if header.get(forbidden) is not None:
            raise InvalidJwt(
                f"JWT header '{forbidden}' is refused; keys come only from the configured JWKS."
            )
    if "typ" in header and header.get("typ") not in {"JWT", "at+jwt"}:
        raise InvalidJwt("JWT 'typ' header is not accepted.")
    key_id = header.get("kid")
    if key_id is not None and (not isinstance(key_id, str) or not key_id or len(key_id) > 256):
        raise InvalidJwt("JWT 'kid' header is malformed.")
    signature = b64url_decode(signature_raw, field="signature")
    if not signature or len(signature) > 1024:
        raise InvalidJwt("JWT signature has an unacceptable length.")
    return ParsedJwt(
        header=header,
        claims=claims,
        signing_input=f"{header_raw}.{payload_raw}".encode("ascii"),
        signature=signature,
        algorithm=algorithm,
        key_id=key_id,
    )


def verify_signature(parsed: ParsedJwt, public_key: Any) -> None:
    """Verify a parsed JWS signature against a resolved public key."""

    crypto = _crypto()
    hashes = crypto["hashes"]
    digest = {
        "RS256": hashes.SHA256, "RS384": hashes.SHA384, "RS512": hashes.SHA512,
        "ES256": hashes.SHA256, "ES384": hashes.SHA384, "ES512": hashes.SHA512,
    }.get(parsed.algorithm)
    try:
        if parsed.algorithm.startswith("RS"):
            public_key.verify(
                parsed.signature, parsed.signing_input,
                crypto["padding"].PKCS1v15(), digest(),
            )
        elif parsed.algorithm.startswith("ES"):
            from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

            # JWS ECDSA signatures are raw fixed-width r||s, never DER.
            expected_length = {"ES256": 64, "ES384": 96, "ES512": 132}[parsed.algorithm]
            if len(parsed.signature) != expected_length:
                raise InvalidJwt("ECDSA signature has the wrong length.")
            half = expected_length // 2
            r = int.from_bytes(parsed.signature[:half], "big")
            s = int.from_bytes(parsed.signature[half:], "big")
            if r == 0 or s == 0:
                raise InvalidJwt("ECDSA signature is malformed.")
            der = encode_dss_signature(r, s)
            public_key.verify(der, parsed.signing_input, crypto["ec"].ECDSA(digest()))
        elif parsed.algorithm == "EdDSA":
            public_key.verify(parsed.signature, parsed.signing_input)
        else:  # pragma: no cover - parse_jwt already restricts the algorithm
            raise InvalidJwt("JWT algorithm is not accepted.")
    except InvalidJwt:
        raise
    except Exception as exc:
        from cryptography.exceptions import InvalidSignature

        if isinstance(exc, InvalidSignature):
            raise SignatureVerificationError("JWT signature verification failed.") from exc
        raise SignatureVerificationError("JWT signature could not be verified.") from exc


def _validate_claims(claims: Mapping[str, Any], policy: JwtPolicy, *,
                     now: float) -> None:
    issuer = claims.get("iss")
    if not isinstance(issuer, str) or issuer != policy.issuer:
        raise InvalidJwt("JWT issuer does not match the configured issuer.")

    audience = claims.get("aud")
    if isinstance(audience, str):
        audiences = [audience]
    elif isinstance(audience, list) and audience and all(isinstance(a, str) for a in audience):
        audiences = audience
    else:
        raise InvalidJwt("JWT audience claim is missing or malformed.")
    if policy.audience not in audiences:
        raise InvalidJwt("JWT audience does not include this client.")
    if len(audiences) > 1:
        authorized_party = claims.get("azp")
        if authorized_party != policy.audience:
            raise InvalidJwt("JWT has multiple audiences without a matching azp claim.")

    expiry = claims.get("exp")
    if isinstance(expiry, bool) or not isinstance(expiry, (int, float)):
        raise InvalidJwt("JWT expiry claim is missing or malformed.")
    if now >= float(expiry) + policy.leeway_seconds:
        raise InvalidJwt("JWT has expired.")
    issued_at = claims.get("iat")
    if isinstance(issued_at, bool) or not isinstance(issued_at, (int, float)):
        raise InvalidJwt("JWT issued-at claim is missing or malformed.")
    if float(issued_at) > now + policy.leeway_seconds:
        raise InvalidJwt("JWT was issued in the future.")
    if policy.max_age_seconds is not None and now - float(issued_at) > policy.max_age_seconds:
        raise InvalidJwt("JWT is older than the accepted maximum age.")
    not_before = claims.get("nbf")
    if not_before is not None:
        if isinstance(not_before, bool) or not isinstance(not_before, (int, float)):
            raise InvalidJwt("JWT not-before claim is malformed.")
        if now + policy.leeway_seconds < float(not_before):
            raise InvalidJwt("JWT is not valid yet.")

    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > MAX_SUBJECT_LENGTH:
        raise InvalidJwt("JWT subject claim is missing or malformed.")

    if policy.require_nonce is not None:
        presented = claims.get("nonce")
        if not isinstance(presented, str) or not secrets.compare_digest(
            presented, policy.require_nonce
        ):
            raise InvalidJwt("JWT nonce does not match the login attempt.")


def verify_jwt(token: str, policy: JwtPolicy,
               key_resolver: Callable[[str | None, str], Any], *,
               now: float | None = None) -> Mapping[str, Any]:
    """Verify a JWT end to end and return its claims."""

    parsed = parse_jwt(token)
    if parsed.algorithm not in policy.algorithms:
        raise InvalidJwt("JWT algorithm is not accepted by this client.")
    public_key = key_resolver(parsed.key_id, parsed.algorithm)
    verify_signature(parsed, public_key)
    current = time.time() if now is None else float(now)
    _validate_claims(parsed.claims, policy, now=current)
    return parsed.claims


def access_token_hash(access_token: str, algorithm: str) -> str:
    digest = {
        "RS256": hashlib.sha256, "ES256": hashlib.sha256, "EdDSA": hashlib.sha256,
        "RS384": hashlib.sha384, "ES384": hashlib.sha384,
        "RS512": hashlib.sha512, "ES512": hashlib.sha512,
    }[algorithm]
    value = digest(access_token.encode("ascii")).digest()
    return b64url_encode(value[: len(value) // 2])


# ---------------------------------------------------------------------- PKCE
@dataclass(frozen=True, slots=True)
class PkcePair:
    verifier: str
    challenge: str
    method: str = "S256"


def generate_pkce_pair() -> PkcePair:
    """Create an RFC 7636 S256 verifier/challenge pair (43..128 characters)."""

    verifier = secrets.token_urlsafe(48)  # 64 chars, unreserved alphabet
    challenge = b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return PkcePair(verifier=verifier, challenge=challenge)


# ------------------------------------------------------------------- provider
@dataclass(frozen=True, slots=True)
class OidcConfig:
    issuer: str
    client_id: str
    redirect_uri: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    end_session_endpoint: str | None = None
    client_secret: str | None = None
    scopes: tuple[str, ...] = ("openid", "profile", "email")
    algorithms: tuple[str, ...] = SUPPORTED_ALGORITHMS
    leeway_seconds: int = 60
    login_ttl_seconds: int = DEFAULT_LOGIN_TTL
    http_timeout_seconds: float = DEFAULT_HTTP_TIMEOUT

    def __post_init__(self) -> None:
        if not str(self.client_id or "").strip():
            raise ValueError("OIDC client_id is required.")
        _require_secure_url(self.issuer, what="issuer")
        _require_secure_url(self.authorization_endpoint, what="authorization_endpoint")
        _require_secure_url(self.token_endpoint, what="token_endpoint")
        _require_secure_url(self.jwks_uri, what="jwks_uri")
        _require_secure_url(self.redirect_uri, what="redirect_uri")
        if self.end_session_endpoint is not None:
            _require_secure_url(self.end_session_endpoint, what="end_session_endpoint")
        if "openid" not in self.scopes:
            raise ValueError("OIDC scopes must include 'openid'.")
        unknown = sorted(set(self.algorithms) - set(SUPPORTED_ALGORITHMS))
        if unknown:
            raise ValueError(f"Unsupported OIDC algorithm(s): {', '.join(unknown)}")
        if not 60 <= int(self.login_ttl_seconds) <= 3600:
            raise ValueError("login_ttl_seconds must be between 60 and 3600.")

    @classmethod
    def from_discovery(cls, issuer: str, client_id: str, redirect_uri: str, *,
                       client_secret: str | None = None,
                       scopes: Iterable[str] = ("openid", "profile", "email"),
                       fetcher: Callable[..., bytes] = default_http_get,
                       http_timeout_seconds: float = DEFAULT_HTTP_TIMEOUT) -> "OidcConfig":
        issuer = _require_secure_url(issuer.rstrip("/"), what="issuer")
        discovery_url = issuer + "/.well-known/openid-configuration"
        raw = fetcher(discovery_url, max_bytes=MAX_RESPONSE_BYTES,
                      timeout=http_timeout_seconds)
        document = _strict_json(raw, what="OIDC discovery document")
        if not isinstance(document, dict):
            raise ProviderConfigError("OIDC discovery document must be a JSON object.")
        if document.get("issuer") != issuer:
            raise ProviderConfigError("OIDC discovery issuer does not match the configured issuer.")

        def required(name: str) -> str:
            value = document.get(name)
            if not isinstance(value, str) or not value:
                raise ProviderConfigError(f"OIDC discovery document is missing {name}.")
            return value

        algorithms = document.get("id_token_signing_alg_values_supported")
        selected = SUPPORTED_ALGORITHMS
        if isinstance(algorithms, list):
            selected = tuple(
                algorithm for algorithm in SUPPORTED_ALGORITHMS if algorithm in algorithms
            ) or ("RS256",)
        return cls(
            issuer=issuer,
            client_id=client_id,
            redirect_uri=redirect_uri,
            authorization_endpoint=required("authorization_endpoint"),
            token_endpoint=required("token_endpoint"),
            jwks_uri=required("jwks_uri"),
            end_session_endpoint=document.get("end_session_endpoint")
            if isinstance(document.get("end_session_endpoint"), str) else None,
            client_secret=client_secret,
            scopes=tuple(scopes),
            algorithms=selected,
            http_timeout_seconds=http_timeout_seconds,
        )


@dataclass(frozen=True, slots=True)
class LoginStart:
    authorization_url: str
    state: str
    expires_at: str


@dataclass(frozen=True, slots=True)
class OidcIdentity:
    subject: str
    issuer: str
    audience: tuple[str, ...]
    email: str | None
    email_verified: bool
    name: str
    preferred_username: str | None
    auth_time: int | None
    amr: tuple[str, ...]
    acr: str | None
    idp_session_id: str | None
    claims: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject": self.subject,
            "issuer": self.issuer,
            "audience": list(self.audience),
            "email": self.email,
            "email_verified": self.email_verified,
            "name": self.name,
            "preferred_username": self.preferred_username,
            "auth_time": self.auth_time,
            "amr": list(self.amr),
            "acr": self.acr,
            "idp_session_id": self.idp_session_id,
        }


@dataclass(frozen=True, slots=True)
class _PendingLogin:
    nonce: str
    verifier: str
    redirect_uri: str
    created_at: float
    expires_at: float


class OidcClient:
    """Relying party for one OIDC client registration."""

    def __init__(self, config: OidcConfig, *,
                 jwks: JwksCache | None = None,
                 http_post: Callable[..., tuple[int, bytes, Mapping[str, str]]] = default_http_post,
                 clock: Callable[[], float] = time.time,
                 max_pending: int = MAX_PENDING_LOGINS) -> None:
        self.config = config
        self.jwks = jwks or JwksCache(config.jwks_uri)
        self._http_post = http_post
        self._clock = clock
        self._pending: dict[str, _PendingLogin] = {}
        if not 1 <= int(max_pending) <= 100_000:
            raise ValueError("max_pending is outside the accepted range.")
        self._max_pending = int(max_pending)

    # ------------------------------------------------------------------ login
    def begin_login(self) -> LoginStart:
        now = self._clock()
        self._prune(now)
        if len(self._pending) >= self._max_pending:
            raise LoginFailed("Too many pending logins; complete or retry them later.")
        state = b64url_encode(secrets.token_bytes(32))
        nonce = b64url_encode(secrets.token_bytes(32))
        pkce = generate_pkce_pair()
        expires_at = now + self.config.login_ttl_seconds
        self._pending[state] = _PendingLogin(
            nonce=nonce,
            verifier=pkce.verifier,
            redirect_uri=self.config.redirect_uri,
            created_at=now,
            expires_at=expires_at,
        )
        query = {
            "response_type": "code",
            "client_id": self.config.client_id,
            "redirect_uri": self.config.redirect_uri,
            "scope": " ".join(self.config.scopes),
            "state": state,
            "nonce": nonce,
            "code_challenge": pkce.challenge,
            "code_challenge_method": "S256",
        }
        separator = "&" if urllib.parse.urlsplit(
            self.config.authorization_endpoint).query else "?"
        url = self.config.authorization_endpoint + separator + urllib.parse.urlencode(query)
        return LoginStart(authorization_url=url, state=state, expires_at=_utc(expires_at))

    def complete_login(self, parameters: Mapping[str, str]) -> OidcIdentity:
        """Validate the callback and exchange the code for a verified identity."""

        if not isinstance(parameters, Mapping):
            raise StateMismatch("Authorization callback parameters are missing.")
        error = parameters.get("error")
        if error:
            raise LoginFailed(f"Identity provider returned error: {_safe_code(error)}")
        state = parameters.get("state")
        if not isinstance(state, str) or not 16 <= len(state) <= MAX_STATE_LENGTH:
            raise StateMismatch("Authorization state is missing or malformed.")
        pending = self._pending.pop(state, None)
        if pending is None:
            raise StateMismatch("Authorization state is unknown or already used.")
        now = self._clock()
        if now >= pending.expires_at:
            raise StateMismatch("Authorization state has expired.")

        code = parameters.get("code")
        if not isinstance(code, str) or not code or len(code) > MAX_CODE_LENGTH:
            raise LoginFailed("Authorization code is missing or malformed.")
        if parameters.get("iss") is not None and parameters.get("iss") != self.config.issuer:
            raise LoginFailed("Authorization response issuer does not match.")

        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": pending.redirect_uri,
            "client_id": self.config.client_id,
            "code_verifier": pending.verifier,
        }
        headers = {"Accept": "application/json"}
        if self.config.client_secret:
            # RFC 6749 §2.3.1: form-encode before Basic base64.
            identifier = urllib.parse.quote(self.config.client_id, safe="")
            secret = urllib.parse.quote(self.config.client_secret, safe="")
            headers["Authorization"] = "Basic " + base64.b64encode(
                f"{identifier}:{secret}".encode("ascii")
            ).decode("ascii")

        status, payload, _headers = self._http_post(
            self.config.token_endpoint, form, headers,
            self.config.http_timeout_seconds,
        )
        if status != 200:
            raise LoginFailed(f"Token endpoint returned HTTP {status}.")
        token_response = _strict_json(payload, what="Token response")
        if not isinstance(token_response, dict):
            raise LoginFailed("Token response must be a JSON object.")
        if token_response.get("error"):
            raise LoginFailed(f"Token endpoint returned error: {_safe_code(token_response['error'])}")
        token_type = str(token_response.get("token_type") or "").lower()
        if token_type not in {"bearer", "dpop"}:
            raise LoginFailed("Token response does not carry a bearer token.")
        id_token = token_response.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise LoginFailed("Token response is missing an ID token.")

        policy = JwtPolicy(
            issuer=self.config.issuer,
            audience=self.config.client_id,
            algorithms=self.config.algorithms,
            leeway_seconds=self.config.leeway_seconds,
            max_age_seconds=max(DEFAULT_ID_TOKEN_MAX_AGE, self.config.login_ttl_seconds),
            require_nonce=pending.nonce,
        )
        claims = verify_jwt(id_token, policy, self.jwks.get, now=self._clock())

        access_token = token_response.get("access_token")
        if isinstance(access_token, str) and claims.get("at_hash") is not None:
            parsed = parse_jwt(id_token)
            expected = access_token_hash(access_token, parsed.algorithm)
            if not isinstance(claims["at_hash"], str) or not hmac.compare_digest(
                claims["at_hash"], expected
            ):
                raise InvalidJwt("Access-token hash does not match the ID token.")

        audience = claims.get("aud")
        audiences = (audience,) if isinstance(audience, str) else tuple(audience)
        email = claims.get("email")
        verified = claims.get("email_verified")
        auth_time = claims.get("auth_time")
        if auth_time is not None and (
            isinstance(auth_time, bool) or not isinstance(auth_time, (int, float))
        ):
            raise InvalidJwt("JWT auth_time claim is malformed.")
        amr = claims.get("amr")
        if amr is not None and not (
            isinstance(amr, list) and all(isinstance(entry, str) for entry in amr)
        ):
            raise InvalidJwt("JWT amr claim is malformed.")
        return OidcIdentity(
            subject=str(claims["sub"]),
            issuer=str(claims["iss"]),
            audience=audiences,
            email=str(email) if isinstance(email, str) else None,
            email_verified=bool(verified) if isinstance(verified, bool) else False,
            name=str(claims.get("name") or "")[:255],
            preferred_username=str(claims["preferred_username"])
            if isinstance(claims.get("preferred_username"), str) else None,
            auth_time=int(auth_time) if auth_time is not None else None,
            amr=tuple(amr or ()),
            acr=str(claims["acr"]) if isinstance(claims.get("acr"), str) else None,
            idp_session_id=str(claims["sid"])
            if isinstance(claims.get("sid"), str) else None,
            claims=dict(claims),
        )

    # ----------------------------------------------------------------- logout
    def logout_url(self, *, id_token: str | None = None,
                   post_logout_redirect_uri: str | None = None) -> str | None:
        endpoint = self.config.end_session_endpoint
        if not isinstance(endpoint, str) or not endpoint:
            return None
        query: dict[str, str] = {"client_id": self.config.client_id}
        if id_token:
            query["id_token_hint"] = id_token
        if post_logout_redirect_uri:
            query["post_logout_redirect_uri"] = post_logout_redirect_uri
        separator = "&" if urllib.parse.urlsplit(endpoint).query else "?"
        return endpoint + separator + urllib.parse.urlencode(query)

    # ---------------------------------------------------------------- helpers
    def _prune(self, now: float) -> None:
        for state in [key for key, value in self._pending.items() if now >= value.expires_at]:
            self._pending.pop(state, None)

    def pending_count(self) -> int:
        self._prune(self._clock())
        return len(self._pending)


def _safe_code(value: Any) -> str:
    text = str(value or "")
    allowed = string.ascii_lowercase + string.digits + "_"
    cleaned = "".join(character for character in text.lower() if character in allowed)
    return cleaned[:64] or "unknown_error"


# ------------------------------------------------------------------- throttle
@dataclass
class _Bucket:
    failures: list[float] = field(default_factory=list)
    locked_until: float = 0.0


class LoginThrottle:
    """Per-key failure counting with lockout, shared by OIDC/SAML/password logins.

    Keys are chosen by the caller (for example ``"ip:203.0.113.7"`` or
    ``"sub:alice@example.com"``). The clock is monotonic and injectable so tests
    are deterministic. State is in memory only: a horizontally scaled deployment
    needs a shared store, which is an external dependency, not a claim here.
    """

    def __init__(self, *, max_failures: int = 5, window_seconds: int = 900,
                 lockout_seconds: int = 300, max_entries: int = 20_000,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if not 1 <= int(max_failures) <= 100:
            raise ValueError("max_failures must be between 1 and 100.")
        if not 1 <= int(window_seconds) <= 86_400:
            raise ValueError("window_seconds is outside the accepted range.")
        if not 1 <= int(lockout_seconds) <= 86_400:
            raise ValueError("lockout_seconds is outside the accepted range.")
        self.max_failures = int(max_failures)
        self.window_seconds = float(window_seconds)
        self.lockout_seconds = float(lockout_seconds)
        self.max_entries = int(max_entries)
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}

    @staticmethod
    def _key(key: str) -> str:
        value = str(key or "").strip()
        if not value or len(value) > 255:
            raise ValueError("A throttle key is required (max 255 characters).")
        return value

    def check(self, key: str) -> None:
        bucket = self._buckets.get(self._key(key))
        if bucket is None:
            return
        now = self._clock()
        if bucket.locked_until > now:
            raise ThrottledError(int(bucket.locked_until - now) + 1)

    def record_failure(self, key: str) -> None:
        key = self._key(key)
        now = self._clock()
        self._evict(now)
        bucket = self._buckets.setdefault(key, _Bucket())
        bucket.failures = [
            moment for moment in bucket.failures if now - moment <= self.window_seconds
        ]
        bucket.failures.append(now)
        if len(bucket.failures) >= self.max_failures:
            # Doubling lockout for repeat offenders within the window.
            multiplier = min(2 ** (len(bucket.failures) - self.max_failures), 8)
            bucket.locked_until = now + self.lockout_seconds * multiplier

    def record_success(self, key: str) -> None:
        self._buckets.pop(self._key(key), None)

    def reset(self) -> None:
        self._buckets.clear()

    def _evict(self, now: float) -> None:
        if len(self._buckets) < self.max_entries:
            return
        expired = [
            key for key, bucket in self._buckets.items()
            if bucket.locked_until <= now
            and (not bucket.failures or now - max(bucket.failures) > self.window_seconds)
        ]
        for key in expired:
            self._buckets.pop(key, None)
        if len(self._buckets) >= self.max_entries:
            self._buckets.pop(next(iter(self._buckets)))


# ---------------------------------------------------------------------- audit
_SENSITIVE_FRAGMENTS = (
    "token", "secret", "password", "authorization", "cookie", "code",
    "assertion", "credential", "session", "key",
)


def sanitize_audit_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Drop secret-bearing keys and bound every value (defence in depth)."""

    cleaned: dict[str, Any] = {}
    for key, value in fields.items():
        name = str(key)
        if any(fragment in name.lower() for fragment in _SENSITIVE_FRAGMENTS):
            continue
        if value is None or isinstance(value, (bool, int, float)):
            cleaned[name] = value
        elif isinstance(value, str):
            cleaned[name] = value[:512]
        elif isinstance(value, (list, tuple)):
            cleaned[name] = [str(entry)[:256] for entry in list(value)[:32]]
        else:
            cleaned[name] = str(value)[:256]
    return cleaned


def audit(sink: Callable[[dict[str, Any]], None] | None, event: str, *,
          outcome: str, subject: str | None = None,
          method: str | None = None, reason: str | None = None,
          request_id: str | None = None, remote_addr: str | None = None,
          **extra: Any) -> dict[str, Any]:
    """Emit one sanitized authentication audit event and return it."""

    record: dict[str, Any] = {
        "event": str(event)[:128],
        "outcome": str(outcome)[:32],
        "occurred_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "subject": str(subject)[:255] if subject else None,
        "method": str(method)[:16] if method else None,
        "reason": str(reason)[:128] if reason else None,
        "request_id": str(request_id)[:128] if request_id else None,
        "remote_addr": str(remote_addr)[:64] if remote_addr else None,
    }
    record.update(sanitize_audit_fields(extra))
    if sink is not None:
        try:
            sink(record)
        except Exception:  # pragma: no cover - never fail closed on audit trouble
            pass
    return record


__all__ = [
    "AuthDependencyError",
    "AuthError",
    "InvalidJwt",
    "JwksCache",
    "JwksError",
    "JwtPolicy",
    "LoginFailed",
    "LoginStart",
    "LoginThrottle",
    "OidcClient",
    "OidcConfig",
    "OidcIdentity",
    "PkcePair",
    "ProviderConfigError",
    "SignatureVerificationError",
    "StateMismatch",
    "ThrottledError",
    "UnknownSigningKey",
    "access_token_hash",
    "audit",
    "b64url_decode",
    "b64url_encode",
    "default_http_get",
    "default_http_post",
    "generate_pkce_pair",
    "parse_jwt",
    "public_key_from_jwk",
    "sanitize_audit_fields",
    "verify_jwt",
    "verify_signature",
]
