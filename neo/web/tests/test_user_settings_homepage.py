"""The homepage user setting: validated on write, defaulted on read.

The value steers a client-side redirect on every app load, so the one bug
worth guarding against is a bad value getting PERSISTED — the SPA would then
bounce (or fall back) forever with nothing in the UI to explain why. Writes
must accept exactly the known tab routes and the app-slug shape, and refuse
everything else by leaving the prior value in place.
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


def _set(store: Store, value) -> dict:
    return store.set_user_settings(USER, {"homepage": value},
                                   now=int(time.time()))


def test_defaults_to_home(store: Store) -> None:
    assert store.get_user_settings(USER)["homepage"] == ""


def test_accepts_every_known_tab(store: Store) -> None:
    for route in ("/", "/tasks", "/skills", "/integrations", "/organization"):
        assert _set(store, f"tab:{route}")["homepage"] == f"tab:{route}"


def test_accepts_app_slug_shape(store: Store) -> None:
    assert _set(store, "app:team_review")["homepage"] == "app:team_review"


def test_empty_resets_to_home(store: Store) -> None:
    _set(store, "tab:/tasks")
    assert _set(store, "")["homepage"] == ""
    assert _set(store, None)["homepage"] == ""


def test_refuses_unknown_tab_and_keeps_prior_value(store: Store) -> None:
    _set(store, "tab:/tasks")
    for bad in ("tab:/evil", "tab:/tasks/1", "tab:tasks", "/tasks",
                "app:", "app:UPPER", "app:has space", "app:" + "x" * 65,
                "https://evil.example/phish", 42, ["tab:/tasks"]):
        assert _set(store, bad)["homepage"] == "tab:/tasks", bad
    # And the refusal really persisted nothing:
    assert store.get_user_settings(USER)["homepage"] == "tab:/tasks"


def test_survives_round_trip(store: Store) -> None:
    _set(store, "tab:/tasks")
    assert store.get_user_settings(USER)["homepage"] == "tab:/tasks"
