"""A double tap in the right-pane browser must reach the page as a real
double-click (clickCount 2), so a remote desktop in the pane opens windows."""
import asyncio
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web.routes.browser_session import _dispatch_input  # noqa: E402


class _CDP:
    def __init__(self):
        self.sent = []

    async def send(self, method, params=None):
        self.sent.append((method, params))


def _count(msg):
    cdp = _CDP()
    asyncio.run(_dispatch_input(cdp, msg, 1000, 800))
    return cdp.sent[0][1]["clickCount"]


def test_default_single_click():
    assert _count({"t": "m", "a": "down", "nx": 0.5, "ny": 0.5}) == 1


def test_double_click_count_passes_through():
    assert _count({"t": "m", "a": "down", "nx": 0.5, "ny": 0.5, "c": 2}) == 2
    assert _count({"t": "m", "a": "up", "nx": 0.5, "ny": 0.5, "c": 2}) == 2


def test_count_is_clamped_and_garbage_safe():
    assert _count({"t": "m", "a": "down", "c": 99}) == 3
    assert _count({"t": "m", "a": "down", "c": "x"}) == 1
    assert _count({"t": "m", "a": "down", "c": -4}) == 1
