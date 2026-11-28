# Moving a project to a second machine (ID-12)

Implementation: `src/ogx/migration.py`, CLI `ogx migration …`,
harness `_dev/tools/verify_second_machine.py`.
Status: **IMPLEMENTED + TESTED offline (two simulated host bindings)**.
A run on a genuinely separate physical machine remains `BLOCKED_EXTERNAL`.

## 1. What problem this solves

A project directory can be copied to another computer, but three things must
not be believed blindly after the copy:

1. that the copy is still the **same project** (and not a fork or a corrupted
   tree),
2. that no **shareable configuration** was altered in transit,
3. that the destination machine is **allowed** to write to the project.

The migration manifest answers all three, and it answers them without carrying
anything that belongs to the old machine.

## 2. What the manifest contains

Schema id: `ogx.machine-manifest/1`.

| Field | Content |
| --- | --- |
| `project.project_id` | permanent UUID of the project (path-independent) |
| `project.identity_hash` | digest of the identity document |
| `project.project_name` | human-readable name |
| `source_host` | binding **kind** and host id only — never the raw hostname or user name |
| `runtime` | exporting Python version, OS, machine class and OGX version |
| `config[]` | sorted `{path, size, sha256}` for each shareable config file |
| `excluded_state[]` | the names deliberately left out, so the omission is auditable |
| `manifest_hash` | SHA-256 over the canonical (sorted-key, separator-normalised) body |

Limits: at most 500 config entries, 1 MiB per config file, 256 KiB manifest.

### Never exported

`host.json`, `kms-keys.json`, `credentials`, `secrets.json`, `.env`,
`.env.local`, `.netrc`, `.npmrc`, `.pypirc`, `id_rsa`, `id_ed25519`,
`registry.db`, `registry.sqlite`, `state.db`, `audit.jsonl`, and anything with
a `.key`, `.pem`, `.p12`, `.pfx`, `.jks`, `.keystore`, `.sqlite` or `.db`
suffix.

These are machine-local or secret-bearing by definition. The destination
regenerates or re-supplies them; nothing is copied, generated or printed here.

## 3. Workflow

```bash
# 1. On the source machine: describe the project.
ogx migration export /path/to/project --output migration.json

# 2. Copy the project directory to the destination machine (any tool: rsync,
#    zip, USB, git). Copy migration.json alongside it — but not inside it.

# 3. On the destination machine: verify without changing anything.
ogx migration verify /path/to/copied-project migration.json

# 4. If the report says the host is foreign, adopt it explicitly.
ogx migration import /path/to/copied-project migration.json --adopt-host --confirm
```

`verify` is strictly read-only. `import` performs exactly one possible write:
rebinding `host.json` to the new machine. It never overwrites configuration
files, and if adoption fails the previous `host.json` bytes are restored.

## 4. Guarantees and refusals

| Condition | Behaviour |
| --- | --- |
| Project id or identity digest differs | `project_identity_mismatch` — the copy is not this project |
| A listed file is missing, a symlink, or changed size/digest | `missing_config` / `config_mismatch` |
| Manifest path is absolute, drive-qualified, uses `\`, `~` or `..` | `invalid_path` |
| Manifest is not a regular file, or is a symlink | `unsafe_path` |
| Manifest exceeds 256 KiB | `manifest_too_large` |
| Manifest is not a JSON object, has unknown/missing keys, duplicate paths, bad UUID or bad digest syntax | `invalid_manifest` |
| `manifest_hash` does not match the body | `digest_mismatch` |
| Schema id is not `ogx.machine-manifest/1` | `unsupported_schema` |
| Import called without `confirm` | `confirmation_required` |
| Adoption did not produce a usable binding | `host_adoption_failed` (and the old `host.json` is restored) |

A different Python or OGX version is **not** refused: it is reported in
`runtime.compatible` / `warnings` so an operator decides. Silently treating a
different runtime as equivalent would be worse than warning.

## 5. Host adoption is explicit by design

Before adoption the destination reports its host state as
`foreign_or_renamed` with `write_access: false`. That is the point: a copied
project is read-only until a human says "this machine now owns it". Automatic
adoption would let any copy of a directory silently become a writable
authority over the project.

## 6. Verifying the mechanism without a second computer

```bash
python _dev/tools/verify_second_machine.py --project <initialised project> --json
```

The harness runs five steps and exits non-zero if any fails:

1. **export** — build and validate a manifest under synthetic binding A;
2. **copy** — copy the project to a separate destination root;
3. **verify** — digests match, destination host is `foreign_or_renamed` and
   `read_only`;
4. **adopt** — explicit adoption under synthetic binding B reports `verified`
   and `write_access: true`;
5. **identity** — project id and identity hash are unchanged, i.e. the move did
   not fork the project.

**This is a simulation, not a second-machine verification.** It uses two
synthetic bindings inside one process on one host. It proves the code paths,
the digest and identity checks, and the refusal/adoption logic — nothing about
cross-OS filesystem semantics or a real hardware change. That remains
`BLOCKED_EXTERNAL` until a real second machine is available; the exact
procedure to run there is steps 1–4 above.

## 7. Test evidence

```bash
python -m pytest tests/test_migration_manifest.py -q
# 13 passed, 1 skipped  (skip: cannot create symlinks on this Windows host)
```

Covered: manifest build/validate/round-trip, digest tamper, size tamper,
absolute and traversal paths, backslash and `~` paths, duplicate entries,
unknown schema, non-object manifest, oversized manifest, missing/garbage file,
wrong project identity, config digest mismatch, runtime warning path,
confirmation requirement, read-only `verify`, explicit adoption, and the CLI
`export`/`verify`/guarded `import` commands.

## 8. Known limits

* Cross-OS line-ending and permission-bit fidelity is not asserted by the
  manifest; only content digests are.
* Bindings are only ever simulated here; no real second host was contacted.
* The manifest is metadata, not a transport: it does not move bytes, and it does
  not verify the copy tool itself.
