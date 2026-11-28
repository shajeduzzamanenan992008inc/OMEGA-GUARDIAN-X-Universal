# Signed host attestation: design and threat model (ID-14)

**Status:** mechanism implemented and tested offline
(`src/ogx/enterprise/attestation.py`, `tests/test_attestation.py`); the trust
root, key custody and organization-wide acceptance policy are **owner
decisions that are not ratified** (D2, EXT-14). No production key exists, no
attestation is published, and no external verifier has been configured.

**Reviewed:** 2026-11-28

## 1. Purpose

A file hash proves integrity against accidental corruption. It does not prove
who produced the file, on which machine, or whether the listed files are the
complete set the producer intended. An attestation binds:

* **project identity** — a stable project id and an aggregate digest of the
  measured files;
* **host identity** — the host id and the privacy-preserving machine binding
  hash already stored in `host.json`;
* **runtime context** — Python version/implementation, OS and architecture
  (coarse facts only, no serial numbers, MAC addresses or usernames);
* **time and freshness** — issue time, expiry, unique nonce;
* **integrity measurements** — sorted relative path plus SHA-256 for each file;
* **authenticity** — an Ed25519 signature over the canonical JSON body.

## 2. Format

```json
{
  "schema": "ogx-host-attestation/1",
  "attestation_id": "att_<hex>",
  "nonce": "<base64url>",
  "issued_at": "2026-11-28T09:00:00+00:00",
  "expires_at": "2026-11-28T09:15:00+00:00",
  "project": {"id": "...", "root_digest": "sha256:..."},
  "host": {"host_id": "...", "binding_hash": "sha256:...", "binding_kind": "...",
            "platform": {"system": "Windows", "machine": "AMD64"}},
  "runtime": {"python": "3.15.2", "implementation": "CPython", ...},
  "measurements": {"algorithm": "sha256", "count": 2,
                    "files": [{"path": "a.txt", "sha256": "..."}],
                    "aggregate": "sha256:..."},
  "issuer": {"key_id": "ak_...", "algorithm": "ed25519"},
  "signature": {"algorithm": "ed25519", "key_id": "ak_...", "value": "<base64url>"}
}
```

The signed bytes are `canonical_json(body_without_signature)`: sorted keys, no
whitespace, UTF-8, `NaN` rejected. `issuer.key_id` is signed and must equal
`signature.key_id`, so a verifier cannot be tricked into checking a different
key than the one the document names.

## 3. Keys and trust policy

* Keys live outside the project tree, in `OGX_HOME/enterprise/attestation-keys`
  as 0600 PKCS#8 PEM files plus an index that stores only public keys.
* `rotate` marks the previous key `retired`: it still verifies old
  attestations but signs nothing new. `revoke` stops verification immediately.
* Trust is **explicit input** to `verify_attestation` — a keyring or a public
  trust file (`attestation-trust-export`). Keys named inside a document are
  never used, and the trust store refuses entries containing private material.
* Owner decisions still open: who may issue keys, whether a central directory
  or transparency log is required, how keys are escrowed, and which hosts are
  trusted for which projects. The code refuses to guess any of them.

## 4. Threats and controls

| ID | Threat | Control | Residual risk |
| --- | --- | --- | --- |
| A1 | Attacker edits a measured file after issuance | every digest is verified against `project_root`; aggregate must equal the project digest | a verifier that sets `verify_measurements=False` deliberately skips this |
| A2 | Attacker edits the attestation (project, host, expiry, digests) | Ed25519 signature over canonical bytes | a compromised signing key can sign anything (A8) |
| A3 | Attacker substitutes another key or `kid` | signature key must exist in the caller's explicit trust store; issuer and signature ids must agree | no revocation feed beyond the supplied policy |
| A4 | Replay of a valid attestation | unique nonce consumed once; expiry and maximum-age checks | in-memory replay cache is per process; durable/shared nonce storage is external |
| A5 | Measurement path escapes the project (traversal, absolute path, symlink) | `resolve(strict=True)`, `relative_to(root)`, symlink refusal, regular-file check | TOCTOU between hashing and later use remains (A9) |
| A6 | Enormous files/attestations exhaust memory | 64 MiB per file, 10,000 files, 8 MiB document, streaming hashes | hashing 10,000 large files is still expensive by design |
| A7 | Private key theft from the workstation | 0600 files, no key material in reports or `describe`, revocation support | same-user malware can read the key; hardware custody is an owner decision |
| A8 | Malicious host signs false measurements | none in scope: the signer is the authority for its own files | trust policy must restrict which key may speak for which project/host |
| A9 | Attacker changes files between measurement and use | attestation is point-in-time; consumers must re-verify before acting | no continuous monitoring |
| A10 | Old key stays trusted after compromise | explicit `revoke`, plus `revoked_keys` policy input during verification | verifiers must distribute the revocation decision |

## 5. What is deliberately not claimed

* Not a hardware root of trust, TPM quote, Secure Boot measurement or remote
  attestation protocol.
* Not a transparency log; there is no public append-only record of issued
  attestations.
* Not proof that the measured file set is complete: it proves the listed files
  at that moment. Completeness requires a signed manifest that the attestation
  references, which is a future integration, not a current claim.
* Not machine authentication for the network: it is a signed local statement,
  not a TLS client credential.

## 6. Verification procedure

```bash
# On the issuing host
ogx enterprise attestation-key-init
ogx enterprise attestation-trust-export --out trust.json
ogx enterprise attestation-create --root . --project-id <id> \
    --files README.md,pyproject.toml --out attestation.json

# On the verifier
ogx enterprise attestation-verify --file attestation.json --root <copy> \
    --project-id <id> --trusted-keys trust.json \
    --replay-cache "$OGX_HOME/enterprise/replay.json"
```

Success prints a bounded report (`valid`, ids, digest, file count). Failures
return a non-zero exit with a specific reason: expired, future, wrong project,
wrong host, untrusted key, revoked key, changed file, traversal, malformed and
replayed are all distinct.

`tests/test_attestation.py` covers creation, tampering of every signed field,
file mutation after issuance, wrong/revoked keys, rotation, expiry/future/max
age, project/host mismatch, replay, traversal/symlink/missing paths, trust
export, canonical JSON and the CLI round-trip.

## 7. Integration boundary

Local Host and GitHub Host can carry the attestation document as project
metadata and verify it with the same function. They must treat a missing or
unverifiable attestation as "not attested", never as "verified". The current
HTTP API does not expose an attestation endpoint; adding one requires the owner
to choose the trust policy first, so the mechanism is exposed through the CLI
and library only.
