"""Thread cost is shown only if the person asked to see it.

Alex: "make thread cost shown a value that can be set to display
or not in a users settings, but is off by default."

The spend itself never stops being measured — ``tasks.cost_usd`` keeps
accumulating from the CLI's own per-turn accounting and ``_task_header`` keeps
serving it. This setting decides only whether the badge is PAINTED (thread
header + every task-list row), so turning it on later still shows the full
history rather than starting the count from the day it was flipped.

The UI half of the gate is pinned in neo/web/tests/test_task_header_layout.py.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest


ALEX = "alex@example.com"
OTHER = "drew@example.com"


@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


def test_defaults_off(store):
    """OFF for a person who has never touched settings, and off for one who
    has saved something else — a key absent from the row must not read as on."""
    assert store.get_user_settings(ALEX)["show_thread_cost"] is False
    store.set_user_settings(ALEX, {"email_cc_echo": True}, now=int(time.time()))
    assert store.get_user_settings(ALEX)["show_thread_cost"] is False


def test_round_trips_as_a_clean_bool(store):
    store.set_user_settings(ALEX, {"show_thread_cost": True}, now=int(time.time()))
    assert store.get_user_settings(ALEX)["show_thread_cost"] is True
    # An older client sending JSON 1/0 must come back as a real bool, the same
    # way every other switch in _BOOL_SETTING_KEYS does.
    store.set_user_settings(ALEX, {"show_thread_cost": 1}, now=1)
    assert store.get_user_settings(ALEX)["show_thread_cost"] is True
    store.set_user_settings(ALEX, {"show_thread_cost": 0}, now=2)
    assert store.get_user_settings(ALEX)["show_thread_cost"] is False


def test_is_per_user_and_leaves_neighbours_alone(store):
    now = int(time.time())
    store.set_user_settings(ALEX, {"show_thread_cost": True}, now=now)
    assert store.get_user_settings(OTHER)["show_thread_cost"] is False
    assert store.get_user_settings(ALEX)["email_cc_echo"] is False
    store.set_user_settings(ALEX, {"email_cc_echo": True}, now=now)
    assert store.get_user_settings(ALEX)["show_thread_cost"] is True
