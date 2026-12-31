"""A dropped socket must not throw away a half-finished sign-in.

A user connected a site, hit 2FA, left to approve the prompt on a phone, and
came back to "session closed". Three separate things made that
unrecoverable, and each is pinned here:

  1. Save only ever spoke over the websocket, so tapping it on a dead socket
     was a silent no-op — while the REST endpoint that does the same capture
     WITHOUT the stream sat unused.
  2. The client's entire recovery story was "Reload the page to try again".
  3. The dead session kept holding the one-at-a-time semaphore, so every
     reconnect bounced off "another live browser session is open".

Plus the teardown closed the login TAB on the user's own Chrome, deleting the
sign-in state that makes resuming possible in the first place.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import neo.web.routes.browser_session as bs  # noqa: E402

# Tests import the tree they live in (the promotion gate runs them in a
# detached worktree), so resolve the asset relative to THIS file.
_STATIC = Path(__file__).resolve().parents[3] / "neo" / "web" / "static" / "browser_session.js"


class _FakePage:
    def __init__(self, url: str, closed: bool = False):
        self.url = url
        self._closed = closed

    def is_closed(self) -> bool:
        return self._closed


def test_registrable_collapses_subdomains():
    assert bs._registrable("accounts.google.com") == "google.com"
    assert bs._registrable("photos.google.com") == "google.com"
    assert bs._registrable("localhost") == "localhost"


def test_adopts_the_sign_in_tab_across_hosts():
    # Mid-2FA the tab is on accounts.google.com, not the login URL's host —
    # matching the exact host would miss it exactly when it matters.
    pages = [_FakePage("https://example.com/x"),
             _FakePage("https://accounts.google.com/signin/v2/challenge")]
    got = bs._existing_login_tab(pages, "https://photos.google.com")
    assert got is pages[1]


def test_adoption_skips_closed_tabs_and_takes_the_newest():
    old = _FakePage("https://photos.google.com/a", closed=True)
    new = _FakePage("https://photos.google.com/b")
    assert bs._existing_login_tab([old, new], "https://photos.google.com") is new
    assert bs._existing_login_tab([old], "https://photos.google.com") is None


def test_adoption_ignores_unrelated_tabs():
    assert bs._existing_login_tab(
        [_FakePage("https://news.ycombinator.com/")], "https://photos.google.com"
    ) is None


# --- the client contract ----------------------------------------------------

def test_save_falls_back_to_the_rest_endpoint():
    js = _STATIC.read_text()
    assert "/api/browser-connect/" in js and "/save" in js, (
        "Save must work with no live socket — the REST capture is the fallback")
    assert "restSave" in js


def test_client_reconnects_instead_of_telling_you_to_reload():
    js = _STATIC.read_text()
    assert "scheduleReconnect" in js
    assert "Reload the page to try again" not in js


# --- the semaphore ----------------------------------------------------------

class _FakeWS:
    def __init__(self, user: str, app=None):
        self.session = {"user": user}
        self.headers: dict[str, str] = {}  # a real WebSocket always has headers (no Origin here)
        self.query_params: dict[str, str] = {}
        self.app = app
        self.sent: list[str] = []
        self.closed = asyncio.Event()
        self.application_state = bs.WebSocketState.CONNECTED

    async def accept(self):
        return None

    async def send_text(self, text: str):
        self.sent.append(text)

    async def close(self):
        self.application_state = bs.WebSocketState.DISCONNECTED
        self.closed.set()


@pytest.fixture
def stub_platform(monkeypatch):
    class _SB:
        PLATFORMS = {"demo": {"login_url": "https://demo.example/login",
                              "label": "Demo"}}
    monkeypatch.setattr(bs, "_social_browser", lambda: _SB())
    bs._LIVE["user"], bs._LIVE["ws"] = None, None
    yield
    bs._LIVE["user"], bs._LIVE["ws"] = None, None




@pytest.mark.asyncio
async def test_owner_reconnect_takes_the_slot_back(monkeypatch, stub_platform):
    # A session that outlives its socket used to hold the gate forever.
    async def fake_run(ws, *a, **k):
        await ws.closed.wait()

    monkeypatch.setattr(bs, "_run_session", fake_run)
    first = _FakeWS("alex@example.com")
    t1 = asyncio.create_task(bs.browser_session_ws(first, "demo"))
    for _ in range(50):
        if bs._LIVE.get("ws") is first:
            break
        await asyncio.sleep(0.01)
    assert bs._SESSION_GATE.locked()

    second = _FakeWS("alex@example.com")
    t2 = asyncio.create_task(bs.browser_session_ws(second, "demo"))
    for _ in range(200):
        if bs._LIVE.get("ws") is second:
            break
        await asyncio.sleep(0.01)
    await asyncio.wait_for(t1, timeout=2)
    assert "busy" not in "".join(second.sent)
    assert bs._LIVE.get("ws") is second
    await second.close()
    await asyncio.wait_for(t2, timeout=2)


@pytest.mark.asyncio
async def test_someone_elses_session_is_still_refused(monkeypatch, stub_platform):
    async def fake_run(ws, *a, **k):
        await ws.closed.wait()

    monkeypatch.setattr(bs, "_run_session", fake_run)
    monkeypatch.setattr(bs, "_TAKEOVER_WAIT_SECS", 0.2)
    first = _FakeWS("alex@example.com")
    t1 = asyncio.create_task(bs.browser_session_ws(first, "demo"))
    for _ in range(50):
        if bs._LIVE.get("ws") is first:
            break
        await asyncio.sleep(0.01)

    other = _FakeWS("finley@example.com")
    await bs.browser_session_ws(other, "demo")
    assert "busy" in "".join(other.sent)
    assert not first.closed.is_set(), "another person must never evict a live session"
    await first.close()
    await asyncio.wait_for(t1, timeout=2)


# App runs need the dedicated sandbox user; CI has none.
pytestmark = pytest.mark.usefixtures("sandbox_user")
