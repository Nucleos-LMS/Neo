"""A bridge device whose Chrome stops drawing gets a NAME."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from neo.web import pane_frame_stall as pfs

SRC = (Path(__file__).resolve().parents[1] / "routes" / "browser_session.py").read_text()


@pytest.fixture(autouse=True)
def _clean():
    pfs._STALLS.clear()
    yield
    pfs._STALLS.clear()


def test_note_then_clear():
    assert not pfs.stalled("paired-x")
    pfs.note_stall("paired-x")
    assert pfs.stalled("paired-x")
    pfs.clear("paired-x")
    assert not pfs.stalled("paired-x")


def test_stall_expires():
    pfs.note_stall("paired-x", now=1000.0)
    assert pfs.stalled("paired-x", now=1000.0 + pfs.STALL_TTL - 1)
    assert not pfs.stalled("paired-x", now=1000.0 + pfs.STALL_TTL + 1)
    assert "paired-x" not in pfs._STALLS


def test_empty_device_is_never_stalled():
    pfs.note_stall(None)
    pfs.note_stall("")
    assert not pfs._STALLS
    assert not pfs.stalled(None)
    pfs.clear(None)  # no raise


def test_message_names_the_mac_not_the_user_suffix():
    msg = pfs.message("Owners-MacBook-Air.local · owneruser")
    assert "Owners-MacBook-Air.local" in msg
    assert "owneruser" not in msg
    assert "another device" in msg
    assert "—" not in msg and "–" not in msg
    assert "this device" in pfs.message(None)


def test_error_body_shape():
    b = pfs.error_body("Mac")
    assert b["ok"] is False and b["error"] == "no_frames" and "Mac" in b["msg"]


def test_bounded_times_out_fast():
    async def hang():
        await asyncio.sleep(30)

    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await pfs.bounded(hang(), 0.05)
        assert await pfs.bounded(asyncio.sleep(0, result=b"jpg"), 1) == b"jpg"

    asyncio.run(go())


# --- wiring in browser_session (source checks: the session body is a closure)

def test_screenshot_step_is_bounded_and_named():
    i = SRC.index('elif kind == "screenshot":')
    block = SRC[i:i + 2500]
    assert "_pfs.bounded(" in block
    assert "p.screenshot(" in block
    assert "_pfs.error_body(dev_label)" in block
    assert "_pfs.note_stall(dev_now)" in block


def test_starve_check_tells_the_viewer():
    i = SRC.index("async def _starve_check(")
    block = SRC[i:i + 2500]
    assert "bring_to_front()" in block
    assert "_pfs.STARVE_GRACE" in block
    assert '"t": "notice"' in block
    assert "_pfs.message(dev_label)" in block
    # surfacing comes first, the notice only after the grace
    assert block.index("bring_to_front()") < block.index("_pfs.STARVE_GRACE") < block.index('"t": "notice"')


def test_first_frame_clears_the_stall():
    i = SRC.index("def _on_frame(params: dict)")
    block = SRC[i:i + 900]
    assert "_pfs.clear(dev_now)" in block


def test_status_reports_the_stall():
    i = SRC.index('async def browser_pane_status(')
    block = SRC[i:i + 4000]
    assert "_pfs.stalled(" in block and '"frames_stalled"' in block


def test_import_is_wired():
    assert "from .. import pane_frame_stall as _pfs" in SRC
