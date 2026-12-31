"""The rainbow road is a Full Autopilot sub-setting, OFF by default.

Avery: "Full autopilot should have a sub rainbow road settings, off
by default." The rolling rainbow behind a Full Autopilot thread only paints
for a person who turned this on (Settings -> Threads, under Full Autopilot).
The UI gate is pinned below by source inspection.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
OWNER = "owner@example.com"


@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


def test_defaults_off(store):
    assert store.get_user_settings(OWNER)["rainbow_road"] is False
    store.set_user_settings(OWNER, {"selfdrive_full_enabled": False}, now=int(time.time()))
    assert store.get_user_settings(OWNER)["rainbow_road"] is False


def test_round_trips_as_bool(store):
    store.set_user_settings(OWNER, {"rainbow_road": True}, now=1)
    assert store.get_user_settings(OWNER)["rainbow_road"] is True
    store.set_user_settings(OWNER, {"rainbow_road": 0}, now=2)
    assert store.get_user_settings(OWNER)["rainbow_road"] is False


def test_thread_paints_road_only_when_setting_on():
    src = (_REPO / "web/src/pages/TaskChatPage.tsx").read_text()
    assert "task?.self_driving_mode === 'auto' && rainbowRoad &&" in src
    assert "useRainbowRoad()" in src
