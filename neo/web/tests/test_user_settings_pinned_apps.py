"""Pinned apps: the Apps page's top section, in the order pinned.

The list is echoed back into the SPA on every Apps load, so a bad value must
never be PERSISTED: ids are a closed prefix vocabulary plus a slug shape,
deduped in order, capped, and a non-list write leaves the prior value alone.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core.storage import Store  # noqa: E402

USER = "alex@example.com"


@pytest.fixture()
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db")


def _set(store: Store, value) -> list:
    store.set_user_settings(USER, {"pinned_apps": value}, now=int(time.time()))
    return store.get_user_settings(USER)["pinned_apps"]


def test_defaults_to_empty(store: Store) -> None:
    assert store.get_user_settings(USER)["pinned_apps"] == []


def test_keeps_order_of_valid_ids(store: Store) -> None:
    ids = ["conn:readai", "builtin:skills", "neo:sample_app", "conn:tall_tree_health"]
    assert _set(store, ids) == ids


def test_normalizes(store: Store) -> None:
    assert _set(store, [" CONN:Slack ", "neo:x"]) == ["conn:slack", "neo:x"]


def test_dedupes_keeping_first_position(store: Store) -> None:
    assert _set(store, ["conn:slack", "neo:x", "conn:slack"]) == ["conn:slack", "neo:x"]


@pytest.mark.parametrize("bad", [
    "slack",                      # no prefix
    "home:slack",                 # unknown prefix
    "conn:",                      # empty slug
    "conn:../../etc",             # path shape
    "conn:a b",                   # space
    "neo:<script>",               # markup
    "conn:" + "a" * 81,           # too long
])
def test_drops_malformed_ids(store: Store, bad: str) -> None:
    assert _set(store, ["conn:ok", bad]) == ["conn:ok"]


def test_caps_the_list(store: Store) -> None:
    assert len(_set(store, [f"conn:a{i}" for i in range(100)])) == 48


def test_non_list_leaves_prior_value(store: Store) -> None:
    _set(store, ["conn:readai"])
    assert _set(store, "conn:slack") == ["conn:readai"]
    assert _set(store, {"x": 1}) == ["conn:readai"]


def test_none_clears(store: Store) -> None:
    _set(store, ["conn:readai"])
    assert _set(store, None) == []


def test_accepts_vault_entry_pins(store: Store) -> None:
    # Vault entries pin to Apps: vault:<id>, same slug shape.
    assert _set(store, ["vault:7", "conn:slack", "vault:../x"]) == ["vault:7", "conn:slack"]
