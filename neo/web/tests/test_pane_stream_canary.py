"""Device stream canary: fake devices, fake CDP, fake notifier.

No real bridge, no real super admins, no real files outside tmp_path."""
from __future__ import annotations

import asyncio
import json

import pytest

from neo.web import pane_stream_canary as canary


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STREAM_CANARY_FILE", str(tmp_path / "canary.json"))
    canary._STATUS.clear()
    canary._LAST_ALERT.clear()
    yield
    canary._STATUS.clear()
    canary._LAST_ALERT.clear()


DEV_OK = {"device_id": "dev-ok", "label": "Mac mini", "owner_email": "a@x.com",
          "online": True, "bridge_ready": True, "cdp_url": "https://t1"}
DEV_DEAD = {"device_id": "dev-dead", "label": "MacBook Air", "owner_email": "b@x.com",
            "online": True, "bridge_ready": True, "cdp_url": "https://t2"}


def _probe(frames_by_id):
    async def probe(d, seconds):
        f = frames_by_id[d["device_id"]]
        if isinstance(f, Exception):
            raise f
        return {"frames": f, "error": None}
    return probe


class _Notes:
    def __init__(self):
        self.calls = []

    def __call__(self, device, sample):
        self.calls.append((device["device_id"], sample["frames"]))
        return 1


def _run(**kw):
    return asyncio.run(canary.run_once(seconds=5.0, **kw))


def test_records_fps_per_device_and_alerts_only_zero(tmp_path):
    notes = _Notes()
    res = _run(list_devices=lambda: [DEV_OK, DEV_DEAD],
               probe=_probe({"dev-ok": 60, "dev-dead": 0}), notify=notes, now=1000)
    by = {r["device_id"]: r for r in res}
    assert by["dev-ok"]["fps"] == 12.0 and not by["dev-ok"]["alerted"]
    assert by["dev-dead"]["fps"] == 0.0 and by["dev-dead"]["alerted"]
    assert notes.calls == [("dev-dead", 0)]
    disk = json.loads((tmp_path / "canary.json").read_text())
    assert disk["devices"]["dev-ok"]["frames"] == 60
    assert canary.status()["dev-dead"]["frames"] == 0


def test_alert_throttled_then_rearmed_after_recovery():
    notes = _Notes()
    lst = lambda: [DEV_DEAD]  # noqa: E731
    _run(list_devices=lst, probe=_probe({"dev-dead": 0}), notify=notes, now=1000)
    _run(list_devices=lst, probe=_probe({"dev-dead": 0}), notify=notes, now=1600)
    assert len(notes.calls) == 1  # still inside the throttle window
    _run(list_devices=lst, probe=_probe({"dev-dead": 30}), notify=notes, now=2200)
    _run(list_devices=lst, probe=_probe({"dev-dead": 0}), notify=notes, now=2800)
    assert len(notes.calls) == 2  # recovery re-armed it
    _run(list_devices=lst, probe=_probe({"dev-dead": 0}), notify=notes,
         now=2800 + canary.NOTIFY_THROTTLE_SECS)
    assert len(notes.calls) == 3  # throttle window elapsed


def test_probe_exception_is_a_zero_frame_sample():
    notes = _Notes()
    res = _run(list_devices=lambda: [DEV_DEAD],
               probe=_probe({"dev-dead": RuntimeError("relay gone")}), notify=notes)
    assert res[0]["frames"] == 0 and "relay gone" in res[0]["error"]
    assert notes.calls == [("dev-dead", 0)]


def test_listing_failure_is_quiet():
    def boom():
        raise RuntimeError("db locked")
    assert _run(list_devices=boom, probe=_probe({}), notify=_Notes()) == []


# --- count_frames against a fake CDP session ---------------------------------

class FakeCDP:
    """Emits ``n`` screencast frames after startScreencast; records acks."""

    def __init__(self, n):
        self.n, self.handlers, self.sent, self.acks = n, {}, [], []

    def on(self, ev, fn):
        self.handlers[ev] = fn

    async def send(self, method, params=None):
        self.sent.append(method)
        if method == "Page.startScreencast":
            async def emit():
                for i in range(self.n):
                    await asyncio.sleep(0.01)
                    self.handlers["Page.screencastFrame"](
                        {"data": "/9j/AAAA", "sessionId": i})
            asyncio.ensure_future(emit())
        if method == "Page.screencastFrameAck":
            self.acks.append(params["sessionId"])
        return {}


def test_count_frames_counts_and_acks():
    cdp = FakeCDP(7)
    n = asyncio.run(canary.count_frames(cdp, seconds=0.3))
    assert n == 7
    assert sorted(cdp.acks) == list(range(7))
    assert cdp.sent[0] == "Page.startScreencast" and "Page.stopScreencast" in cdp.sent


def test_count_frames_zero_when_device_never_paints():
    assert asyncio.run(canary.count_frames(FakeCDP(0), seconds=0.1)) == 0


# --- device listing: all owners, deduped, only bridge-ready -----------------

def test_online_bridge_devices_dedupes_across_owners(monkeypatch):
    from neo.core import devices

    class _Conn:
        def execute(self, *_a):
            return [("a@x.com",), ("b@x.com",)]

        def close(self):
            pass

    offline = dict(DEV_OK, device_id="dev-off", online=False, bridge_ready=False,
                   cdp_url=None)
    shared = {"a@x.com": [DEV_OK, offline], "b@x.com": [DEV_OK, DEV_DEAD]}
    monkeypatch.setattr(devices, "_conn", lambda: _Conn())
    monkeypatch.setattr(devices, "visible_devices", lambda who: shared[who])
    ids = sorted(d["device_id"] for d in canary.online_bridge_devices())
    assert ids == ["dev-dead", "dev-ok"]


# --- the notifier: super admins only, bell kind 'blocked', ref per device ----

def test_notify_zero_frames_bells_every_super_admin(monkeypatch):
    from neo.core import notify_user, self_improve

    rows = []
    monkeypatch.setattr(self_improve, "super_admin_emails",
                        lambda store: ["sa1@x.com", "sa2@x.com"])
    monkeypatch.setattr(notify_user, "persist_inapp",
                        lambda store, **kw: rows.append(kw) or True)
    n = canary.notify_zero_frames(DEV_DEAD, {"frames": 0, "error": None},
                                  store=object())
    assert n == 2
    assert {r["to_email"] for r in rows} == {"sa1@x.com", "sa2@x.com"}
    assert all(r["kind"] == "blocked" for r in rows)
    assert all(r["ref"] == "stream-canary:dev-dead" for r in rows)
    assert "MacBook Air" in rows[0]["title"] and "0 frames" in rows[0]["title"]


def test_disabled_loop_returns(monkeypatch):
    monkeypatch.setenv("NEO_STREAM_CANARY_SECS", "0")
    asyncio.run(asyncio.wait_for(canary.loop(), 1))


def test_notify_without_a_store_opens_a_declared_system_store(monkeypatch, tmp_path):
    """The fallback must be Store.system(db, reason=...), never a bare Store()."""
    from neo.core import notify_user, self_improve, storage

    opened = []
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setattr(storage.Store, "system",
                        classmethod(lambda cls, db, *, reason: opened.append((str(db), reason)) or "S"))
    monkeypatch.setattr(self_improve, "super_admin_emails", lambda store: ["sa@x.com"])
    monkeypatch.setattr(notify_user, "persist_inapp", lambda store, **kw: store == "S")
    assert canary.notify_zero_frames(DEV_DEAD, {"frames": 0, "error": None}) == 1
    assert opened == [(str(tmp_path / "state.db"), "pane stream canary")]
