#!/usr/bin/env python3
"""DOC-05 documentation audit: banners, index coverage, links, examples, SHAs.

The audit is mechanical and repeatable so a later pass can re-run it instead of
trusting prose. It answers five questions about the Markdown tree:

1. Does every historical/superseded document say so in its first lines, so a
   reader cannot mistake it for current truth?
2. Is every Markdown file named in ``docs/DOCUMENTATION_INDEX.md``?
3. Does every relative Markdown link resolve to a file that exists?
4. Does every example JSON/YAML file under ``docs/`` parse?
5. Does every commit SHA cited in the documentation exist in this repository?

Checks 1, 2, 3 and 4 are hard failures. Check 5 is a warning by default (a
historical report may cite a commit from a rebased or foreign history) and a
failure for documents classified as current, where a dead SHA is a real defect.

Usage:
    python _dev/tools/verify_docs_audit.py [--evidence PATH] [--quiet]

Exit code 0 means every hard check passed.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS = REPO_ROOT / "docs"
INDEX = DOCS / "DOCUMENTATION_INDEX.md"

# An explicit status line, not the bare word "historical" (which also appears in
# sentences such as "historical results were not trusted").
BANNER_PATTERNS = (
    r"status:\s*\**\s*(historical|superseded|archive|proposal)",
    r"\*\*historical snapshot",
    r"\*\*superseded",
    r"not current (status|truth)",
    r"superseded by",
)
BANNER_SCAN_LINES = 15
SKIP_DIRS = ("kit", "examples", "archive")
CURRENT_ROOT_DOCS = {
    "README.md",
    "README-Guardian-X.md",
    "README.bn.md",
    "SECURITY.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "CODE_OF_CONDUCT.md",
}

LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")


def markdown_files() -> list[Path]:
    """DOC-05 scope: root Markdown plus the ``docs/`` tree (not ``archive/``)."""
    files = [p for p in sorted(REPO_ROOT.glob("*.md"))]
    for path in sorted(DOCS.rglob("*.md")):
        if "archive" in path.relative_to(DOCS).parts:
            continue
        files.append(path)
    return files


def rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def current_docs(index_text: str) -> set[str]:
    """Documents listed in the index's authoritative "Current" table."""
    start = index_text.find("### Current")
    if start < 0:
        return set()
    end = index_text.find("\n### ", start + 1)
    section = index_text[start : end if end > 0 else len(index_text)]
    names: set[str] = set()
    for line in section.splitlines():
        if not line.startswith("|"):
            continue
        first = line.strip().strip("|").split("|")[0]
        for token in re.findall(r"`([^`]+)`", first):
            if token.endswith(".md"):
                names.add(token)
    names.update(CURRENT_ROOT_DOCS)
    return names


def has_banner(text: str) -> bool:
    head = "\n".join(text.splitlines()[:BANNER_SCAN_LINES]).lower()
    return any(re.search(pattern, head) for pattern in BANNER_PATTERNS)


def check_banners(files: list[Path], current: set[str]) -> list[str]:
    problems = []
    for path in files:
        if path.suffix != ".md":
            continue
        in_docs = DOCS in path.parents or path.parent == DOCS
        if not in_docs:
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(DOCS).parts):
            continue
        name = rel(path)
        basename = path.name
        if name in current or basename in current:
            continue
        if name == "docs/DOCUMENTATION_INDEX.md":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if not has_banner(text):
            problems.append(name)
    return problems


def check_index(files: list[Path], index_text: str) -> list[str]:
    problems = []
    globs = [token for token in re.findall(r"`([^`\n]*\*[^`\n]*)`", index_text) if " " not in token]
    for path in files:
        name = rel(path)
        basename = path.name
        if name == "docs/DOCUMENTATION_INDEX.md":
            continue
        if name in index_text or basename in index_text:
            continue
        if any(fnmatch.fnmatch(name, pattern) for pattern in globs):
            continue
        problems.append(name)
    return problems


def check_links(files: list[Path]) -> list[str]:
    problems = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for target in LINK_RE.findall(text):
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            clean = target.split("#", 1)[0]
            if not clean or clean in {"target", "path", "url", "link", "file"}:
                continue
            resolved = (path.parent / clean).resolve()
            if not resolved.exists():
                problems.append(f"{rel(path)} -> {target}")
    return problems


def check_examples() -> list[str]:
    problems = []
    for path in sorted(DOCS.rglob("*.json")):
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - the audit reports any failure
            problems.append(f"{rel(path)}: {exc}")
    try:
        import yaml  # type: ignore
    except Exception:  # noqa: BLE001 - PyYAML is optional
        yaml = None
    if yaml is not None:
        for path in sorted(DOCS.rglob("*.yml")) + sorted(DOCS.rglob("*.yaml")):
            try:
                yaml.safe_load(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{rel(path)}: {exc}")
    return problems


def git_known_commits(shas: set[str]) -> set[str]:
    """Ask git which of these objects are commits in this repository."""
    if not shas:
        return set()
    payload = "".join(f"{sha}^{{commit}}\n" for sha in sorted(shas))
    proc = subprocess.run(
        ["git", "cat-file", "--batch-check"],
        input=payload,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    known: set[str] = set()
    requested = sorted(shas)
    for line, sha in zip(proc.stdout.splitlines(), requested):
        if " missing" in line:
            continue
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "commit":
            known.add(sha)
    return known


COMMIT_CONTEXT = re.compile(r"commit|HEAD|merged|merge of|revision", re.IGNORECASE)
NON_COMMIT_CONTEXT = re.compile(r"sha-?256|digest|fingerprint|checksum|hash of", re.IGNORECASE)


def cited_shas(files: list[Path]) -> dict[str, set[str]]:
    """Commit-like hashes: a line about a commit, not a content digest or key id."""
    found: dict[str, set[str]] = {}
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        shas: set[str] = set()
        for line in text.splitlines():
            if not COMMIT_CONTEXT.search(line) or NON_COMMIT_CONTEXT.search(line):
                continue
            for match in SHA_RE.finditer(line):
                token = match.group(0)
                if token.isdigit():
                    continue
                # ``actions/checkout@<sha>`` pins live in the action's repository,
                # and a ``<digest>…`` prefix is a truncated content hash.
                if match.start() and line[match.start() - 1] == "@":
                    continue
                if line[match.end() : match.end() + 1] in {"…"} or line.startswith("...", match.end()):
                    continue
                shas.add(token)
        if shas:
            found[rel(path)] = shas
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--evidence", help="write the audit result as JSON to this path")
    parser.add_argument("--quiet", action="store_true", help="print only the summary")
    args = parser.parse_args(argv)

    files = markdown_files()
    index_text = INDEX.read_text(encoding="utf-8") if INDEX.exists() else ""
    current = current_docs(index_text)

    missing_banners = check_banners(files, current)
    unindexed = check_index(files, index_text)
    broken_links = check_links(files)
    bad_examples = check_examples()

    shas_by_doc = cited_shas(files)
    everything = set().union(*shas_by_doc.values()) if shas_by_doc else set()
    known = git_known_commits(everything)
    unknown_current: dict[str, list[str]] = {}
    unknown_historical: dict[str, list[str]] = {}
    for doc, shas in shas_by_doc.items():
        missing = sorted(shas - known)
        if not missing:
            continue
        bucket = unknown_current if (doc in current or Path(doc).name in current) else unknown_historical
        bucket[doc] = missing

    hard_failed = bool(missing_banners or unindexed or broken_links or bad_examples or unknown_current)
    result = {
        "tool": "verify_docs_audit.py",
        "repository": "OMEGA-GUARDIAN-X-Universal",
        "markdown_files": len(files),
        "current_documents": len(current),
        "checks": {
            "historical_documents_without_banner": missing_banners,
            "documents_missing_from_index": unindexed,
            "broken_relative_links": broken_links,
            "unparsable_examples": bad_examples,
            "unresolved_shas_in_current_documents": unknown_current,
            "unresolved_shas_in_historical_documents": unknown_historical,
        },
        "sha_counts": {"cited_unique": len(everything), "resolved": len(known)},
        "ok": not hard_failed,
    }

    if args.evidence:
        out = Path(args.evidence)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

    if not args.quiet:
        print(f"markdown files: {len(files)}  current: {len(current)}")
        for key in (
            "historical_documents_without_banner",
            "documents_missing_from_index",
            "broken_relative_links",
            "unparsable_examples",
            "unresolved_shas_in_current_documents",
        ):
            values = result["checks"][key]
            print(f"{key}: {len(values)}")
            for value in values:
                print(f"  - {value}")
        historical_shas = result["checks"]["unresolved_shas_in_historical_documents"]
        print(f"unresolved_shas_in_historical_documents: {sum(len(v) for v in historical_shas.values())} (warning)")
        print(f"cited SHAs: {len(everything)} unique, {len(known)} resolve")
    print("OK: documentation audit passed" if result["ok"] else "FAILED: documentation audit found defects")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
