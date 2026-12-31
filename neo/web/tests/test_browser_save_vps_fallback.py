"""Save in a VPS-hosted stream must not dead-end on "start the Neo app".

The case: kai.example@example.com connecting Salesforce. He
has never installed the Neo desktop app, so his streamed sign-in ran on the
VPS fallback browser inside ``_run_session``. He tapped Save and was told
"No computer of yours is reachable - start the Neo app on your Mac, then tap
Save again." There was no Mac app, the sign-in was not on a Mac, and there was
no way forward from the message.

Two independent defects produced it:

1. The socket Save is SLOW BY DESIGN. The server answers it only after
   ``_logged_in_hint`` navigates the platform's warm URL (20s timeout) and
   waits 1.5s for a client-side bounce to settle. The client's fallback
   watchdog was 10s, so it fired on a perfectly healthy save and raced the
   real answer with an HTTP duplicate.

2. That HTTP fallback (``POST /api/browser-connect/<platform>/save``) works by
   re-connecting to Chrome on a DEVICE OF THE USER'S. On a VPS-hosted stream
   no such device exists -- the cookies live in a headless Chromium owned by
   the very socket that was being bypassed -- so the route can only ever 409
   ``no_device_available``. Arming it there is arming a path with no success
   case, and its copy names a product the user does not have.

The window is the ONLY caller of that REST route, so "is it armed?" is purely
a client-side question, and the answer comes off the ``where`` field of the
ready frame -- the connection that was actually MADE, not the runtime asked
for.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT.parent))

import pytest

from neo.web.routes import browser_session as bs  # noqa: E402

_JS = (_ROOT.parents[1] / "neo" / "web" / "static" / "browser_session.js").read_text()
_PY = (_ROOT / "routes" / "browser_session.py").read_text()


def _probe_cost_ms() -> int:
    """What the server's own `_logged_in_hint` can cost, read from its source."""
    body = _PY.split("async def _logged_in_hint(")[1].split("\ndef ")[0]
    goto = int(re.search(r"page\.goto\([^)]*timeout=(\d+)", body, re.S).group(1))
    settle = int(re.search(r"wait_for_timeout\((\d+)\)", body).group(1))
    return goto + settle


def _watchdog_ms() -> int:
    return int(re.search(r"SAVE_WATCHDOG_MS\s*=\s*(\d+)", _JS).group(1))


# --- defect 1: the watchdog fired on a healthy save -------------------------

def test_save_watchdog_outlasts_the_servers_own_login_probe():
    # The fallback exists for a DEAD socket. If it can expire while a live
    # socket is still legitimately working, it is a duplicate-request
    # generator, not a safety net.
    assert _watchdog_ms() > _probe_cost_ms(), (
        f"watchdog {_watchdog_ms()}ms must outlast the "
        f"{_probe_cost_ms()}ms _logged_in_hint probe it is racing"
    )


def test_the_probe_really_is_slower_than_the_old_ten_second_watchdog():
    # Pins WHY this was a bug and not a tuning preference: the shipped value
    # was 10s against a probe that can take twice that.
    assert _probe_cost_ms() > 10000


def test_a_dead_socket_does_not_wait_out_the_whole_watchdog():
    # Lengthening the watchdog must not make a genuinely dropped stream slower
    # to report. onclose knows the save will never be answered.
    assert "savePending" in _JS
    onclose = _JS.split("ws.onclose = function")[1].split("ws.onerror")[0]
    assert "savePending" in onclose and "restSave()" in onclose, onclose
    assert "clearTimeout(saveWatchdog)" in onclose, onclose


# --- defect 2: the fallback was armed where it cannot succeed ---------------

def test_the_ready_frame_reports_server_for_the_vps_fallback():
    # The whole client fix keys off this contract.
    w = bs._where(False, None)
    assert (w["where"], w["device"], w["dev"]) == ("server", "", "server")
    assert bs._where(True, {"label": "Alex's MacBook"})["where"] == "device"


def test_client_records_where_from_the_ready_frame():
    assert re.search(r"sessionWhere\s*=\s*where", _JS)
    assert "showWhere(msg.where" in _JS


def test_rest_fallback_is_not_armed_for_a_server_hosted_stream():
    guard = _JS.split("function canRestSave()")[1].split("\n")[0]
    assert 'sessionWhere !== "server"' in guard, guard
    # ...and restSave actually consults it BEFORE issuing the fetch.
    body = _JS.split("function restSave() {")[1].split("\n  }")[0]
    assert body.index("canRestSave()") < body.index("fetch("), body


def test_a_server_hosted_stream_is_never_told_to_start_the_desktop_app():
    # Belt and braces for the 409 arriving anyway. The branch the user in the
    # incident hit must not be the one a server stream lands on.
    block = _JS.split('msg.error === "no_device_available"')[1].split(
        "} else if (msg.error)")[0]
    server_arm = block.split('sessionWhere === "server"')[1].split("} else if")[0]
    assert "Neo app" not in server_arm and "Mac" not in server_arm, server_arm
    assert "Save again" in server_arm, server_arm


def test_unknown_location_falls_back_to_the_servers_honest_detail():
    # No ready frame means we don't know where it would have run, so "your
    # Mac" is an assumption. The route's own 409 detail is the true line.
    assert "msg.detail" in _JS
    detail = _PY.split('"error": "no_device_available"')[1].split("status_code")[0]
    assert "register your" in detail.replace("\n", " ").replace('"', "")


def test_no_remaining_copy_blames_the_desktop_app_unconditionally():
    # Every mention of the desktop app in a failure message must sit behind a
    # check that this stream was actually running on a device.
    for line_no, line in enumerate(_JS.splitlines(), 1):
        if "setStatus(" not in line or "//" in line.split("setStatus(")[0]:
            continue
        stmt = "\n".join(_JS.splitlines()[line_no - 1:line_no + 6])
        if "Neo app" in stmt.split("err")[0]:
            ctx = "\n".join(_JS.splitlines()[max(0, line_no - 12):line_no + 6])
            assert "sessionWhere" in ctx, f"line {line_no}: {stmt}"


def test_the_start_the_app_line_says_mac_only_on_a_mac():
    line = re.search(r"var onMac = (.*);", _JS)
    assert '"on your " + (onMac ? "Mac" : "computer")' in _JS[line.end():line.end() + 250]
    mac = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
    cases = [(mac, 0, True), (mac, 5, False), ("Mozilla/5.0 (Windows NT 10.0)", 10, False),
             ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)", 5, False)]
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    for ua, touch, want in cases:
        nav = json.dumps({"userAgent": ua, "maxTouchPoints": touch})
        out = subprocess.run([node, "-p", f"((navigator) => {line.group(1)})({nav})"],
                             capture_output=True, text=True, check=True).stdout.strip()
        assert out == str(want).lower(), (ua, touch)


def test_the_no_browser_line_says_mac_only_on_a_mac():
    assert bs._computer_word("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)") == "Mac"
    for ua in ("Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Mozilla/5.0 (X11; Linux x86_64)",
               "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)", ""):
        assert bs._computer_word(ua) == "computer", ua
    assert 'f"{computer}, wait for Bridge ready' in _PY
