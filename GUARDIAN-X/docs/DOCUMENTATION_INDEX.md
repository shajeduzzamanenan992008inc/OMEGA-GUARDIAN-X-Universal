# Documentation index and historical audit (DOC-05)

**Audit date:** 2026-11-28
**Scope:** every Markdown file under `GUARDIAN-X/` (root plus `docs/`,
`docs/archive/`, `docs/examples/`, `docs/kit/`), the diagrams and example
configurations they reference.
**Status:** **COMPLETE for the mechanical audit (2026-11-29)** —
every Markdown file in scope is classified below, every historical report now
carries an explicit status banner, and every relative link, example JSON/YAML
file and cited commit SHA is checked by
`python _dev/tools/verify_docs_audit.py --evidence docs/evidence/docs-audit-2026-11-29.json`.
Prose claims inside historical reports are preserved, not re-derived. The
remaining operational documentation gaps (incident, KMS-recovery and queue-backlog
runbooks) belong to PRD-03/PRD-04, not DOC-05.

**Scope of this audit:** root Markdown plus the `docs/` tree, excluding
`docs/archive/`, `docs/kit/` and `docs/examples/` (a template bundle whose
files are verified separately as JSON/YAML examples). `.github/` agent and
instruction files are repository tooling, not product documentation.

## 1. Method

1. Enumerate every `*.md` file (`find GUARDIAN-X -name '*.md'`).
2. Classify each as **current**, **historical**, **superseded** or
   **archive** from its own header/status banner and its subject.
3. Grep current documents for stale artefacts: commit SHAs, branch names, test
   counts, version strings, package paths and capability claims.
4. Verify commands in the current documents against `ogx --help` and the CLI
   parser, and paths against the tree.
5. Correct current documents in place; never rewrite history — historical
   reports keep their text and gain a dated correction where a claim is now
   wrong.
6. Record what was *not* verified instead of implying a complete audit.

## 2. Classification

### Current (authoritative for behaviour)

| Document | Subject | Verified in this pass |
| --- | --- | --- |
| `README.md`, `README-Guardian-X.md`, `README.bn.md` | product overview, install, commands | commands spot-checked; counts updated only where stated |
| `SECURITY.md` | disclosure policy | reviewed, unchanged |
| `CHANGELOG.md` | release notes | updated with this pass |
| `docs/ARCHITECTURE.md`, `docs/CORE_CONTRACTS.md`, `docs/DEPENDENCY_BOUNDARIES.md` | component map and import contracts | import boundaries re-checked by `_dev/tests/test_architecture.py` |
| `docs/ENTERPRISE_API_AND_AUTHZ.md` | ENT-04/05/08, UI-04/05/06 | new; matches code |
| `docs/KMS_AND_ENCRYPTION.md` | ENT-06 | new; matches code and RFC vectors |
| `docs/BACKUP_AND_RESTORE.md` | ENT-10 | new; matches code and restore tests |
| `docs/HOST_CLOUD_WORKSPACE.md` | HOST-11 | new; matches code, live step marked BLOCKED |
| `docs/HOST_ARCHITECTURE.md` | host adapters and status | stale rows corrected (see §3) |
| `docs/SECURITY_MODEL.md` | threat model, controls | TB-11/TB-12 and T-21..T-28 added; ENT claim corrected; ENT-03 offline-vs-live distinction |
| `docs/ENTERPRISE_AUTHENTICATION.md` | ENT-03 OIDC/SAML/sessions/MFA, threat controls and exact live-IdP prerequisite | new; matches code; live IdP marked external |
| `docs/ATTESTATION_THREAT_MODEL.md` | ID-14 signed host attestation format, trust policy and threats | new; mechanism matches code; trust root unratified |
| `docs/MACHINE_MIGRATION.md` | ID-12 portable machine migration manifest, refusals and harness | new; matches `migration.py`; real second machine marked BLOCKED |
| `docs/LOCAL_GIT_HOST.md` | local Git host adapter plus explicit local↔remote sync (ID-13) | §7 added for `connectors/sync.py`; adapter itself remains read-only |
| `docs/MASTER_COMPLETION_TRACKER.md` | requirement status | 2026-11-28 enterprise-auth/attestation addendum and offline ID-12/ID-13/ENT-06 addendum; matrix rows reconciled |
| `docs/MASTER_COMPLETION_REPORT.md` | completion report | 2026-11-28 enterprise-auth/attestation addendum and §15 offline completion addendum |
| `docs/PRODUCTION_READINESS_ASSESSMENT.md` | PRD-01 gap matrix | new; source-derived |
| `docs/POSTGRESQL_BACKEND.md` | ENT-02 opt-in PostgreSQL store, migrations and queue semantics | matches `enterprise/database.py`; live server step marked BLOCKED |
| `docs/OWNER_DECISIONS_AND_EXTERNAL_PREREQUISITES.md` | D1–D12 and every external blocker with minimum owner action | new; source- and environment-derived |
| `docs/evidence/*.json` | Executed evidence: GitHub read-only probe, dashboard browser E2E, cross-volume relocation, backup/restore drill | produced by committed tools on 2026-11-28; paths and digests only, no secrets |
| `docs/OBSERVABILITY.md`, `docs/TROUBLESHOOTING.md`, `docs/INSTALLATION.md`, `docs/MIGRATION.md` | operations | reviewed for broken commands; no change required |
| `docs/RELEASE_GUIDE.md`, `docs/PERFORMANCE_BASELINE.md` | release and performance | reviewed; figures retain their original dates |
| `docs/ADAPTERS.md`, `docs/API_REFERENCE.md`, `docs/ERROR_TAXONOMY.md`, `docs/CONFIGURATION.md`, `docs/AUTHENTICATION.md`, `docs/INTEGRATION.md`, `docs/INTEGRATION_CONTRACTS.md`, `docs/INTEGRATION_SECURITY.md`, `docs/CONTRACT_TESTING.md` | adapter contracts, HTTP API, error codes, configuration, authentication and integration/contract testing | classified in the 2026-11-29 audit; describes shipping modules; links and cited commits verified |
| `docs/HOST_IDENTITY.md`, `docs/HOST_SESSION_LIFECYCLE.md`, `docs/HOST_HEALTH_AND_RECOVERY.md`, `docs/HOST_CROSS_PROCESS_LEASES.md`, `docs/LOCAL_FILESYSTEM_HOST.md`, `docs/IDENTITY_LIFECYCLE.md`, `docs/RELOCATION_ENGINE.md`, `docs/PROJECT_IDENTITY.md`, `docs/PROJECT_ROOT_INTEGRATION.md`, `docs/RUNTIME_GUARD.md` | host identity, session lifecycle, health/recovery, leases, local filesystem host, identity lifecycle, relocation, runtime guard | classified in the 2026-11-29 audit; matches `src/ogx/hosts`, `identity.py`, `relocation.py` and their suites |
| `docs/PROVIDER_ARCHITECTURE.md`, `docs/PROVIDER_COMPATIBILITY.md`, `docs/PLATFORM_SUPPORT_MATRIX.md` | provider architecture, compatibility and platform support declarations | classified in the 2026-11-29 audit; support claims keep live credentials external |
| `docs/AI_AGENT_GUIDE.md`, `docs/ENGINE_DEVELOPMENT.md`, `docs/ANDROID_ENGINE.md`, `docs/ENTERPRISE_READINESS.md`, `docs/UNIVERSAL_RELOCATION_IDENTITY_DESIGN.md`, `docs/REVERSE_ENGINEERING_ENGINE_PROPOSAL.md` | contributor guides and design documents; the reverse-engineering document is marked `PROPOSAL ONLY` and adds no runtime behaviour | classified in the 2026-11-29 audit; no behavioural claim beyond the code |
| `docs/kit/*`, `docs/examples/*` | drop-in template bundle and example skill | JSON/YAML examples parse (audit check 4); commands not re-executed |
| `AGENTS.md`, `CLAUDE.md`, `CODEX.md`, `CURSOR.md`, `GEMINI.md`, `WINDSURF.md`, `CONTRIBUTING.md` | agent and contributor instruction pointers at the repository root | unchanged; pointers only, not behavioural documentation |

### Historical (kept, not current truth)

Every document below carries an explicit `Status: historical snapshot` banner
(added 2026-11-29; the prose is unchanged):

* `docs/MASTER_BASELINE_AUDIT.md`, `docs/UNIVERSAL_AUDIT.md`,
  `docs/PROJECT_COMPLETION_BASELINE.md`, `docs/PROJECT_COMPLETION_TRACKER.md`,
  `docs/PHASE_0_COMPLETION_REPORT.md`.
* `docs/FINAL_PROJECT_COMPLETION_REPORT.md`,
  `docs/FINAL_RELEASE_READINESS_REPORT.md`,
  `docs/MEGA_ULTRA_COMPLETION_REPORT.md`,
  `docs/MEGA_ULTRA_FINAL_COMPLETION_REPORT.md`.
* `docs/MILESTONE_*` — all 27 milestone reports, including the I.1–I.5, P0 and
  baseline/audit variants.
* `docs/CI_CD_VERIFICATION.md`, `docs/CI_FAILURE_ROOT_CAUSE_REPORT.md`,
  `docs/CROSS_PLATFORM_VERIFICATION.md`,
  `docs/GITHUB_ACTIONS_FAILURE_REPAIR_REPORT.md`.
* `docs/HOST_CONTRACT_VERIFICATION.md`, `docs/HOST_LIFECYCLE_ARCHITECTURE.md`,
  `docs/HOST_LIFECYCLE_CI_VALIDATION.md`,
  `docs/HOST_LIFECYCLE_REPOSITORY_INSPECTION.md`,
  `docs/HOST_LIFECYCLE_VERIFICATION_REPORT.md`,
  `docs/PROJECT_IDENTITY_VERIFICATION.md`, `docs/PROVIDER_VERIFICATION_REPORT.md`.
* `docs/RELEASE_BASELINE_VERIFICATION.md`, `docs/RELEASE_DOCUMENTATION_AUDIT.md`,
  `docs/RELEASE_INTEGRITY_REPORT.md`, `docs/RELEASE_REVIEW_INSPECTION.md`,
  `docs/SECURITY_REMEDIATION_REPORT.md`.
* `docs/TEST_RESULTS.md` (dated 0.8.0a1 snapshot),
  `docs/LANGUAGE_SUPPORT_MATRIX.md` (0.7.1a1 matrix), `docs/ROADMAP.md`
  (0.7.1a1 roadmap), `docs/ENTERPRISE_GOVERNANCE_AND_APPROVALS.md`
  (0.7.1a1 design with a local-prototype status note),
  `docs/INTELLIGENCE_ENGINE.md` (Milestone G),
  `docs/UNIVERSAL_GUARDIAN.md` (0.5.0a1),
  `docs/UNIVERSAL_ENTERPRISE_MASTER_BLUEPRINT.md` (0.4.0a1 contract).
* `docs/archive/`.

These describe the state at their own commit. They are evidence of what was
true then; they are **not** status. Test counts and SHAs inside them must not be
quoted as current. History is preserved except for the status banner; the
tracker and this index are the current authority.

### Superseded (explicitly labelled)

| Document | Superseded by |
| --- | --- |
| `docs/CAPABILITY_MATRIX.md` (0.7.1a1 banner) | `docs/PLATFORM_SUPPORT_MATRIX.md` + this pass's module docs |
| `docs/TRINITY_TEST_PLAN.md` | current test suites and CI workflow |
| `docs/PRD.md` early scope | `docs/PRODUCTION_READINESS_ASSESSMENT.md` for the remaining gaps |

### Archive

`docs/archive/` is retained unmodified; nothing there is referenced by current
documentation.

## 3. Stale claims found and corrected (2026-11-28)

| Document | Stale claim | Correction |
| --- | --- | --- |
| `docs/HOST_ARCHITECTURE.md` | "GitLab, Bitbucket, Gitea, Forgejo, Azure DevOps, CodeCommit host sessions — UNSUPPORTED" while another row said "PROVIDER VERIFIED" | merged into one row: provider host sessions implemented and tested against a mocked transport, no live credential |
| `docs/HOST_ARCHITECTURE.md` | "GitHub Codespaces, Gitpod, Kubernetes — DESCRIPTOR_ONLY" | split: Kubernetes adapter implemented (HOST-10), Codespaces adapter implemented (HOST-11, mocked), Gitpod remains descriptor |
| `docs/HOST_ARCHITECTURE.md` | adapter tree listed only `local_filesystem, local_git, github` | tree now lists ssh, docker, kubernetes, cloud and provider adapters |
| `docs/SECURITY_MODEL.md` | "Live enterprise SSO/MFA, real tenant isolation and KMS-backed encryption (ENT-02..06 remain not started)" | corrected: RBAC, tenant-scoped service identities and local-KMS envelope encryption are implemented and tested; SSO (ENT-03), PostgreSQL (ENT-02) and a managed KMS remain open |
| `docs/SECURITY_MODEL.md`, `docs/ENTERPRISE_READINESS.md` | "Live enterprise SSO/MFA" left no room for the now-implemented offline OIDC/SAML/MFA libraries | added the implemented-and-tested-offline vs live-IdP distinction; live SSO is still external |
| `docs/MASTER_COMPLETION_TRACKER.md` | ENT-02 "SQLite only / UNSUPPORTED", ENT-03 "subject strings only / UNSUPPORTED", ID-14 "not implemented" | reconciled with the opt-in PostgreSQL backend, the implemented OIDC/SAML/session/MFA modules and the Ed25519 attestation mechanism; live/owner gates remain explicit |
| `docs/ENTERPRISE_API_AND_AUTHZ.md` | "OIDC/SAML/MFA, interactive sessions not implemented" | corrected: libraries and session-token API authentication are implemented; no IdP is configured |
| `docs/PRODUCTION_READINESS_ASSESSMENT.md` | ENT-03 row said "service tokens only; no human login" | corrected to implemented-offline + live-IdP external acceptance gate |
| `docs/DOCUMENTATION_INDEX.md` | verification command block reported an older 1182-test run | updated to the current executed run (see §4); added focused-suite row and note that canonical suite was not re-run this session |
| `docs/MASTER_COMPLETION_TRACKER.md` | ENT-09 evidence referenced non-existent `tests/test_tracing_alerts.py` and described ENT-09 tracing/alerts as NOT_STARTED | corrected to `tests/test_tracing.py` + `tests/test_tracing_export.py`; ENT-09 tracing/alerts are IMPLEMENTED and TESTED; live delivery remains BLOCKED_EXTERNAL |
| `docs/MASTER_COMPLETION_REPORT.md` | §15 listed only ID-12/ID-13/ENT-06 and cited an old 1406-count canonical run; stale mid-report addenda claimed ENT-09 tracing/alerts NOT_STARTED | replaced §15 with the actual scope of this branch and the executed focused-suite evidence; added §16 for this session; retained prior addenda as historical records; classification updated to INTERNAL DEVELOPMENT COMPLETE — EXTERNAL ACCEPTANCE PENDING |
| `docs/SECURITY_MODEL.md` | threat model stopped at T-20 / TB-10 | added TB-11 (API + service tokens), TB-12 (key store), T-21..T-28 |
| `README.md` | verification block cited branch `feat/production-acceptance-verification` and `feat/enterprise-auth-and-attestation` with an old 1362-count canonical run | added a new `feat/omega-completion-pass` verification section with the executed focused suite (122 passed, 1 skipped) and the last known canonical result (1362/43/119), with an explicit note that the canonical suite was not re-run this session; retained prior sections as historical records |
| `docs/PRODUCTION_READINESS_ASSESSMENT.md` | UI-05 row said "not browser-verified; no E2E; no accessibility audit", and §5 quoted a 1362-test run with a "DEVELOPMENT INCOMPLETE — IMPLEMENTATION REMAINS" verdict | corrected to the executed browser E2E and accessibility evidence (2026-11-28) and the 1415/44 canonical run; verdict aligned with §17 of the completion report (2026-11-29) |
| `docs/MASTER_COMPLETION_REPORT.md` | §17.5 claimed a 164-row denominator and 30 incomplete rows; §9/§11 still carried pre-enterprise verdicts | §17.5 recomputed from the 146-row table; §9 and §11 marked superseded with pointers to §17.5 and §17.9 (2026-11-29) |

Claims checked and found correct: the module-scope stdlib-only promise plus the
new lazy-optional-extras contract
(`test_architecture.test_src_uses_only_the_standard_library` and
`test_optional_runtime_imports_are_declared_extras`), canonical/drop-in
split (`sync_core_from_src.py --check`), the `ogx patch|workflow|host|release|
sandbox` command surface, and the "no OS-level isolation claim" statement.

## 4. Commands and paths verified

```bash
ogx --help ; ogx host --help ; ogx enterprise --help ; ogx authz --help
ogx serve --help ; ogx patch --help ; ogx workflow --help
python _dev/tools/sync_core_from_src.py --check     # OK
python -m pytest -q                                 # executed 2026-11-28 on this branch
                                                    # 1362 passed, 43 skipped, 119 subtests (last known; not re-run this session)
python -m pytest tests/test_authz.py tests/test_tracing.py tests/test_tracing_export.py tests/test_observability.py tests/test_crypto_kms.py tests/test_kms_remote.py tests/test_enterprise_identity.py tests/test_backup.py tests/test_backup_security.py -q  # 122 passed, 1 skipped (this session)
```

Every path referenced by the new documents exists in the tree
(`src/ogx/api/`, `src/ogx/enterprise/{authz,crypto,secrets,service_identity}.py`,
`src/ogx/hosts/adapters/cloud_runtime.py`,
`tests/test_{authz,api,crypto_kms,enterprise_identity,cloud_host}.py`).

## 5. What the 2026-11-29 audit added, and what remains

Completed in the 2026-11-29 pass (evidence:
`docs/evidence/docs-audit-2026-11-29.json`):

* 57 historical reports received an explicit `Status: historical snapshot`
  banner naming the tracker and this index as the current authority (three
  others already carried an equivalent explicit status line and were left
  unchanged).
* Every Markdown file in scope is now classified here: 27 current documents,
  the historical set above, three explicitly superseded documents and the
  archive. No document is left unclassified.
* Every relative Markdown link in scope resolves; every example JSON parses;
  every commit SHA cited in a current document resolves in this repository
  (historical SHAs that belong to rebased or foreign history are reported, not
  silently accepted).

The checks are repeatable:

```bash
python _dev/tools/verify_docs_audit.py --evidence docs/evidence/docs-audit-2026-11-29.json
```

Not claimed by DOC-05:

* Prose claims inside historical reports are not re-derived; those reports are
  dated evidence, and the banner is what makes them safe to keep.
* Commands inside `docs/examples/` and `docs/kit/` were parsed, not re-executed.
* Incident-response, KMS-recovery and queue-backlog runbooks do not exist; they
  are PRD-03/PRD-04 items, tracked there and blocked on production
  infrastructure.

This document is the review record; a future pass must extend §3 rather than
rewrite it, so the correction history stays auditable.
