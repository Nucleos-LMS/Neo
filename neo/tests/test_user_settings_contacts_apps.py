"""Storage tests for the ``contacts_apps`` user setting (federated contacts
typeahead source list — shipped with the draft-card inline editor).

Pins the DB-side contract the ``GET /api/contacts`` endpoint depends on:
  * a fresh row inherits the default source list;
  * ``set_user_settings`` lowercases/strips/dedupes the slug list, preserving
    order;
  * unknown keys are still dropped (schemaless settings_json merge).
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path


from neo.core.storage import DEFAULT_USER_SETTINGS, Store  # noqa: E402


def _fresh_store() -> Store:
    f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    f.close()
    return Store(Path(f.name))


def test_default_contacts_apps_present():
    store = _fresh_store()
    s = store.get_user_settings("nobody@example.com")
    assert s["contacts_apps"] == ["ms_graph", "slack", "hubspot", "google_primary"]
    # default constant and returned defaults agree
    assert DEFAULT_USER_SETTINGS["contacts_apps"] == s["contacts_apps"]


def test_set_contacts_apps_normalizes_and_dedupes():
    store = _fresh_store()
    merged = store.set_user_settings(
        "alex@example.com",
        {"contacts_apps": ["Hubspot", " hubspot ", "", "SLACK"]},
        now=int(time.time()),
    )
    # lowercased, stripped, empties dropped, dupes collapsed, order preserved
    assert merged["contacts_apps"] == ["hubspot", "slack"]
    # persisted (round-trips through a fresh read)
    assert store.get_user_settings("alex@example.com")["contacts_apps"] == [
        "hubspot",
        "slack",
    ]


def test_unknown_settings_keys_still_dropped():
    store = _fresh_store()
    merged = store.set_user_settings(
        "alex@example.com",
        {"contacts_apps": ["slack"], "bogus_key": "nope"},
        now=int(time.time()),
    )
    assert merged["contacts_apps"] == ["slack"]
    assert "bogus_key" not in merged
