# Enterprise authorization and REST API (ENT-04, ENT-05, ENT-08, UI-04, UI-05, UI-06)

**Status:** implemented and tested offline. OIDC/SAML login, interactive
sessions and TOTP MFA now exist as tested libraries (ENT-03), and the API
accepts `ogxss.` interactive session tokens in addition to `ogxst.` service
tokens. No identity provider is configured in the server process, so human SSO
is not live-verified; see `docs/ENTERPRISE_AUTHENTICATION.md`.

**Review date:** 2026-11-28

## 1. What exists

| Capability | Module | State |
| --- | --- | --- |
| One deny-by-default policy engine | `src/ogx/enterprise/authz.py` | implemented, tested |
| Role/permission matrix with inheritance | `authz.ROLE_PERMISSIONS` | implemented, tested |
| Tenant-bound service identities | `src/ogx/enterprise/service_identity.py` | implemented, tested |
| Scoped, expiring, revocable bearer tokens | `service_identity.py` + `store.py` | implemented, tested |
| Authenticated REST API `v1` | `src/ogx/api/server.py` | implemented, tested |
| Dashboard (same-origin assets) | `src/ogx/api/dashboard.py` | implemented, served and tested; Chromium 153 E2E recorded 2026-11-28 |
| Interactive sessions + session bearer tokens | `enterprise/sessions.py`, `api/server.py` | implemented, tested (idle/absolute expiry, revocation, hashed tokens) |
| OIDC RP, SAML SP, TOTP MFA | `enterprise/oidc.py`, `saml.py`, `mfa.py` | implemented, tested offline; live IdP BLOCKED_EXTERNAL |
| Cross-interface decision parity | `authz.PolicyEngine` used by CLI, API and store helpers | implemented, tested |
| Audit of every decision | `PolicyEngine(audit_sink=...)`, `audit_events` table | implemented, tested |

Not implemented and not claimed: live enterprise SSO configuration, cookie
sessions, WebAuthn, RBAC custom-role authoring, HA or TLS termination, and a
live PostgreSQL service (ENT-02). OIDC/SAML/MFA are implemented and tested
against local fixtures; that is not presented as a live IdP integration.

## 2. Roles and actions

Roles: `owner`, `admin`, `developer`, `auditor`, `viewer`. Actions are the
29 values in `authz.Action` (for example `project.read`, `project.write`,
`workflow.run`, `workflow.approve`, `job.requeue`, `plugin.grant`,
`audit.export`, `secret.read`, `kms.rotate`, `service_account.manage`,
`break_glass`).

`owner` holds every action. `admin` holds everything except
`organization.delete`. `developer` may read and write projects, run workflows
and propose AI changes but cannot approve them, manage members or read audit
exports. `auditor` holds the read surface plus `audit.export`. `viewer` holds
read-only project/host/workflow/job/plugin/governance actions.

Three properties are enforced and tested:

1. **Deny by default.** An unknown action, unknown role, absent principal, or a
   principal with no tenant binding for a tenant-scoped resource is denied with
   a machine-readable rule (`deny.unknown_action`, `deny.unknown_role`,
   `deny.no_principal`, `deny.tenant_missing`).
2. **Explicit deny precedence.** A principal carrying `denied={action}` is
   refused even when its role grants the action (`deny.explicit`).
3. **Scope intersection for services.** A service token's effective permission
   set is `role_permissions ∩ token_scopes`. A token can never exceed its
   account's role (`deny.role`) and cannot escape its own scope list
   (`deny.scope`).

Break-glass is an action, not a bypass: it requires `owner`/`admin`, a reason of
at least 16 characters, and it is written to the audit sink like every other
decision.

## 3. Service identities and tokens

`ServiceIdentityManager` creates a service account inside exactly one
organization with one base role (`admin`, `developer`, `auditor`, `viewer`) and
an explicit scope list that must be a subset of that role. Tokens:

* format `ogxst.<32 hex token id>.<>=32 char secret>`; the secret is generated
  with `secrets.token_urlsafe(32)` and stored **only** as SHA-256;
* returned exactly once, with a warning that it is not recoverable;
* lifetime bounded to 60 s – 30 days, tenant-bound, revocable, and invalidated
  when the account is disabled;
* listed only by fingerprint (`sha256:<16 hex>`), never by value;
* authentication failures are uniform (`invalid_token`) and never echo the
  presented secret or reveal whether an account exists.

Managed through the CLI:

```bash
ogx enterprise service-account-create --org <id> --name ci --role developer \
  --scopes project.read,project.write --actor-subject owner@example.com
ogx enterprise token-issue --org <id> --account <account-id> \
  --actor-subject owner@example.com --ttl 3600
ogx enterprise token-revoke --org <id> --token-id <token-id> \
  --actor-subject owner@example.com
ogx enterprise tokens --org <id> --actor-subject owner@example.com
```

## 4. REST API v1

Start: `ogx serve --host 127.0.0.1 --port 8765` (the server refuses any
non-loopback bind; terminate TLS in a reverse proxy for remote use).

| Method | Path | Action |
| --- | --- | --- |
| GET | `/health`, `/ready` | none (liveness/readiness; no internals) |
| GET | `/api/v1/meta` | none (version, auth scheme, limits) |
| GET | `/api/v1/organizations` | `organization.read` |
| GET | `/api/v1/organizations/{org}` | `organization.read` |
| GET | `/api/v1/organizations/{org}/projects` | `project.read` |
| POST | `/api/v1/organizations/{org}/projects` | `project.write` |
| GET | `/api/v1/organizations/{org}/members` | `member.read` |
| GET | `/api/v1/organizations/{org}/audit` | `audit.read` |
| GET | `/api/v1/organizations/{org}/audit/export` | `audit.export` |
| GET | `/api/v1/organizations/{org}/governance/records` | `governance.read` |
| POST | `/api/v1/organizations/{org}/governance/records` | `governance.write` |
| GET | `/api/v1/hosts`, `/api/v1/hosts/{id}` | `host.read` |
| GET | `/api/v1/jobs/stats` | `job.read` |
| GET | `/api/v1/plugins` | `plugin.read` |
| GET | `/api/v1/policy/matrix` | `policy.read` |
| POST | `/api/v1/authorization/check` | `policy.read` (decision probe) |
| GET | `/`, `/dashboard.css`, `/dashboard.js` | none (assets; data needs a token) |

Behavioural guarantees:

* Tenant scoping is a policy input: the path organization id becomes the
  resource tenant, so a token from tenant A receives `deny.tenant_mismatch`
  (HTTP 403) for tenant B.
* `Authorization: Bearer` is required; a missing token returns 401 with
  `WWW-Authenticate`, an invalid/expired/revoked one returns 401 `invalid_token`.
* Writes require `application/json`, are capped at 64 KiB (`413` otherwise), and
  are capped again by pagination bounds (`limit` 1–200, `offset` ≥ 0).
* `Idempotency-Key` (8–128 chars) replays the stored response; reuse with a
  different body is `409 idempotency_conflict`.
* Responses are `Cache-Control: no-store`; every response carries
  `X-Request-Id`; errors use `{"error": {"code", "message", "request_id"}}`.
* A request carrying a foreign `Origin` is refused (`403 origin_not_allowed`);
  no CORS headers are emitted, so browsers cannot read cross-origin data.
* Rate limiting is per bearer token (hashed key, 120 requests/minute default,
  `429` + `Retry-After`).
* Unexpected exceptions return a generic `500 internal_error` with a request id;
  no traceback, path or credential is echoed.

## 5. Dashboard (UI-05)

`/` serves a dependency-free control plane with six views: overview (projects,
members, hosts, queue), projects, hosts and capabilities, governance records,
audit (with NDJSON export) and the role/action matrix. Data comes exclusively
from the authenticated API, so the UI cannot bypass server-side authorization.
The bearer token is kept in a JavaScript variable only — never
`localStorage`/`sessionStorage`/cookies. Assets are separate files with a strict
CSP (`default-src 'none'; script-src 'self'; style-src 'self'`), `X-Frame-Options:
DENY`, `nosniff` and `Referrer-Policy: no-referrer`.

## 6. Evidence

Commands run 2026-11-28 in `GUARDIAN-X/`:

```bash
python -m pytest tests/test_authz.py tests/test_enterprise_identity.py \
  tests/test_api.py tests/test_crypto_kms.py tests/test_cloud_host.py -q
# 81 passed

python -m pytest tests/test_oidc.py tests/test_saml.py tests/test_sessions.py \
  tests/test_mfa.py tests/test_attestation.py -q
# 88 passed, 3 skipped (Windows symlink cases)

python -m pytest -q
# 1362 passed, 43 skipped, 119 subtests passed

ogx authz matrix                       # exit 0
ogx authz check --action project.delete --roles viewer   # DENY, exit 1
ogx authz check --action project.read --roles viewer     # ALLOW, exit 0
```

`tests/test_api.py` exercises real HTTP over a loopback socket: 401 without a
token, tenant mismatch 403, scope denial, idempotent replay and conflict,
governance round-trip, audit export scope, policy parity with the local engine,
foreign Origin, wrong content type, pagination bounds, 404/405 and dashboard
assets/CSP.

## 7. Remaining gaps (honest)

* ENT-03 login libraries exist, but no approved IdP is configured and no login
  HTTP route is shipped, so a deployment must wire the callback and MFA policy.
* ENT-02 PostgreSQL support is opt-in and tested only when
  `OGX_TEST_POSTGRES_URL` is supplied; the default API remains single-node
  SQLite with the documented WAL/single-writer limits.
* OpenAPI 3.1 is generated at `/api/v1/openapi.json`; there is still no written
  deprecation policy, no HA deployment and no TLS termination.
* Metrics are per-process with optional SQLite persistence; OTLP/HTTP tracing
  and signed alert webhooks are implemented, but no live collector/receiver is
  verified.
* The dashboard has automated asset/API tests and a recorded Chromium 153 E2E
  (`docs/evidence/dashboard-e2e-2026-11-28.json`); no accessibility audit ran.

## 8. Operational endpoints

| Endpoint | Authentication | Purpose |
| --- | --- | --- |
| `GET /health` | public (loopback) | liveness |
| `GET /ready` | public (loopback) | datastore readiness |
| `GET /api/v1/meta` | public (loopback) | versions, limits, endpoint map |
| `GET /api/v1/openapi.json` | bearer | generated OpenAPI 3.1 document |
| `GET /api/v1/metrics` | bearer | metrics snapshot; `?format=prometheus` returns text |

The metrics endpoint returns only aggregates (route label, status code,
duration, in-flight, uptime) and never a tenant id, subject, token or body.
Route labels collapse identifiers (`/api/v1/hosts/{id}`), so cardinality cannot
grow with traffic. Both endpoints are bearer-authenticated even on loopback,
because a local unprivileged process could otherwise read operational data.

`tests/test_observability.py` asserts the 401 without a token, that real traffic
is counted, that the Prometheus rendering carries no raw identifiers, and that
the OpenAPI document lists the implemented paths with the bearer scheme.
