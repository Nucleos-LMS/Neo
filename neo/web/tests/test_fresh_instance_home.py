"""A fresh instance's Home is neutral.

A new deployment showed "Calendar — ModuleNotFoundError" and "ClickUp — not
connected" on its Home. Rules pinned here:

1. A source whose module does not import renders "not set up", never an
   exception class name.
2. A ClickUp that is not configured is not a failing source: no banner.
3. A new instance's people start with just the greeting tile.
"""
from __future__ import annotations

from pathlib import Path

import pytest

@pytest.fixture(autouse=True)
def _not_a_turn(monkeypatch):
    # A bare Store() is refused inside a Neo turn; these tests are not one.
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)


# --- 1 + 2: the per-source error banner ------------------------------------

def test_a_module_that_does_not_import_reads_not_set_up():
    from neo.web import neo_aggregator as agg
    assert agg._safe_error(ModuleNotFoundError("No module named 'x'")) == "not set up"
    assert agg._safe_error(ImportError("cannot import name 'y'")) == "not set up"
    # Unchanged: other failures still collapse to their class name.
    assert agg._safe_error(ValueError("boom")) == "ValueError"


def test_calendar_import_failure_is_not_set_up_on_home(tmp_path, monkeypatch):
    from neo.web import neo_aggregator as agg

    def _no_module():
        raise ModuleNotFoundError("No module named 'googleapiclient'")

    out = agg.unified_tasks(
        store=None, sources=["calendar"], calendar_fetcher=_no_module,
    )
    assert out["errors"] == {"calendar": "not set up"}
    assert "ModuleNotFoundError" not in repr(out)


def test_unconfigured_clickup_is_not_an_error(monkeypatch):
    from neo.web import neo_aggregator as agg

    class FakeDisabled(RuntimeError):
        pass

    fake_mod = type("M", (), {"ClickUpDisabled": FakeDisabled})
    monkeypatch.setattr(agg, "_clickup_module", lambda: fake_mod)

    def _fetch(**kw):
        raise FakeDisabled("clickup_enabled.flag missing")

    monkeypatch.setattr(agg, "_fetch_clickup_rows", _fetch)
    out = agg.unified_tasks(store=None, sources=["clickup"])
    assert out["errors"] == {}
    assert out["rows"] == []


# --- 3: the first layouts ---------------------------------------------------

def _store(path: Path):
    from neo.core.storage import Store
    return Store(path)


def test_the_seeded_first_admin_of_a_new_instance_is_not_stamped(tmp_path, monkeypatch):
    """The actual fresh-box bug: Store() on a brand-new db seeds the env
    primary, and the one-time legacy stamp then treated that brand-new
    admin as a pre-split user and wrote the old org dashboard into their
    layout. A new database has nothing legacy to preserve."""
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("ECHO_PRIMARY_USER", "founder@example.com")
    s = _store(tmp_path / "seeded.db")
    with s._conn() as c:
        rows = c.execute("SELECT email FROM users").fetchall()
    assert ("founder@example.com",) in rows   # the seed did run
    assert s.get_user_settings("founder@example.com")["home_cards"] is None
