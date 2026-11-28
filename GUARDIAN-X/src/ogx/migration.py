"""Portable machine-to-machine migration manifests.

A migration manifest records only machine-independent facts: the permanent
project identity, a digest of each shareable project configuration file, the
runtime shape the project was exported from, and the source host binding *kind*
(never the raw hostname or user).  Machine-local state such as ``host.json``,
keyrings and credentials is explicitly excluded.

Import is deliberately conservative:

* the manifest digest must verify;
* every listed path must be relative, inside the project, and free of
  traversal or symlinks;
* every listed file must still hash to the recorded digest;
* the destination project id must equal the exported project id;
* the destination host binding is reported as foreign/missing until an explicit
  ``adopt_host=True`` rebinds ``host.json`` for the new machine.

No secrets are copied, generated or printed.  The module is stdlib-only.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID

from . import __version__
from .pap.host_identity import (
    host_identity_path,
    load_host_identity,
    machine_binding,
    verify_host_identity,
)
from .pap.identity import ProjectIdentity, read_identity

MANIFEST_SCHEMA = "ogx.machine-manifest/1"
MAX_MANIFEST_BYTES = 262_144
MAX_CONFIG_ENTRIES = 500
MAX_CONFIG_FILE_BYTES = 1_048_576

# Machine-local or secret-bearing files that must never be exported.
EXCLUDED_NAMES = frozenset(
    {
        "host.json",
        "kms-keys.json",
        "id_rsa",
        "id_ed25519",
        "credentials",
        "secrets.json",
        ".env",
        ".env.local",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "registry.db",
        "registry.sqlite",
        "state.db",
        "audit.jsonl",
    }
)
EXCLUDED_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".jks", ".keystore", ".sqlite", ".db")


class MigrationError(RuntimeError):
    """The migration manifest or destination cannot be used safely."""

    def __init__(self, message: str, *, code: str = "migration_error") -> None:
        super().__init__(message)
        self.code = code


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _hash_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _is_excluded(name: str) -> bool:
    lowered = name.lower()
    return lowered in EXCLUDED_NAMES or lowered.endswith(EXCLUDED_SUFFIXES)


def _safe_relative(path: str) -> str:
    if not isinstance(path, str) or not path or "\x00" in path:
        raise MigrationError("Manifest path must be a non-empty string.", code="invalid_path")
    if "\\" in path:
        raise MigrationError("Manifest paths must use forward slashes.", code="invalid_path")
    pure = PurePosixPath(path)
    if pure.is_absolute() or pure.drive or ".." in pure.parts or pure.parts[0].startswith("~"):
        raise MigrationError(f"Manifest path escapes the project: {path!r}", code="invalid_path")
    return path


def _require_real_directory(path: Path | str, message: str) -> Path:
    """Resolve ``path`` and refuse symlinked workspaces.

    ``resolve()`` follows symlinks, so the symlink check has to happen on the
    unresolved path; otherwise a link to a real directory silently passes.
    """

    candidate = Path(path).expanduser()
    if candidate.is_symlink():
        raise MigrationError(message, code="invalid_project")
    resolved = candidate.resolve(strict=True)
    if not resolved.is_dir() or resolved.is_symlink():
        raise MigrationError(message, code="invalid_project")
    return resolved


def _config_entries(project_root: Path) -> list[dict[str, Any]]:
    base = project_root / ".guardian-x"
    entries: list[dict[str, Any]] = []
    if not base.is_dir() or base.is_symlink():
        return entries
    for child in sorted(base.iterdir(), key=lambda item: item.name):
        if len(entries) >= MAX_CONFIG_ENTRIES:
            break
        if child.is_symlink() or not child.is_file():
            continue
        if _is_excluded(child.name):
            continue
        try:
            size = child.stat().st_size
        except OSError:
            continue
        if size > MAX_CONFIG_FILE_BYTES:
            continue
        relative = f".guardian-x/{child.name}"
        entries.append(
            {
                "path": relative,
                "sha256": _hash_file(child),
                "size": size,
            }
        )
    return entries


def _manifest_digest(manifest: dict[str, Any]) -> str:
    body = {key: value for key, value in manifest.items() if key != "manifest_hash"}
    return _hash_bytes(_canonical(body))


def build_manifest(project_root: Path | str, *, state_root: Path | str | None = None) -> dict[str, Any]:
    """Build a deterministic manifest for ``project_root``.

    The project must already have a valid ``.guardian-x/identity.json``.
    """

    root = _require_real_directory(project_root, "Project root must be a real directory.")
    identity: ProjectIdentity = read_identity(root)
    host = load_host_identity(state_root)
    manifest: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA,
        "created_at": _utc_now(),
        "project": {
            "project_id": str(identity.project_id),
            "identity_hash": identity.identity_hash,
            "project_name": identity.project_name,
        },
        "source_host": {
            "host_id": host.host_id if host else None,
            "binding_kind": host.binding_kind if host else "unknown",
        },
        "runtime": {
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "implementation": platform.python_implementation(),
            "system": platform.system() or "",
            "machine": platform.machine() or "",
            "ogx_version": __version__,
        },
        "config": _config_entries(root),
        "excluded_state": sorted(EXCLUDED_NAMES),
        "manifest_hash": "",
    }
    manifest["manifest_hash"] = _manifest_digest(manifest)
    return manifest


def write_manifest(manifest: dict[str, Any], destination: Path | str) -> Path:
    """Atomically write a validated manifest with owner-only permissions."""

    validate_manifest(manifest)
    target = Path(destination).expanduser().absolute()
    if target.exists() and target.is_symlink():
        raise MigrationError("Refusing to overwrite a symlinked manifest path.", code="unsafe_path")
    target.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(data, encoding="utf-8")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, target)
    return target


def load_manifest(source: Path | str) -> dict[str, Any]:
    """Read a manifest from disk with size and schema bounds."""

    path = Path(source).expanduser().resolve(strict=True)
    if path.is_symlink() or not path.is_file():
        raise MigrationError("Manifest must be a regular file.", code="unsafe_path")
    if path.stat().st_size > MAX_MANIFEST_BYTES:
        raise MigrationError("Manifest exceeds the size limit.", code="manifest_too_large")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MigrationError(f"Manifest is not valid JSON: {exc}", code="invalid_manifest") from exc
    if not isinstance(data, dict):
        raise MigrationError("Manifest must be a JSON object.", code="invalid_manifest")
    validate_manifest(data)
    return data


def validate_manifest(manifest: dict[str, Any]) -> None:
    """Validate types, bounds, path safety and the manifest digest."""

    if not isinstance(manifest, dict):
        raise MigrationError("Manifest must be a JSON object.", code="invalid_manifest")
    if manifest.get("schema_version") != MANIFEST_SCHEMA:
        raise MigrationError(
            f"Unsupported manifest schema: {manifest.get('schema_version')!r}",
            code="unsupported_schema",
        )
    project = manifest.get("project")
    if not isinstance(project, dict):
        raise MigrationError("Manifest project block is missing.", code="invalid_manifest")
    try:
        UUID(str(project.get("project_id")))
    except (TypeError, ValueError) as exc:
        raise MigrationError("Manifest project_id is not a UUID.", code="invalid_manifest") from exc
    identity_hash = project.get("identity_hash")
    if not isinstance(identity_hash, str) or not identity_hash.startswith("sha256:"):
        raise MigrationError("Manifest identity_hash is invalid.", code="invalid_manifest")
    if not isinstance(project.get("project_name"), str):
        raise MigrationError("Manifest project_name is invalid.", code="invalid_manifest")

    source_host = manifest.get("source_host")
    if not isinstance(source_host, dict):
        raise MigrationError("Manifest source_host block is missing.", code="invalid_manifest")
    if source_host.get("host_id") is not None:
        try:
            UUID(str(source_host["host_id"]))
        except (TypeError, ValueError) as exc:
            raise MigrationError("Manifest source host_id is invalid.", code="invalid_manifest") from exc

    runtime = manifest.get("runtime")
    if not isinstance(runtime, dict) or not isinstance(runtime.get("python"), str):
        raise MigrationError("Manifest runtime block is invalid.", code="invalid_manifest")

    config = manifest.get("config")
    if not isinstance(config, list) or len(config) > MAX_CONFIG_ENTRIES:
        raise MigrationError("Manifest config list is invalid or too large.", code="invalid_manifest")
    seen: set[str] = set()
    for entry in config:
        if not isinstance(entry, dict):
            raise MigrationError("Manifest config entry is invalid.", code="invalid_manifest")
        path = _safe_relative(entry.get("path"))
        if path in seen:
            raise MigrationError(f"Duplicate manifest path: {path}", code="invalid_manifest")
        seen.add(path)
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not digest.startswith("sha256:") or len(digest) != 71:
            raise MigrationError(f"Manifest digest is invalid for {path}.", code="invalid_manifest")
        if not isinstance(entry.get("size"), int) or entry["size"] < 0:
            raise MigrationError(f"Manifest size is invalid for {path}.", code="invalid_manifest")

    if not isinstance(manifest.get("excluded_state"), list):
        raise MigrationError("Manifest excluded_state must be a list.", code="invalid_manifest")
    digest = manifest.get("manifest_hash")
    if not isinstance(digest, str) or digest != _manifest_digest(manifest):
        raise MigrationError("Manifest digest does not match its contents.", code="digest_mismatch")


def _verify_project(manifest: dict[str, Any], workspace: Path, *, adopt_host: bool = False,
                    state_root: Path | str | None = None,
                    binding: dict[str, str] | None = None) -> dict[str, Any]:
    identity: ProjectIdentity = read_identity(workspace)
    expected = manifest["project"]
    project_match = (
        str(identity.project_id) == expected["project_id"]
        and identity.identity_hash == expected["identity_hash"]
    )
    if not project_match:
        raise MigrationError(
            "Destination project identity does not match the manifest.",
            code="project_identity_mismatch",
        )

    verified: list[dict[str, Any]] = []
    for entry in manifest["config"]:
        target = workspace / entry["path"]
        if target.is_symlink() or not target.is_file():
            raise MigrationError(
                f"Manifest file is missing or unsafe: {entry['path']}", code="missing_config"
            )
        if target.stat().st_size != entry["size"]:
            raise MigrationError(
                f"Manifest file size changed: {entry['path']}", code="config_mismatch"
            )
        if _hash_file(target) != entry["sha256"]:
            raise MigrationError(
                f"Manifest file digest changed: {entry['path']}", code="config_mismatch"
            )
        verified.append({"path": entry["path"], "sha256": entry["sha256"]})

    current = {
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "system": platform.system() or "",
        "machine": platform.machine() or "",
        "ogx_version": __version__,
    }
    runtime_compatible = current["python"] == manifest["runtime"]["python"]
    warnings: list[str] = []
    if not runtime_compatible:
        warnings.append(
            f"Exported Python {manifest['runtime']['python']} differs from {current['python']}."
        )
    if manifest["runtime"].get("ogx_version") != current["ogx_version"]:
        warnings.append(
            f"Exported OGX {manifest['runtime'].get('ogx_version')} differs from {current['ogx_version']}."
        )

    before = verify_host_identity(state_root=state_root, binding=binding)
    host_action = "none"
    if before["state"] in {"verified", "weak"}:
        host_action = "unchanged"
    elif adopt_host:
        previous = None
        path = host_identity_path(state_root)
        if path.exists():
            previous = path.read_bytes()
        try:
            from .pap.host_identity import adopt_host_identity

            adopt_host_identity(state_root, confirm=True, binding=binding)
            after = verify_host_identity(state_root=state_root, binding=binding)
            if after["state"] not in {"verified", "weak"}:
                raise MigrationError(
                    "Host identity adoption did not produce a usable binding.",
                    code="host_adoption_failed",
                )
            host_action = "adopted"
        except Exception:
            # Restore the previous host.json so a failed adoption is not a
            # half-applied migration.
            if previous is not None:
                path.write_bytes(previous)
            raise
    else:
        host_action = "required"

    return {
        "project": {
            "project_id": str(identity.project_id),
            "identity_hash": identity.identity_hash,
            "match": True,
        },
        "config_verified": verified,
        "runtime": {
            "exported": manifest["runtime"],
            "current": current,
            "compatible": runtime_compatible,
        },
        "host": {
            "state_before": before["state"],
            "access_before": before.get("access"),
            "action": host_action,
            "write_access": before["state"] in {"verified", "weak"} or host_action == "adopted",
        },
        "warnings": warnings,
    }


def verify_manifest(
    manifest: dict[str, Any],
    workspace: Path | str,
    *,
    state_root: Path | str | None = None,
    binding: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Verify a manifest against a destination without changing any state."""

    validate_manifest(manifest)
    root = _require_real_directory(workspace, "Workspace must be a real directory.")
    report = _verify_project(manifest, root, state_root=state_root, binding=binding)
    return {"ok": True, **report}


def import_manifest(
    manifest: dict[str, Any],
    workspace: Path | str,
    *,
    state_root: Path | str | None = None,
    binding: dict[str, str] | None = None,
    adopt_host: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Validate and apply a migration into ``workspace``.

    Configuration is never overwritten; this verifies the copied tree and
    optionally adopts the destination host identity.  ``confirm`` is required
    because adoption mutates ``host.json``.
    """

    if not confirm:
        raise MigrationError(
            "Importing a migration requires explicit confirmation.", code="confirmation_required"
        )
    validate_manifest(manifest)
    root = _require_real_directory(workspace, "Workspace must be a real directory.")
    report = _verify_project(
        manifest,
        root,
        adopt_host=adopt_host,
        state_root=state_root,
        binding=binding,
    )
    return {
        "ok": True,
        "imported": True,
        "manifest_hash": manifest["manifest_hash"],
        **report,
    }


def current_binding() -> dict[str, str]:
    """Expose the current machine binding for harnesses; never persist it."""

    return machine_binding()


__all__ = [
    "EXCLUDED_NAMES",
    "MANIFEST_SCHEMA",
    "MigrationError",
    "build_manifest",
    "current_binding",
    "import_manifest",
    "load_manifest",
    "validate_manifest",
    "verify_manifest",
    "write_manifest",
]
