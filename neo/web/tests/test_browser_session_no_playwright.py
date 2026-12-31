"""A Neo without Playwright must say so and stop the window retrying.

Releases before this change shipped without the library, and the window
showed "Connection dropped. Reconnecting..." forever instead of the reason.
"""
import asyncio
import json
import sys
from pathlib import Path

from neo.web.routes import browser_session as bs

ROOT = Path(__file__).resolve().parents[3]


class _WS:
    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        self.sent.append(json.loads(text))


class _SB:
    PLATFORMS = {"example": {"login_url": "https://example.invalid/login",
                              "label": "Example"}}


def test_missing_playwright_sends_terminal_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    ws = _WS()
    asyncio.run(bs._run_session(ws, "example", _SB()))
    errs = [m for m in ws.sent if m.get("t") == "error"]
    assert errs and errs[0]["retry"] is False
    assert "Settings > Updates" in errs[0]["msg"]


def test_release_requirements_include_playwright():
    lines = (ROOT / "requirements.txt").read_text().splitlines()
    assert any(l.strip().startswith("playwright") for l in lines)


def test_window_stops_on_terminal_error():
    js = (ROOT / "neo/web/static/browser_session.js").read_text()
    assert "msg.retry === false" in js
    assert "lastError" in js
