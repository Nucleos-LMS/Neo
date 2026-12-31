"""Hide bot tasks is a per-person display switch, OFF by default.

Avery: "option to hide bot tasks. I want to toggle it on for my
account, it just means they are hidden on the top level not while searching
tasks list".

The server only stores the preference; the SPA (TaskListPage + hideBotTasks.ts)
drops bot threads from the ROOT list and never from search results — pinned in
web/src/pages/TaskListPage.hideBots.test.tsx.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

OWNER = "owner@example.com"
OTHER = "drew@example.com"
KEY = "task_list_hide_bots"


@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


def test_defaults_off(store):
    """OFF for someone who never touched settings, and for someone who saved
    something else: a key absent from the row must not read as on."""
    assert store.get_user_settings(OWNER)[KEY] is False
    store.set_user_settings(OWNER, {"email_cc_echo": True}, now=int(time.time()))
    assert store.get_user_settings(OWNER)[KEY] is False


def test_is_a_declared_bool_setting():
    from neo.core import storage
    assert storage.DEFAULT_USER_SETTINGS[KEY] is False
    assert KEY in storage._BOOL_SETTING_KEYS


def test_round_trips_as_a_clean_bool(store):
    store.set_user_settings(OWNER, {KEY: True}, now=int(time.time()))
    assert store.get_user_settings(OWNER)[KEY] is True
    store.set_user_settings(OWNER, {KEY: 1}, now=1)
    assert store.get_user_settings(OWNER)[KEY] is True
    store.set_user_settings(OWNER, {KEY: 0}, now=2)
    assert store.get_user_settings(OWNER)[KEY] is False


def test_is_per_user_and_leaves_neighbours_alone(store):
    now = int(time.time())
    store.set_user_settings(OWNER, {KEY: True}, now=now)
    assert store.get_user_settings(OTHER)[KEY] is False
    assert store.get_user_settings(OWNER)["task_list_thin"] is False
    store.set_user_settings(OWNER, {"task_list_thin": True}, now=now)
    assert store.get_user_settings(OWNER)[KEY] is True
