"""GET /api/browser-pane/{task}/badge — the header Browser button.

Origin, Avery: a background Pane Pilot run auto-started
a desktop browser for one task, stopped on a Google password page
(needs_human), and on his iPad there was NO way into that live session —
nothing in the task header, only text. "In core ui it shouldn't need the model
to emit a card to access the browser pane — button in header."

Proves, through the real router behind the real TurnTokenAuthMiddleware:
nothing open answers session=false; a running pilot reads ``neo``; a stopped
pilot with needs_human reads ``needs_you`` until a PERSON opens the pane (a
headless socket does not count); a thread-owned tab alone is a session with
its url; another requester never sees the pane; and the poll is a pure read —
it never touches the thread's tabs (so it can't keep the dead hand from firing).
"""
import asyncio
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.core import turn_principal as tp  # noqa: E402
from neo.web import pane_tabs as tabs  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_turn_drive import REQ, _app  # noqa: E402

TASK = 3695


@pytest.fixture
def env(monkeypatch):
    httpx = pytest.importorskip("httpx")
    monkeypatch.delenv("VULCAN_SESSION_SECRET", raising=False)
    monkeypatch.setenv("NEO_TURN_API_AUTH", "1")
    for d in (bs._BG_PILOTS, bs._PANES, bs._PANE_NOTES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PARKED, bs._LIVE_PANES, bs._HUMAN_SEEN):
        d.clear()
    tabs.clear()
    yield httpx
    for d in (bs._BG_PILOTS, bs._PANES, bs._PANE_NOTES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PARKED, bs._LIVE_PANES, bs._HUMAN_SEEN):
        d.clear()
    tabs.clear()


def _get(httpx, who=REQ):
    tok = tp.mint(TASK, who)

    async def go():
        transport = httpx.ASGITransport(app=_app(), client=("127.0.0.1", 50125))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            r = await c.get(f"/api/browser-pane/{TASK}/badge",
                            headers={"X-Neo-Turn-Token": tok})
            return r.status_code, r.json()
    return asyncio.run(go())


class _Viewer:
    """A person's pane socket (no ``headless`` flag)."""


def test_nothing_open_is_no_session(env):
    code, body = _get(env)
    assert code == 200
    assert body == {"ok": True, "session": False}


def test_running_pilot_reads_neo_driving(env):
    bs._BG_PILOTS[(TASK, REQ)] = {"id": "2d232bd9", "goal": "Sign in", "state": "running",
                                  "started": int(time.time())}
    code, body = _get(env)
    assert code == 200 and body["session"] is True
    assert body["state"] == "neo"
    assert body["pilot_run"] == {"id": "2d232bd9", "state": "running", "needs_human": None}


def test_stopped_pilot_needs_you_until_a_person_opens_the_pane(env):
    now = time.time()
    bs._BG_PILOTS[(TASK, REQ)] = {
        "id": "2d232bd9", "goal": "Sign in", "state": "failed", "started": int(now) - 30,
        "ended": int(now),
        "result": {"ok": False, "needs_human": "Google is asking for the password",
                   "final_url": "https://accounts.google.com/v3/signin/challenge/pwd"}}
    bs._note_pane(TASK, REQ, bs.WEB_PLATFORM, parked=True, runtime="desktop",
                  device="Owners-MacBook-Air.local", device_id="paired-air",
                  url="https://accounts.google.com/v3/signin/challenge/pwd")
    code, body = _get(env)
    assert body["session"] is True
    assert body["state"] == "needs_you"
    assert body["url"] == "https://accounts.google.com/v3/signin/challenge/pwd"
    assert body["runtime"] == "desktop" and body["device"] == "Owners-MacBook-Air.local"
    assert body["pilot_run"]["needs_human"].startswith("Google")

    # A headless (Neo-only) socket does not count as the person seeing it.
    bs._LIVE_PANES[(TASK, REQ)] = {"ws": bs._NullSocket(), "done": asyncio.Event()}
    assert _get(env)[1]["state"] == "needs_you"

    # A person's viewer socket: they are looking at it now.
    bs._LIVE_PANES[(TASK, REQ)] = {"ws": _Viewer(), "done": asyncio.Event()}
    bs._HUMAN_SEEN[(TASK, REQ)] = time.time() + 1
    assert _get(env)[1]["state"] == "you"

    # They closed it again: the stop has been seen, so it is idle, not needs_you.
    bs._LIVE_PANES.clear()
    assert _get(env)[1]["state"] == "idle"


def test_a_thread_tab_alone_is_a_session_and_the_poll_never_touches_it(env):
    rec = tabs.register(TASK, REQ, "T1", url="https://example.com/a", runtime="server")
    rec["touched_at"] = 123.0
    code, body = _get(env)
    assert body["session"] is True and body["state"] == "idle"
    assert body["url"] == "https://example.com/a"
    assert tabs.get(TASK, REQ, "T1")["touched_at"] == 123.0  # pure read


def test_another_requester_never_sees_the_pane(env):
    bs._BG_PILOTS[(TASK, REQ)] = {"id": "x", "state": "running", "started": 1}
    bs._note_pane(TASK, REQ, bs.WEB_PLATFORM, live=True, url="https://example.com/")
    tabs.register(TASK, REQ, "T1", url="https://example.com/")
    code, body = _get(env, who="intruder@example.com")
    assert code == 200
    assert body == {"ok": True, "session": False}


def test_unsafe_url_is_never_handed_to_the_client(env):
    bs._note_pane(TASK, REQ, bs.WEB_PLATFORM, live=True, url="javascript:alert(1)")
    tabs.register(TASK, REQ, "T1", url="javascript:alert(1)")
    body = _get(env)[1]
    assert body["session"] is True and body["url"] == ""


def test_human_viewer_socket_stamps_human_seen():
    # The stamp lives where every pane socket registers (_run_session); pin
    # that the guard is a headless check, so a NullSocket never stamps it.
    src = pathlib.Path(bs.__file__).read_text()
    assert 'if not getattr(ws, "headless", False):' in src
    assert "_HUMAN_SEEN[(int(task_number), requester)] = time.time()" in src
