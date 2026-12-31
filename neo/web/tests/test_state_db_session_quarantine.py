"""The web suite must never be able to open the live state.db.

A web-suite run inside the deployed tree could seed the suite's pinned
test owner (alex@example.com) into the live users table as is_primary=1. The
per-test fixture covered test bodies only; conftest now redirects the state
DB for the whole process. These checks run at import time (no fixture), the
window the leak came through.
"""
import os
from pathlib import Path

_AT_IMPORT = os.environ.get("NEO_STATE_DB", "")
_CODE = Path(__file__).resolve().parents[3]


def _live_dbs() -> set:
    """Where an unredirected Store() would land: the box's layout file's data
    dir, else the code dir's default data dir."""
    from neo.core import paths
    out = {(_CODE / ".neo-data" / "state.db").resolve()}
    data = paths._layout().get("NEO_DATA")
    if data:
        out.add((Path(data) / "state.db").resolve())
    return out


def test_state_db_is_redirected_before_any_fixture_runs():
    assert _AT_IMPORT, "NEO_STATE_DB unset at import: Store() would open the repo's state.db"
    assert Path(_AT_IMPORT).resolve() not in _live_dbs()


def test_default_state_db_at_import_is_not_the_repo_db():
    from neo.core.storage import default_state_db
    os.environ["NEO_STATE_DB"] = _AT_IMPORT  # replay the import-time view
    assert Path(default_state_db()).resolve() not in _live_dbs()
