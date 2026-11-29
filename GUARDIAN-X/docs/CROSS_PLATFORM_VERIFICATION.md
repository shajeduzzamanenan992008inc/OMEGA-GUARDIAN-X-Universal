# Cross-Platform Verification (Phase 7)

> **Status: historical snapshot.** This document records the state at its own
> commit (dated inside the text) and is kept unchanged for audit history. It is
> **not current status**, and its test counts, commits and capability claims
> must not be quoted as current. The current authority is
> [`docs/MASTER_COMPLETION_TRACKER.md`](MASTER_COMPLETION_TRACKER.md) and
> [`docs/MASTER_COMPLETION_REPORT.md`](MASTER_COMPLETION_REPORT.md); the
> classification is recorded in
> [`docs/DOCUMENTATION_INDEX.md`](DOCUMENTATION_INDEX.md) (DOC-05).

Date: 2026-11-24

## 1. Declared support

`pyproject.toml`: `requires-python = ">=3.11"`; classifiers list Python 3.11,
3.12 and 3.13; `Operating System :: OS Independent`.

## 2. Executed matrix

| OS | Python | Canonical suite | Drop-in suite | Status |
| --- | --- | --- | --- | --- |
| Windows (`win32`) | CPython 3.15.2 | **578 passed, 17 skipped** at HEAD `7135b6e` (2026-11-26) | **278 tests, OK (9 skipped)** | EXECUTED |
| Windows (`win32`) | CPython 3.15.2 | 465 passed, 15 skipped at HEAD `e7e7686` | 245 tests, OK (9 skipped) | EXECUTED (historical) |
| Linux | 3.11 / 3.12 / 3.13 | — | — | UNVERIFIED |
| macOS | 3.11 / 3.12 / 3.13 | — | — | UNVERIFIED |
| Windows | 3.11 / 3.12 / 3.13 | — | — | UNVERIFIED |

Python 3.15.2 is outside the declared classifier range. Passing on it is
evidence that the code runs on a newer interpreter, not proof for 3.11–3.13.

## 3. Skips (15 canonical, 9 drop-in)

All skips are platform gates, not failures:

- symlink and directory-symlink creation unavailable on Windows without
  privileges — 12 canonical, 9 drop-in;
- POSIX file-mode assertions unavailable on Windows — 2 canonical;
- Windows drive-relative path rejection covered by a separate test —
  1 canonical.

No test was weakened or removed to produce a pass. On Linux/macOS these are
expected to execute; that expectation is unverified here.

## 4. Platform-specific behaviour observed

- **Paths:** Git Bash `/tmp` is not visible to native Windows Python; temporary
  artifacts must be project-local or converted with `cygpath -w`.
- **Build:** a local `build/` directory shadows the `build` module; `pip wheel`
  is the working build path.
- **File modes/links:** security checks that depend on POSIX modes or symlinks
  are skipped on this host.
- **Encoding:** reports and logs are UTF-8; no encoding failure was observed.
- **Subprocess:** Git-dependent tests pass only where Git is installed.

## 5. Conclusion

Cross-platform support is **PARTIALLY VERIFIED**: Windows on one interpreter
version only. Linux and macOS remain UNVERIFIED until the hosted matrix runs.

## 6. Phase 0 re-verification (2026-11-26)

At HEAD `36e56c0` on Windows/CPython 3.15.2: canonical **465 passed, 15
skipped** and drop-in **258 tests, OK (9 skipped)**. The executed-platform
matrix above is unchanged: Linux, macOS and Python 3.11–3.13 remain
UNVERIFIED, and no hosted run exists for `36e56c0`.
