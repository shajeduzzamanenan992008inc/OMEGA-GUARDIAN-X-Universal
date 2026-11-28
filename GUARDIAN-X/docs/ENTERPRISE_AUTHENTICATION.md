# Enterprise authentication: OIDC, SAML, sessions and MFA (ENT-03)

**Status:** implementation complete for the supported profiles and tested
offline; **live verification against an owner-approved identity provider is
still an external dependency (EXT-02)**. No commercial IdP has been contacted,
no production identity configuration is included, and no live SSO claim is made.

**Reviewed:** 2026-11-28 · **Modules:** `src/ogx/enterprise/oidc.py`,
`saml.py`, `sessions.py`, `mfa.py` · **Tests:** `tests/test_oidc.py`,
`tests/test_saml.py`, `tests/test_sessions.py`, `tests/test_mfa.py`,
`tests/test_api.py`

## 1. Capability matrix

| Capability | Implementation | Automated tests | Live verification |
| --- | --- | --- | --- |
| OIDC authorization code + PKCE (S256 only) | `oidc.OidcClient` | local loopback test IdP over real HTTP | none (no approved IdP) |
| Issuer/audience/azp/exp/iat/nbf/nonce validation | `oidc.JwtPolicy`, `verify_jwt` | valid/expired/future/wrong-audience/azp cases | none |
| Asymmetric JWS only (RS/ES/EdDSA), `kid` JWKS | `oidc.parse_jwt`, `JwksCache` | rotation, unknown key, alg confusion, header-key refusal | none |
| Discovery + exact issuer match | `OidcConfig.from_discovery` | loopback discovery; mismatch refusal | none |
| Login state/nonce, single use and TTL | `OidcClient` | replay, unknown, expired state | none |
| SAML 2.0 SP (HTTP-POST), pinned certificate | `saml.SamlServiceProvider` | locally signed assertions, tampering, replay, XXE | none |
| SAML signature, audience, destination, recipient, conditions | `saml._verify_signature`, `_validate` | signed/tampered/expired/wrong-target cases | none |
| Interactive sessions | `sessions.SessionStore` | idle/absolute expiry, revocation, hashing, capacity | local file only |
| Session bearer tokens at the REST API | `api/server._authenticate` | session accepted, revoked session 401 | loopback HTTP |
| TOTP MFA (RFC 6238) with replay protection | `mfa.MfaService`, `verify_totp` | RFC 4226/6238 vectors, replay, lockout | none |
| Recovery codes (single use, scrypt-hashed) | `mfa` | single use, regeneration, normalization | none |
| MFA policy (off/admins/all) | `mfa.MfaPolicy` | policy matrix | admin config not wired to a tenant store |
| Brute-force lockout | `oidc.LoginThrottle` | lockout and reset with injected clock | in-process only |
| Audit events without secrets | `oidc.audit`, `sanitize_audit_fields` | redaction assertions | in-process sink only |

## 2. OIDC relying party

### 2.1 Flow

1. `begin_login()` creates a 256-bit `state`, a 256-bit `nonce`, and a PKCE
   verifier (43–128 unreserved characters). It returns the authorization URL
   with `response_type=code`, `code_challenge_method=S256`, and stores the
   pending attempt in memory with a 10-minute default TTL.
2. The browser returns `code` and `state`. `complete_login()` consumes the
   state exactly once (unknown, used and expired states are all refused),
   rejects provider errors without echoing their description, and exchanges the
   code at the token endpoint with `code_verifier`.
3. The ID token is verified before any claim is trusted: allow-listed
   asymmetric algorithm, `kid`-selected key from the configured JWKS, exact
   `iss`, `aud` contains this client, `azp` required for multi-audience tokens,
   `exp`/`iat`/`nbf` with a bounded leeway, maximum token age, and a
   constant-time `nonce` comparison. `at_hash` is checked when present.
4. The caller creates a session with `SessionStore.create(...)`. OIDC does not
   create sessions implicitly.

### 2.2 Refused inputs

* `alg=none`, HMAC algorithms, unknown algorithms, missing `kid` with an
  ambiguous key set, and keys not present in the JWKS.
* `jku`, `x5u`, `jwk` and `x5c` token headers (keys never come from the token).
* `crit` headers, duplicate JSON keys, oversized tokens/responses, non-JSON
  responses, redirects on back-channel calls, and plain HTTP endpoints outside
  loopback.
* Reused/expired/unknown `state`, reused `nonce`, wrong issuer/audience/`azp`,
  expired or future tokens, and tokens older than the accepted age.

### 2.3 JWKS handling

One bounded cache (512 KiB, 100 keys, 5-minute TTL). An unknown `kid` triggers
at most one forced refresh per 15 seconds, which prevents an attacker from
turning arbitrary `kid` values into a request storm. Rotation is therefore
picked up after the refresh interval; that delay is deliberate and documented.

## 3. SAML 2.0 Service Provider

Only the **HTTP-POST** profile is implemented, with a pinned IdP certificate.
The IdP certificate is configuration, never read from the response, so
signature-wrapping attacks that inject a new `KeyInfo` cannot select a key.

Verified before claims are used:

| Check | Behaviour |
| --- | --- |
| Status | must end with `:Success` |
| Signature | exactly one direct `ds:Signature` on Response or Assertion |
| Canonicalization | exclusive C14N only |
| Signature algorithm | RSA-SHA256/384/512 |
| Reference | one same-document reference (`""` for a signed Response or `#ID` for the signed element) |
| Transforms | `enveloped-signature` and an explicit exclusive-C14N transform only |
| Digest | SHA-256/384/512, compared in constant time |
| XML | DTD and entity declarations refused before parsing; no network/DTD loading; processing instructions refused |
| Issuer | exact IdP entity id |
| Audience | SP entity id present in `AudienceRestriction` |
| Destination / Recipient | exact ACS URL |
| SubjectConfirmation | bearer only, one confirmation, `NotOnOrAfter` required |
| Conditions | `NotBefore`/`NotOnOrAfter` with bounded clock skew |
| Correlation | `InResponseTo` must match a pending request; `RelayState` must match |
| Replay | assertion id consumed once, retained until its conditions expire |
| Encrypted assertions | refused (`SamlUnsupported`) |

`AuthnRequest` is deflate-compressed, base64-encoded and carries a unique id,
issue instant, ACS URL, protocol binding, SP issuer and NameID policy. Signed
AuthnRequests are **not** implemented and are refused at configuration time
rather than silently omitted.

Not in scope: SAML Single Logout, IdP-initiated SSO, artifact binding, XML
Encryption, ECDSA IdP keys, and attribute-based role mapping beyond passing
attributes to the caller.

## 4. Sessions

* Token format `ogxss.<32-hex id>.<secret>`; only `sha256(secret)` is stored.
* Idle timeout (default 8 h) **and** absolute lifetime (default 12 h) are both
  enforced; activity cannot extend the absolute cap.
* Revocation is immediate; `revoke_all(subject)` supports "sign out
  everywhere".
* Store is a 0600 JSON file under `OGX_HOME`, written atomically with symlink
  refusal and a bounded record count. Corrupt or unreadable state fails closed.
* The REST API accepts session tokens and maps them to a user `Principal`
  (roles, tenant, display name). No login endpoint is exposed: an operator must
  wire the OIDC/SAML callback to `SessionStore.create` in their deployment.

## 5. MFA

* TOTP: 160-bit Base32 seed, 6 digits, 30-second step, SHA-1 by default,
  ±1-step acceptance window, and strictly increasing counter (a valid code is
  refused the second time).
* The seed is sealed with the configured KMS provider (`mfa-totp` purpose,
  AAD = subject) and never appears in `status()`, logs or audit records.
* Recovery codes: ten 50-bit codes from a Crockford-style alphabet, stored as
  per-code `scrypt` (N=16384, r=8, p=1) hashes, single use, regenerable only
  while MFA is active. Input is case- and separator-insensitive and maps
  ambiguous characters.
* `MfaPolicy` supports `off`, `admins` and `all`. Enforcement must be called by
  the login route; this module does not magically enforce policy in code paths
  that never call it.
* Failed confirmations/verifications feed `LoginThrottle` when one is supplied.

## 6. CLI and API integration

```bash
ogx enterprise oidc-discover --issuer https://idp.example --client-id ogx \
    --redirect-uri https://app.example/auth/callback
ogx enterprise mfa-enroll --subject alice@example.com --json
ogx enterprise mfa-confirm --subject alice@example.com --code 123456
ogx enterprise mfa-status --subject alice@example.com
ogx enterprise mfa-verify --subject alice@example.com --code 123456
ogx enterprise mfa-disable --subject alice@example.com
ogx enterprise session-list --subject alice@example.com
ogx enterprise session-revoke-all --subject alice@example.com
ogx enterprise saml-verify --config sp.json --response response.b64
```

`oidc-discover` performs discovery only: it requests no token and prints no
secret. `saml-verify` reads a JSON config containing `entity_id`, `acs_url`,
`idp_entity_id`, `idp_sso_url` and either `idp_certificate_pem` or
`idp_certificate_file`, then validates the base64 response.

The API advertises `authentication.interactive_sessions = true` and keeps
`human_sso = false` because no IdP is configured in the server process.
Session tokens are distinct from `ogxst.` service tokens; both are rate-limited
per token hash.

## 7. Dependencies

The base install stays stdlib-only. Signature validation uses the maintained
`cryptography` package, and SAML XML parsing uses `lxml`:

```bash
pip install 'omega-guardian-x[auth]'   # OIDC, MFA envelope crypto, attestations
pip install 'omega-guardian-x[saml]'   # cryptography + lxml
```

Both packages are imported lazily inside the functions that need them; the
architecture test now fails if a third-party import exists at module scope or
if a lazy third-party import is not declared as an extra.

## 8. Threat model (implemented controls)

| Threat | Control | Residual risk |
| --- | --- | --- |
| Authorization-code interception | PKCE S256, exact redirect URI, single-use state | malicious browser extension can still act inside a logged-in session |
| ID-token forgery / alg confusion | allow-listed asymmetric JWS, JWKS `kid`, pinned issuer, no header keys | a compromised IdP signing key is trusted until JWKS rotation |
| Login CSRF / replay | unguessable single-use `state`, nonce binding, TTL | in-memory pending state is per-process |
| Token substitution across clients | exact `aud`; `azp` for multi-audience | misconfigured client registration is an owner error |
| XML signature wrapping | pinned certificate, one direct Signature, exact reference/target, restricted transforms | lxml/C14N implementation bugs are outside this code |
| XXE / entity expansion | DTD/entity refusal, no network, no DTD loading | none known in this path |
| SAML response replay | one-time assertion id with condition-based expiry | in-memory cache; restart clears it |
| Session theft | opaque high-entropy token, hashed at rest, idle+absolute expiry, immediate revocation | local file readable by a same-user attacker; no device binding |
| MFA code replay | strictly increasing TOTP counter | TOTP is phishable; no WebAuthn |
| Recovery-code theft | scrypt hashes, single use, regeneration | codes are bearer secrets once printed |
| Brute force | per-key failure window with doubling lockout | in-process; distributed attacks need a shared store |
| Secret leakage via audit/logs | sanitizer drops token/secret/password/code/assertion/key fields and bounds values | application code outside these modules may still log request bodies |

## 9. Verification

```bash
python -m pytest tests/test_oidc.py tests/test_sessions.py tests/test_mfa.py -q
python -m pytest tests/test_saml.py -q
python -m pytest tests/test_api.py -q
PYTHONPATH=core python -m unittest _dev.tests.test_architecture
```

The OIDC tests start a real loopback HTTP IdP and exercise discovery, JWKS,
authorization, PKCE verification at the token endpoint, ID-token validation and
failure paths. The SAML tests build XMLDSig signatures independently with
`lxml`/`cryptography` and cover tampering, replay, XXE and unsupported
transforms. The canonical full-suite result and exact commit are recorded in
`docs/MASTER_COMPLETION_TRACKER.md`.

## 10. Exact external dependency for live acceptance

Supply a non-production tenant on an authorized OIDC and/or SAML provider plus
the owner's MFA policy:

1. Register a confidential or public client with redirect URI
   `https://<staging-host>/auth/callback` and scopes `openid profile email`.
2. Publish the issuer/JWKS endpoints over HTTPS (loopback HTTP is accepted only
   for tests).
3. For SAML, register the SP entity id and ACS URL and provide the IdP signing
   certificate.
4. Wire the callback route to `OidcClient.complete_login` /
   `SamlServiceProvider.complete_login`, then to `SessionStore.create`.
5. Run the live acceptance procedure: login, logout, session revocation, JWKS
   rotation, expired/replayed state, wrong audience, MFA enrol/verify/recover,
   and lockout. Record IdP name/version, timestamps and evidence hashes.

Until that exists, ENT-03 is **IMPLEMENTED and TESTED offline**, with
**LIVE_VERIFIED = false**. It is not reported as a completed production SSO
integration.
