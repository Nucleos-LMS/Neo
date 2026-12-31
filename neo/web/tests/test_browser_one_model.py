"""One browser: the tab a worker drives IS the tab the user opens.

A worker's browser and the browser a user can open must be one and the same.
The failure: a job was driving a site in the SERVER browser
(``neo pane goto/type/click --task 12``); the needs-you
card's "Open browser" and the header button opened the pane with only a URL
and runtime=auto, Auto picked the user's Mac (a remembered desktop pick, not drawing
frames), and the pane sat on "Opening cloud.example.com… / Connecting…"
while the job kept driving a tab nobody could see.

Pinned here:
1. A1: the badge and the pilot's stop message carry the worker's TAB id, and
   the pane socket accepts ``?tab=`` — only the requester's own tab in this
   thread; another person's or an unknown id is ignored.
2. A2: Auto follows the thread's tab into the SERVER browser just as it
   already followed a desktop tab; a PARKED server pane still counts as the
   task's browser in ``_task_device``; and the server-slot gate agrees.
3. A3: with no tab given, a pane opened while Neo's headless session is
   driving binds to THAT session's tab (one browser, not a second one).
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web import pane_tabs as tabs  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402

ME = "owner@example.com"
OTHER = "intruder@example.com"
TASK = 3695


@pytest.fixture(autouse=True)
def clean():
    stores = (bs._BG_PILOTS, bs._PANES, bs._PANE_NOTES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PARKED, bs._LIVE_PANES, bs._HUMAN_SEEN)
    for d in stores:
        d.clear()
    tabs.clear()
    yield
    for d in stores:
        d.clear()
    tabs.clear()


def _headless_driver(tab_id: str, who: str = ME) -> dict:
    drv = {"requester": who, "ws": bs._NullSocket(), "tab": lambda: tab_id,
           "platform": bs.WEB_PLATFORM}
    bs._PANE_DRIVERS[TASK] = drv
    bs._PANE_SESSIONS[(TASK, bs.WEB_PLATFORM)] = drv
    return drv


class _Viewer:
    """A person's pane socket (no ``headless`` flag)."""


# --- A1: ?tab= is honoured, and only for the requester's own tab -----------

def test_tab_param_binds_the_requesters_own_thread_tab():
    tabs.register(TASK, ME, "E9295CA2", url="https://cloud.example.com/", runtime="server")
    want, runtime = bs._open_tab_for(TASK, ME, bs.WEB_PLATFORM, "Alex's Mac mini", "E9295CA2")
    # The tab names its browser: the runtime becomes auto, which follows it.
    assert (want, runtime) == ("E9295CA2", "auto")


def test_tab_param_for_someone_elses_tab_is_ignored():
    tabs.register(TASK, OTHER, "THEIRS", url="https://example.com/", runtime="server")
    assert bs._open_tab_for(TASK, ME, bs.WEB_PLATFORM, "auto", "THEIRS") == (None, "auto")
    # an unknown id: ignored too, the pane opens the way it would without it
    assert bs._open_tab_for(TASK, ME, bs.WEB_PLATFORM, "auto", "NOPE") == (None, "auto")


def test_tab_param_for_another_platform_is_ignored():
    tabs.register(TASK, ME, "SF1", url="https://login.salesforce.com/",
                  runtime="server", platform="salesforce")
    assert bs._open_tab_for(TASK, ME, bs.WEB_PLATFORM, "auto", "SF1") == (None, "auto")


def test_badge_names_the_tab_the_worker_is_driving():
    tabs.register(TASK, ME, "OLD", url="https://example.com/old", runtime="server")
    tabs.register(TASK, ME, "E9295CA2", url="https://cloud.example.com/tokens",
                  runtime="server", current=False)
    _headless_driver("E9295CA2")
    body = bs._pane_badge(TASK, ME)
    assert body["session"] is True
    assert body["tab"] == "E9295CA2"


def test_badge_falls_back_to_the_threads_current_tab():
    tabs.register(TASK, ME, "T1", url="https://example.com/a", runtime="server")
    assert bs._pane_badge(TASK, ME)["tab"] == "T1"


def test_pilot_stop_message_carries_its_tab():
    tabs.register(TASK, ME, "E9295CA2", url="https://cloud.example.com/", runtime="server")
    run = {"id": "r1", "goal": "Create a token", "tab": "E9295CA2",
           "result": {"ok": False, "needs_human": "The site wants a 2FA code",
                      "final_url": "https://cloud.example.com/tokens"}}
    text = bs._bg_pilot_wake_text(run)
    assert "Page: https://cloud.example.com/tokens" in text
    assert "Tab: E9295CA2" in text
    # a pilot that closed its own tab names no tab to open
    run["closed_tab"] = "failed"
    assert "Tab:" not in bs._bg_pilot_wake_text(run)


# --- A2: Auto follows a SERVER tab, not a remembered Mac --------------------

def test_parked_server_pane_is_still_the_tasks_browser():
    # An older desktop note (the Mac he used yesterday) and the worker's
    # server pane, now parked: the server pane is the newer, so it wins.
    bs._note_pane(TASK, ME, "acme", parked=False, live=False, runtime="desktop",
                  device_id="paired-0002")
    bs._PANE_NOTES[(TASK, "acme")]["updated_at"] = 1.0
    bs._note_pane(TASK, ME, bs.WEB_PLATFORM, parked=True, runtime="server")
    assert bs._task_device(ME, TASK) == "vps"


def test_needs_server_browser_follows_a_server_tab():
    rec = tabs.register(TASK, ME, "E9295CA2", url="https://x.example/", runtime="server")
    assert bs._needs_server_browser(ME, "auto", TASK, bs.WEB_PLATFORM, tab_rec=rec) is True


def test_run_session_auto_follows_a_server_tab_source():
    # The device pick in _run_session: a server tab sets tab_srv and skips
    # _device_for, the same way a desktop tab already pinned tab_dev.
    src = pathlib.Path(bs.__file__).read_text()
    assert '_tabs.dev_key(bound_rec) == "server"' in src
    assert "device = None if (resumed is not None or tab_srv) else _device_for(" in src
    assert bs._auto_reason("tab", None) == "this thread's tab is open there"


def test_ws_handler_passes_the_tab_through():
    src = pathlib.Path(bs.__file__).read_text()
    i = src.index("async def browser_session_ws(")
    body = src[i:i + 9000]
    assert 'ws.query_params.get("tab")' in body
    assert "start_url=start_url, want_tab=want_tab," in body
    # A clicked link's ?newtab=1 reaches the session too.
    assert "new_tab=new_tab)" in body


# --- A3: a pane opened while Neo drives lands on Neo's tab ------------------

def test_auto_without_tab_follows_the_live_headless_worker():
    tabs.register(TASK, ME, "MINE", url="https://example.com/", runtime="server")
    tabs.register(TASK, ME, "WORKER", url="https://cloud.example.com/",
                  runtime="server", current=False)
    _headless_driver("WORKER")
    assert bs._open_tab_for(TASK, ME, bs.WEB_PLATFORM, "auto", None) == ("WORKER", "auto")


def test_a_human_held_pane_is_not_the_workers():
    tabs.register(TASK, ME, "T1", url="https://example.com/", runtime="server")
    drv = _headless_driver("T1")
    drv["ws"] = _Viewer()
    assert bs._worker_tab(TASK, ME) is None
    assert bs._open_tab_for(TASK, ME, bs.WEB_PLATFORM, "auto", None) == (None, "auto")


def test_an_explicit_device_pick_is_not_overridden_by_the_worker():
    tabs.register(TASK, ME, "WORKER", url="https://example.com/", runtime="server")
    _headless_driver("WORKER")
    assert bs._open_tab_for(TASK, ME, bs.WEB_PLATFORM, "Alex's Mac mini", None) == (
        None, "Alex's Mac mini")


def test_another_requesters_worker_is_never_followed():
    tabs.register(TASK, OTHER, "THEIRS", url="https://example.com/", runtime="server")
    _headless_driver("THEIRS", who=OTHER)
    assert bs._worker_tab(TASK, ME) is None


def test_a_background_pilots_tab_is_the_workers_tab():
    tabs.register(TASK, ME, "PILOT", url="https://example.com/", runtime="server")
    bs._BG_PILOTS[(TASK, ME)] = {"id": "r", "state": "failed", "tab": "PILOT",
                                 "started": int(time.time())}
    assert bs._worker_tab(TASK, ME) == "PILOT"
    # a tab that no longer exists is not handed out
    bs._BG_PILOTS[(TASK, ME)]["tab"] = "GONE"
    assert bs._worker_tab(TASK, ME) is None


def test_badge_poll_is_still_a_pure_read():
    rec = tabs.register(TASK, ME, "T1", url="https://example.com/a", runtime="server")
    rec["touched_at"] = 123.0
    _headless_driver("T1")
    asyncio.run(asyncio.sleep(0))
    bs._pane_badge(TASK, ME)
    assert tabs.get(TASK, ME, "T1")["touched_at"] == 123.0


# --- A worker's goto can START the server browser ---------------------------

def test_a_blank_start_page_is_not_an_internal_address():
    # A goto with no pane opens the session on about:blank. Its
    # empty host reads as internal, so the server browser refused every
    # worker-started session; the guard now skips about:blank only.
    assert bs._host_is_internal("") is True  # the reason the exemption exists
    src = pathlib.Path(bs.__file__).read_text()
    i = src.index('"Internal and private network addresses can\'t be opened here."')
    guard = src[src.rindex("if web and not used_desktop", 0, i):i]
    assert 'login_url != "about:blank"' in guard
    assert bs._platform_info(None, bs.WEB_PLATFORM)["login_url"] == "about:blank"
