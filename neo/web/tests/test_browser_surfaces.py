"""The pane's "All browsers" index.

The browser view must show everywhere Neo is using a browser, VM or device.
Regression: an app_run walker (vendor, device_browser) was working in a popup
on a paired laptop while the pane showed only its own tab. Pinned
here: app runs register while they run; a device run's tabs and popups are
told apart from the person's own by a baseline of the Chrome's targets; the
index lists thread tabs from every task, app-run tabs (with "app vendor, task
12"), VMs and non-streamable sandbox runs; the pane can attach to an app
run's tab; and NOTHING of another requester's ever appears or attaches.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import threading

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.domain import app_live_runs as live  # noqa: E402
from neo.domain import app_runner as rn  # noqa: E402
from neo.web import pane_tabs as tabs  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402

REQ = "avery@example.com"
OTHER = "intruder@example.com"


class _Req:
    def __init__(self, who, body=None):
        self.session = {"user": {"email": who}} if who else {}
        self._body = body or {}
        self.app = None

    async def json(self):
        return dict(self._body)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    live.clear()
    tabs.clear()
    monkeypatch.setattr(bs, "_vm_surfaces", lambda who: [])
    monkeypatch.setattr(bs, "_surface_device_labels",
                        lambda who: {"air-1": "Owners-MacBook-Air"} if who == REQ else {})
    yield
    live.clear()
    tabs.clear()


def _targets(*ids, opener=None):
    return [{"targetId": t, "type": "page", "url": f"https://x.test/{t}", "title": t,
             **({"openerId": opener} if opener and t != opener else {})} for t in ids]


async def _surfaces(who, task=0):
    r = await bs.browser_surfaces(_Req(who), task)
    return r.status_code, json.loads(r.body)


# --- the registry ---------------------------------------------------------------

def test_a_device_run_owns_only_targets_opened_after_its_baseline():
    rid = live.start(requester=REQ.upper(), slug="vendor", task=3913, kind="device",
                     device_id="air-1", label="Air", ws="ws://x", headers={"Authorization": "Bearer SEKRET-BEARER"},
                     baseline=["MINE0001", "MINE0002"])
    got = live.attribute(rid, _targets("MINE0001", "MINE0002", "RUNTAB01")
                         + _targets("POPUP001", opener="RUNTAB01")
                         + [{"targetId": "SW000001", "type": "service_worker"}])
    assert sorted(t["id"] for t in got) == ["POPUP001", "RUNTAB01"]
    assert {t["id"]: t["popup"] for t in got} == {"POPUP001": True, "RUNTAB01": False}
    run, t = live.find_target(REQ, "POPUP001")
    assert run["slug"] == "vendor" and t["url"].endswith("POPUP001")
    assert live.driver_label(run) == "app vendor, task 3913"
    # the person's own tabs are never the run's, and never another requester's
    assert live.find_target(REQ, "MINE0001") is None
    assert live.find_target(OTHER, "POPUP001") is None
    # what a client sees carries no endpoint, bearer or baseline
    pub = live.public(run)
    assert not {"_ws", "_headers", "baseline", "targets"} & set(pub)
    assert "SEKRET" not in json.dumps(pub) and "ws://x" not in json.dumps(pub)


def test_an_unread_baseline_attributes_nothing_rather_than_guessing():
    rid = live.start(requester=REQ, slug="vendor", task=1, kind="device", baseline=None)
    assert live.attribute(rid, _targets("ANY00001")) == []


def test_ended_runs_linger_then_go(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(live, "_now", lambda: clock["t"])
    rid = live.start(requester=REQ, slug="a", task=1, kind="server")
    live.end(rid)
    assert [r["state"] for r in live.runs_for(REQ)] == ["ended"]
    clock["t"] += live.ENDED_TAIL_SECS + 1
    assert live.runs_for(REQ) == []
    assert live.start(requester="", slug="a", task=1, kind="server") is None


def test_page_targets_reads_a_real_cdp_socket():
    from websockets.sync.server import serve
    seen = {}

    def handler(c):
        seen["auth"] = c.request.headers.get("Authorization")
        req = json.loads(c.recv())
        assert req["method"] == "Target.getTargets"
        c.send(json.dumps({"method": "Target.targetCreated", "params": {}}))  # noise first
        c.send(json.dumps({"id": req["id"], "result": {"targetInfos": [
            {"targetId": "PAGE0001", "type": "page", "url": "https://a"},
            {"targetId": "WORKER01", "type": "service_worker", "url": "https://a/sw.js"}]}}))

    with serve(handler, "127.0.0.1", 0) as srv:
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        port = srv.socket.getsockname()[1]
        got = live.page_targets(f"ws://127.0.0.1:{port}/devtools/browser/x",
                                {"Authorization": "Bearer t"}, timeout=3)
        srv.shutdown()
    assert [t["targetId"] for t in got] == ["PAGE0001"]
    assert seen["auth"] == "Bearer t"
    assert live.page_targets("ws://127.0.0.1:1/nothing", timeout=0.5) is None
    assert live.page_targets(None) is None


def test_app_runner_registers_a_device_run_with_its_baseline(monkeypatch):
    monkeypatch.setattr(live, "page_targets", lambda ws, h=None, timeout=6.0:
                        _targets("MINE0001"))
    rid = rn._live_start(REQ, "vendor", 3913, {"ws": "ws://d", "headers": {}, "device_id": "air-1",
                                             "label": "Air"}, None)
    (run,) = live.runs_for(REQ)
    assert run["id"] == rid and run["kind"] == "device" and run["baseline"] == {"MINE0001"}
    rn._live_end(rid)
    assert live.runs_for(REQ)[0]["state"] == "ended"
    srv = rn._live_start(REQ, "walker", 7, None, None)
    assert live.runs_for(REQ)[0]["id"] == srv and live.runs_for(REQ)[0]["kind"] == "server"
    assert rn._live_start(REQ, "api-only", 7, None, None, browser=False) is None


def test_run_brackets_the_launch_in_app_runner_source():
    """Mutation guard: the registration must wrap the launcher call, with
    the end in a finally (a timeout must not leave a ghost 'running')."""
    src = pathlib.Path(rn.__file__).read_text()
    body = src[src.index("live_id = _live_start("):]
    body = body[: body.index("denied = proxy.denied")]
    assert "r = launch(argv)" in body and "finally:\n                _live_end(live_id)" in body


# --- the index ------------------------------------------------------------------

def test_index_lists_every_surface_of_the_requester_and_nothing_else(monkeypatch):
    tabs.register(4050, REQ, "PANETAB1", runtime="desktop", device_id="air-1",
                  url="https://www.portal.example/", title="Vendor")
    tabs.register(3913, REQ, "PANETAB2", runtime="server", url="https://example.com/")
    tabs.register(3913, OTHER, "THEIRS01", runtime="server", url="https://secret/")
    rid = live.start(requester=REQ, slug="vendor", task=3913, kind="device",
                     device_id="air-1", label="Air", ws="ws://d", baseline=["PANETAB1", "MINE0001"])
    srv = live.start(requester=REQ, slug="walker", task=12, kind="server")
    live.start(requester=OTHER, slug="theirapp", task=3913, kind="device", ws="ws://o",
               baseline=[])
    reads = []

    def fake_targets(ws, headers=None, timeout=6.0):
        reads.append(ws)
        if ws == "ws://o":
            return _targets("THEIRPOP")
        return _targets("PANETAB1", "MINE0001", "ESTMT001") + _targets("POPUP001", opener="ESTMT001")
    monkeypatch.setattr(live, "page_targets", fake_targets)
    code, out = asyncio.run(_surfaces(REQ, task=3913))
    assert code == 200 and out["ok"]
    by = {s["key"]: s for s in out["surfaces"]}
    assert set(by) == {"tab:PANETAB1", "tab:PANETAB2", "tab:ESTMT001", "tab:POPUP001",
                       f"run:{srv}"}
    assert reads == ["ws://d"]  # another requester's device is never even read
    pop = by["tab:POPUP001"]
    assert pop["driver"] == "app vendor, task 3913" and pop["popup"] and pop["viewable"]
    assert pop["device"] == "Owners-MacBook-Air" and pop["runtime"] == "desktop"
    assert pop["run"]["id"] == rid and "_ws" not in pop["run"]
    assert by["tab:PANETAB2"]["here"] and not by["tab:PANETAB1"]["here"]
    assert by["tab:PANETAB1"]["driver"] == "task 4050"
    assert by[f"run:{srv}"]["viewable"] is False and "sandbox" in by[f"run:{srv}"]["note"]
    blob = json.dumps(out)
    assert "THEIR" not in blob and "secret" not in blob and "theirapp" not in blob
    assert "ws://" not in blob
    # the same index for the other requester shows only theirs
    code, theirs = asyncio.run(_surfaces(OTHER))
    assert {s["key"] for s in theirs["surfaces"]} == {"tab:THEIRS01", "tab:THEIRPOP"}


def test_a_finished_run_with_nothing_open_is_not_listed(monkeypatch):
    rid = live.start(requester=REQ, slug="walker", task=12, kind="server")
    live.end(rid)
    d = live.start(requester=REQ, slug="vendor", task=1, kind="device", ws="ws://d", baseline=[])
    monkeypatch.setattr(live, "page_targets", lambda *a, **k: [])
    out = asyncio.run(_surfaces(REQ))[1]
    assert [s["key"] for s in out["surfaces"]] == [f"run:{d}"]
    assert out["surfaces"][0]["note"] == "No tab open yet."


def test_index_needs_a_session():
    code, out = asyncio.run(_surfaces(None))
    assert code == 401 and out["error"] == "not_signed_in"


# --- attaching to an app run's tab ---------------------------------------------

async def _act(task, who, body):
    r = await bs.browser_pane_act(_Req(who, body), task)
    return r.status_code, json.loads(r.body)


def test_attach_binds_an_app_runs_popup_into_the_pane_thread(monkeypatch):
    async def bc(tn, who):
        pass
    monkeypatch.setattr(bs, "_broadcast_tabs", bc)
    monkeypatch.setattr(bs, "_arm_dead_hand", lambda: None)

    async def no_driver(*a, **k):
        raise AssertionError("bind_only must not start a session")
    monkeypatch.setattr(bs, "_ensure_driver", no_driver)
    rid = live.start(requester=REQ, slug="vendor", task=3913, kind="device",
                     device_id="air-1", ws="ws://d", baseline=[])
    live.attribute(rid, _targets("POPUP001"))
    code, out = asyncio.run(_act(4100, REQ, {"action": "attach", "tab_id": "POPUP001",
                                             "bind_only": True}))
    assert code == 200, out
    assert out["driven_by"] == "app vendor, task 3913" and out["from_task"] == 3913
    assert out["runtime"] == "desktop" and out["device_id"] == "air-1"
    (t,) = tabs.listing(4100, REQ)
    assert t["id"] == "POPUP001" and t["active"] and t["device_id"] == "air-1"
    # someone else, holding the same id, gets exactly what a typo gets
    code, out = asyncio.run(_act(4100, OTHER, {"action": "attach", "tab_id": "POPUP001",
                                               "bind_only": True}))
    assert code == 404 and out["error"] == "tab_unknown"
    assert tabs.listing(4100, OTHER) == []
