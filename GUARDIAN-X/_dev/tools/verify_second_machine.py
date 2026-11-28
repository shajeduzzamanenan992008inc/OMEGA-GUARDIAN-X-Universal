#!/usr/bin/env python3
"""Repeatable second-machine migration harness.

This simulates two distinct machine bindings without needing a second computer:

1. Build a migration manifest for the source project on binding A.
2. Copy the project to a separate destination root.
3. Verify the copied identity and configuration digests are unchanged.
4. Confirm the destination host is reported foreign/read-only under binding B.
5. Adopt binding B explicitly and confirm the destination becomes writable.

The harness never writes to the source project and never persists raw hostnames
or user names.  Exit codes: 0 success, 2 harness precondition failure.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ogx.migration import (  # noqa: E402
    build_manifest,
    import_manifest,
    validate_manifest,
    verify_manifest,
)
from ogx.pap.host_identity import (  # noqa: E402
    create_host_identity,
    load_host_identity,
    verify_host_identity,
)


def _binding(seed: str, *, system: str, machine: str) -> dict[str, str]:
    return {
        "kind": "hostname+user",
        "binding_hash": "sha256:" + seed * 64,
        "system": system,
        "machine": machine,
        "node": f"harness-{seed}",
        "user": f"user-{seed}",
    }


SOURCE_BINDING = _binding("a", system="Linux", machine="x86_64")
TARGET_BINDING = _binding("b", system="Windows", machine="AMD64")


def run(project: Path, workdir: Path) -> dict:
    steps: list[dict] = []
    source_state = workdir / "state-source"
    target_state = workdir / "state-target"
    create_host_identity(source_state, confirm=True, binding=SOURCE_BINDING)
    create_host_identity(target_state, confirm=True, binding=SOURCE_BINDING)

    manifest = build_manifest(project, state_root=source_state)
    validate_manifest(manifest)
    steps.append({
        "step": "export",
        "ok": True,
        "manifest_hash": manifest["manifest_hash"],
        "config_files": len(manifest["config"]),
    })

    destination = workdir / "destination"
    shutil.copytree(project, destination)
    steps.append({"step": "copy", "ok": True, "destination": str(destination)})

    verified = verify_manifest(manifest, destination, state_root=target_state,
                              binding=TARGET_BINDING)
    steps.append({
        "step": "verify",
        "ok": verified["project"]["match"],
        "config_verified": len(verified["config_verified"]),
        "host_state": verified["host"]["state_before"],
        "write_access": verified["host"]["write_access"],
    })

    foreign = verify_host_identity(state_root=target_state, binding=TARGET_BINDING)
    if foreign["state"] != "foreign_or_renamed" or foreign["access"] != "read_only":
        raise RuntimeError("destination host was not reported foreign/read-only")

    imported = import_manifest(
        manifest,
        destination,
        state_root=target_state,
        binding=TARGET_BINDING,
        adopt_host=True,
        confirm=True,
    )
    adopted_host = load_host_identity(target_state)
    if adopted_host is None or adopted_host.binding_hash != TARGET_BINDING["binding_hash"]:
        raise RuntimeError("destination host was not adopted")
    steps.append({
        "step": "adopt",
        "ok": imported["host"]["action"] == "adopted",
        "host_state": verify_host_identity(state_root=target_state,
                                           binding=TARGET_BINDING)["state"],
        "write_access": imported["host"]["write_access"],
    })

    project_identity = json.loads(
        (destination / ".guardian-x" / "identity.json").read_text(encoding="utf-8")
    )
    source_identity = json.loads(
        (project / ".guardian-x" / "identity.json").read_text(encoding="utf-8")
    )
    stable = (
        project_identity["project_id"] == source_identity["project_id"]
        and project_identity["identity_hash"] == source_identity["identity_hash"]
    )
    steps.append({"step": "identity", "ok": stable, "path_independent": stable})
    return {"ok": all(step["ok"] for step in steps), "steps": steps}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, help="Source project with .guardian-x/identity.json")
    parser.add_argument("--workdir", help="Reusable empty work directory (default: temporary)")
    parser.add_argument("--json", action="store_true", help="Emit a JSON report")
    args = parser.parse_args(argv)

    project = Path(args.project).expanduser().resolve(strict=True)
    if not (project / ".guardian-x" / "identity.json").exists():
        print(f"No project identity at {project}", file=sys.stderr)
        return 2

    temporary = None
    try:
        if args.workdir:
            workdir = Path(args.workdir).expanduser().resolve(strict=True)
            if any(workdir.iterdir()):
                print("--workdir must be empty", file=sys.stderr)
                return 2
        else:
            temporary = tempfile.TemporaryDirectory(prefix="ogx-second-machine-")
            workdir = Path(temporary.name)
        report = run(project, workdir)
    finally:
        if temporary is not None:
            temporary.cleanup()

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for step in report["steps"]:
            print(f"{'OK' if step['ok'] else 'FAIL'}  {step['step']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
