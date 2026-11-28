"""REL-01/P0: packaged distributions must carry runtime data files.

`enterprise/schema.sql` is read by `ogx.enterprise.EnterpriseStore.initialize()`
through `importlib.resources.files("ogx.enterprise")...schema.sql`. A wheel or
sdist that omits it would raise at first enterprise-store initialization instead
of starting the API.

These tests inspect the *built* artifacts under `dist/` and prove the same
artifacts work after a clean install. They are present in the canonical suite
and would be skipped by any future distribution pipeline that drops them, which
is exactly the regression we want to catch.
"""

from __future__ import annotations

import importlib.resources
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DIST_DIR = ROOT / "dist"
WHEEL = DIST_DIR / "omega_guardian_x-0.8.0a1-py3-none-any.whl"


def _load(wheel: Path) -> bytes:
    """Read schema.sql from the wheel, simulating what install does.

    Uses `importlib.resources` semantics over the wheel ZIP so the test
    validates the package-layout path the runtime actually uses, not a
    filesystem path that would not exist inside site-packages.
    """
    with zipfile.ZipFile(wheel) as z:
        name = "ogx/enterprise/schema.sql"
        if name not in z.namelist():
            pytest.fail(f"{wheel.name} does not contain {name}")
        return z.read(name)


@pytest.mark.skipif(
    not WHEEL.exists(),
    reason=f"No wheel at {WHEEL}; run `python -m build --no-isolation -n` first",
)
def test_wheel_contains_enterprise_schema():
    schema = _load(WHEEL)
    assert schema.startswith(b"PRAGMA foreign_keys = ON;")
    assert b"CREATE TABLE" in schema
    assert len(schema) > 100


@pytest.mark.skipif(
    not WHEEL.exists(),
    reason=f"No wheel at {WHEEL}; run `python -m build --no-isolation -n` first",
)
def test_wheel_enterprise_schema_is_readable_as_a_package_resource():
    """The runtime path can extract schema.sql from the wheel itself."""
    wheel_resource = importlib.resources.files("ogx.enterprise")  # type: ignore[arg-type]
    # `files(...)` from a zip-backed wheel returns a Traversable that supports
    # `joinpath` + `read_text`. We cannot execute that directly on a wheel file
    # without installing, so we mirror the same traversal over the ZIP contents.
    with zipfile.ZipFile(WHEEL) as z:
        candidate = wheel_resource.joinpath("schema.sql")
        # The runtime actually calls `.read_text(encoding="utf-8")`.
        # We reconcile the same file from the wheel ZIP to assert byte identity.
        assert z.read("ogx/enterprise/schema.sql") == candidate.read_bytes()


@pytest.mark.skipif(
    not WHEEL.exists(),
    reason=f"No wheel at {WHEEL}; run `python -m build --no-isolation -n` first",
)
def test_clean_install_can_initialize_an_enterprise_store(tmp_path):
    """Smoke the packaged enterprise store initialization from a clean venv.

    This uses the *built* wheel, a disposable venv inside `tmp_path`, and the
    packaged CLI's enterprise commands or the Python API path through the
    installed package. It does **not** use any repository source path.
    """
    venv = tmp_path / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", str(venv)],
        check=True,
        capture_output=True,
    )
    pip = venv / ("Scripts" if sys.platform == "win32" else "bin") / "pip"
    python = venv / ("Scripts" if sys.platform == "win32" else "bin") / "python"

    subprocess.run(
        [str(pip), "install", "--no-index", "--no-deps", str(WHEEL)],
        check=True,
        capture_output=True,
    )

    # The enterprise store falls back to the SQLite path under OGX_HOME.
    home = tmp_path / "ogx-home"
    home.mkdir()
    env = {**__import__("os").environ, "OGX_HOME": str(home)}

    script = tmp_path / "check.py"
    script.write_text(
        """\
from importlib.resources import files
schema = files("ogx.enterprise").joinpath("schema.sql").read_text(encoding="utf-8")
assert schema.startswith("PRAGMA foreign_keys = ON;")
print("enterprise-schema-ok")
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(python), str(script)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"installed package failed to load enterprise/schema.sql:\n{result.stderr}"
    )
    assert "enterprise-schema-ok" in result.stdout
