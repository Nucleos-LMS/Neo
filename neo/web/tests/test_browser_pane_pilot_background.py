"""Background Pane Pilot runs: the chat never blocks on the pane.

A turn that drives the pane in the foreground for minutes leaves the person
unable to talk to Neo, so long runs go to the background.

The real browser_session router behind the real TurnTokenAuthMiddleware; the
pane driver is a fake whose pilot waits on an Event, so "returns before the
run ends" is proven, not assumed. Proves: background answers 202 at once
while the run is still going; a second background run is refused (409
pilot_running); pane_status shows ``pilot_run`` to its requester only; the
outcome wakes the thread exactly once with the run's summary; a crashed run
still wakes it; without ``background`` the call stays synchronous; the wake
is authored like a fired reminder (owner → 'reminder', else the requester).
"""
import asyncio
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.core import turn_principal as tp  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_turn_drive import REQ, _app  # noqa: E402

TASK = 3937


@pytest.fixture
def env(monkeypatch):
    httpx = pytest.importorskip("httpx")
    monkeypatch.delenv("VULCAN_SESSION_SECRET", raising=False)
    monkeypatch.setenv("NEO_TURN_API_AUTH", "1")
    bs._BG_PILOTS.clear()
    gate = asyncio.Event()
    calls: list[dict] = []
    wakes: list[tuple] = []
    behaviour = {"raise": False}

    async def pilot(req):
        calls.append(req)
        await gate.wait()
        if behaviour["raise"]:
            raise RuntimeError("boom secret-ish detail")
        return 200, {"ok": True, "summary": "Signed in to the AKS portal.",
                     "final_url": "https://portal.azure.com/", "needs_human": None,
                     "steps": [{"a": 1}, {"a": 2}], "elapsed_s": 4.2}

    drv = {"requester": REQ, "pilot": pilot, "tab": lambda: None}

    async def ensure(app, tn, who, platform, timeout=60.0, want_tab=None, **_kw):
        # (driver, reason), like the real _ensure_driver
        return (drv, None) if who == REQ else (None, None)
    monkeypatch.setattr(bs, "_ensure_driver", ensure)
    monkeypatch.setattr(bs, "_wake_thread",
                        lambda app, tn, who, text: wakes.append((tn, who, text)) or True)
    return httpx, gate, calls, wakes, behaviour


async def _settle(pred, n=200):
    for _ in range(n):
        if pred():
            return True
        await asyncio.sleep(0.01)
    return False


def test_background_returns_at_once_and_wakes_the_thread(env):
    httpx, gate, calls, wakes, _b = env
    tok = tp.mint(TASK, REQ)
    other = tp.mint(TASK, "intruder@example.com")

    async def go():
        transport = httpx.ASGITransport(app=_app(), client=("127.0.0.1", 50125))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            H = {"X-Neo-Turn-Token": tok}
            url = f"/api/browser-pane/{TASK}/pilot"
            r = await asyncio.wait_for(c.post(url, headers=H, json={
                "goal": "Sign in", "background": True}), 5)
            assert r.status_code == 202, r.text
            run = r.json()["pilot_run"]
            assert r.json()["background"] is True and run["state"] == "running"
            assert run["goal"] == "Sign in" and "_task" not in run
            assert await _settle(lambda: len(calls) == 1)
            assert wakes == []          # still running: nothing posted yet

            r2 = await c.post(url, headers=H, json={"goal": "again", "background": True})
            assert r2.status_code == 409 and r2.json()["error"] == "pilot_running"
            assert len(calls) == 1

            st = (await c.get(f"/api/browser-pane/{TASK}", headers=H)).json()
            assert st["pilot_run"]["state"] == "running"
            # …and on the open-pane path too (the pane the run is driving).
            bs._PANES[TASK] = {"requester": REQ, "live": True, "url": "https://x.test/"}
            try:
                st = (await c.get(f"/api/browser-pane/{TASK}", headers=H)).json()
                assert st["open"] is True and st["pilot_run"]["state"] == "running"
            finally:
                bs._PANES.pop(TASK, None)
            st_other = (await c.get(f"/api/browser-pane/{TASK}",
                                    headers={"X-Neo-Turn-Token": other})).json()
            assert "pilot_run" not in st_other

            gate.set()
            assert await _settle(lambda: len(wakes) == 1)
            tn, who, text = wakes[0]
            assert (tn, who) == (TASK, REQ)
            assert "Pane Pilot finished" in text and "Signed in to the AKS portal." in text
            assert run["id"] in text and "pane_status" in text
            st = (await c.get(f"/api/browser-pane/{TASK}", headers=H)).json()
            pr = st["pilot_run"]
            assert pr["state"] == "done" and pr["steps"] == 2 and pr["woke"] is True
            assert pr["result"]["final_url"] == "https://portal.azure.com/"
            assert "steps" not in pr["result"]

            # Finished: a new background run is allowed again.
            gate.clear()
            r3 = await c.post(url, headers=H, json={"goal": "next", "background": True})
            assert r3.status_code == 202
            gate.set()
            assert await _settle(lambda: len(wakes) == 2)
            await asyncio.sleep(0)
            assert len(wakes) == 2      # exactly one wake per run
    asyncio.run(go())


def test_a_crashed_background_run_still_wakes_the_thread(env):
    httpx, gate, calls, wakes, behaviour = env
    behaviour["raise"] = True
    tok = tp.mint(TASK, REQ)

    async def go():
        transport = httpx.ASGITransport(app=_app(), client=("127.0.0.1", 50126))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            r = await c.post(f"/api/browser-pane/{TASK}/pilot",
                             headers={"X-Neo-Turn-Token": tok},
                             json={"goal": "Sign in", "background": True})
            assert r.status_code == 202
            gate.set()
            assert await _settle(lambda: len(wakes) == 1)
            text = wakes[0][2]
            assert "Pane Pilot stopped" in text and "RuntimeError" in text
            assert "secret-ish" not in text  # the exception's message never travels
            assert bs._BG_PILOTS[(TASK, REQ)]["state"] == "failed"
    asyncio.run(go())


def test_without_background_the_call_waits_for_the_run(env):
    httpx, gate, calls, wakes, _b = env
    tok = tp.mint(TASK, REQ)

    async def go():
        transport = httpx.ASGITransport(app=_app(), client=("127.0.0.1", 50127))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            post = asyncio.create_task(c.post(
                f"/api/browser-pane/{TASK}/pilot", headers={"X-Neo-Turn-Token": tok},
                json={"goal": "Sign in"}))
            assert await _settle(lambda: len(calls) == 1)
            await asyncio.sleep(0.05)
            assert not post.done()
            gate.set()
            r = await asyncio.wait_for(post, 5)
            assert r.status_code == 200 and r.json()["summary"].startswith("Signed in")
            assert wakes == [] and (TASK, REQ) not in bs._BG_PILOTS
    asyncio.run(go())


def test_the_wake_is_a_turn_authored_like_a_reminder(monkeypatch):
    from neo.web.routes import tasks as t
    posted: list[dict] = []
    monkeypatch.setattr(t, "_run_composer_message", lambda **kw: posted.append(kw) or {})

    class Store:
        def get_task(self, n):
            return {"task_number": n, "owner_email": "Owner@x.test"} if n == 1 else None

        def list_vulcan_messages(self, n, since_id=0):
            return [{"author": "owner@x.test", "kind": "message"}]

        def get_user(self, email):
            return {"role": "super_admin" if email == "owner@x.test" else "member"}

    class App:
        class state:
            store = Store()
    assert bs._wake_thread(App, 1, "owner@x.test", "hi") is True
    assert posted[-1]["author"] == "reminder" and posted[-1]["origin"] == "reminder"
    assert posted[-1]["body"] == "hi" and posted[-1]["task"]["task_number"] == 1
    assert posted[-1]["principal"] == "owner@x.test"
    assert posted[-1].get("run_brain", True) is True
    assert bs._wake_thread(App, 1, "guest@x.test", "hi") is True
    # Never authored as a person (that made the guest the speaker), and never
    # escalated to the owner's turn either: it runs AS the guest, via the
    # row's principal.
    assert posted[-1]["author"] == "reminder"
    assert posted[-1]["principal"] == "guest@x.test"
    assert bs._wake_thread(App, 2, "owner@x.test", "hi") is False
    assert len(posted) == 2


def test_client_background_sends_the_flag_and_does_not_wait(monkeypatch):
    from neo.domain import social_browser as sb
    seen: dict = {}

    class R:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"ok": True, "background": True}).encode()

    def fake_urlopen(req, timeout=None):
        seen["body"] = json.loads(req.data.decode())
        seen["timeout"] = timeout
        return R()
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("NEO_TURN_TOKEN", "t")
    out = sb.pane_pilot(TASK, "Sign in", background=True, deadline_s=300,
                        wait_for_control=120)
    assert out["background"] is True and seen["body"]["background"] is True
    assert seen["timeout"] <= 30
    sb.pane_pilot(TASK, "Sign in", deadline_s=300)
    assert "background" not in seen["body"] and seen["timeout"] >= 300


def test_the_prompt_says_background(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "p.db"))
    from neo.core import shared_prompts as sp
    web = sp.build_web_prompt(user="alex@example.com", include_time=False)
    assert "background=True" in web and "keep talking" in web
