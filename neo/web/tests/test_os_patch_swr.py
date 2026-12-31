"""os_patch.status serves stale-while-revalidate (slow_diag10).

Settings opens GET /api/neo/updates, which calls os_patch.status(). Past the
15 min cache it ran `apt-get -s dist-upgrade` inline (5.4 s). Now an expired
cache answers with the old value and ONE daemon thread refreshes it.
"""
from __future__ import annotations

import threading
import time

import pytest

from neo.core import os_patch


@pytest.fixture
def fake_probe(monkeypatch):
    state = {"n": 0, "gate": threading.Event(), "started": threading.Event()}
    state["gate"].set()

    def probe(**_kw):
        state["n"] += 1
        state["started"].set()
        state["gate"].wait(5)
        return {"supported": True, "v": state["n"]}

    monkeypatch.setattr(os_patch, "probe", probe)
    monkeypatch.setattr(os_patch, "_pending_state_path", lambda: None)
    monkeypatch.setattr(os_patch, "_cache", {"at": 0.0, "value": None})
    monkeypatch.setattr(os_patch, "_lock", threading.Lock())
    monkeypatch.setattr(os_patch, "_refresh_lock", threading.Lock(), raising=False)
    return state


def _expire(value):
    os_patch._cache.update(at=time.monotonic() - os_patch.CACHE_SECS - 1, value=value)


def _wait_for(pred, secs=5.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_first_ever_call_computes(fake_probe):
    assert os_patch.status() == {"supported": True, "v": 1}
    assert os_patch.status() == {"supported": True, "v": 1}  # cached
    assert fake_probe["n"] == 1


def test_expired_cache_returns_old_value_and_refreshes_in_background(fake_probe):
    old = {"supported": True, "v": "old"}
    _expire(old)
    fake_probe["gate"].clear()  # the apt probe is slow
    t0 = time.monotonic()
    got = os_patch.status()
    assert time.monotonic() - t0 < 1.0, "status() blocked on the probe"
    assert got is old
    assert fake_probe["started"].wait(2), "no background refresh started"
    fake_probe["gate"].set()
    assert _wait_for(lambda: os_patch._cache["value"] == {"supported": True, "v": 1})
    assert os_patch.status() == {"supported": True, "v": 1}


def test_concurrent_expired_reads_start_one_refresh(fake_probe):
    _expire({"supported": True, "v": "old"})
    fake_probe["gate"].clear()
    for _ in range(5):
        assert os_patch.status()["v"] == "old"
    assert fake_probe["started"].wait(2)
    time.sleep(0.1)
    assert fake_probe["n"] == 1
    fake_probe["gate"].set()
    assert _wait_for(lambda: os_patch._cache["value"]["v"] == 1)
    assert _wait_for(lambda: not os_patch._refresh_lock.locked())


def test_failed_refresh_keeps_old_value_and_frees_the_slot(fake_probe, monkeypatch):
    old = {"supported": True, "v": "old"}
    _expire(old)

    def boom(**_kw):
        raise RuntimeError("apt broke")

    monkeypatch.setattr(os_patch, "probe", boom)
    assert os_patch.status() is old
    assert _wait_for(lambda: not os_patch._refresh_lock.locked())
    assert os_patch._cache["value"] is old


def test_fresh_true_still_blocks_for_a_new_value(fake_probe):
    _expire({"supported": True, "v": "old"})
    assert os_patch.status(fresh=True) == {"supported": True, "v": 1}
