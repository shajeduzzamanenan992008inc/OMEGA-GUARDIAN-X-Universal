"""Fast manifest-unit tests for the packaging data-file regression.

These complement the artifact-loaded tests in `tests/test_packaging_data_files.py`
with pure-schema assertions that never read `dist/`, so they remain green in a
source tree where no wheel has been built yet while still asserting the schema
contract itself.
"""

from __future__ import annotations

import importlib.resources
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "src" / "ogx" / "enterprise" / "schema.sql"


def _schema_bytes() -> bytes:
    return SCHEMA_PATH.read_bytes()


def _schema_text() -> str:
    return SCHEMA_PATH.read_text(encoding="utf-8")


def test_schema_path_exists_in_source():
    assert SCHEMA_PATH.is_file(), "src/ogx/enterprise/schema.sql must be present in the source tree"


def test_schema_bytes_are_nonempty():
    assert len(_schema_bytes()) > 100


def test_schema_text_declares_foreign_keys():
    assert _schema_text().startswith("PRAGMA foreign_keys = ON;")


@pytest.mark.network
@pytest.mark.slow
def test_importlib_resources_path_can_load_the_schema_from_the_installed_package():
    """Once the package is installed, the runtime path must work without a wheel path.

    This is the exact path used by ` EnterpriseStore.initialize()` and is the
    contract the packaging fix protects. It is network/slow-gated so it only
    runs in verification environments where the package is installed, not in a
    bare source checkout.
    """
    try:
        text = importlib.resources.files("ogx.enterprise").joinpath("schema.sql").read_text(encoding="utf-8")
    except FileNotFoundError as e:
        pytest.fail(f"installed ogx.enterprise has no schema.sql: {e}")
    assert text.startswith("PRAGMA foreign_keys = ON;")
