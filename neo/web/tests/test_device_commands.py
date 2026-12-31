"""Neo can recover a Mac's bridge browser without anyone at the Mac.

Avery's Mac mini: the bridge Chrome crash-looped on SIGABRT for
17 hours and the only fix was a person at the keyboard. Desktop app 0.8.8
takes three recovery commands on its heartbeat reply (restart_browser,
reset_browser_profile, relaunch_app); this is the server half: the owner
queues one, the next beat carries it down exactly once, and the device
reports how it went and how its self-heal is doing.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web.tests.test_device_identity import (  # noqa: E402,F401
    HARP, ALEX, _login, app, client, env,
)
from neo.web.tests.test_device_update_prompt import (  # noqa: E402
    _beat, _pair, published,  # noqa: F401
)


def _cmd(client, label="Air", **body):
    return client.post(f"/api/desktop/devices/{label}/command", json=body)


def test_a_command_rides_the_next_beat_exactly_once(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.8.8")
    r = _cmd(client, cmd="restart_browser")
    assert r.status_code == 200, r.text
    cid = r.json()["id"]
    first = _beat(client, tok, version="0.8.8")
    assert first["command"] == {"id": cid, "cmd": "restart_browser", "args": {}}
    assert "command" not in _beat(client, tok, version="0.8.8")


def test_reset_carries_only_the_full_flag(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.8.8")
    assert _cmd(client, cmd="reset_browser_profile",
                args={"full": True, "rm": "/"}).status_code == 200
    assert _beat(client, tok, version="0.8.8")["command"]["args"] == {"full": True}


def test_unknown_commands_are_refused(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    _beat(client, _pair(client), version="0.8.8")
    r = _cmd(client, cmd="rm_rf")
    assert r.status_code == 400 and r.json()["error"] == "unknown_command"


def test_an_old_app_is_told_to_update_first(client, app, env, published):
    """0.8.5 would silently ignore the command; say so and say what works."""
    _login(client, app, ALEX, role="super_admin")
    _beat(client, _pair(client), version="0.8.5")
    r = _cmd(client, cmd="restart_browser")
    assert r.status_code == 409
    body = r.json()
    assert body["error"] == "app_too_old" and body["min_version"] == "0.8.8"


def test_i_cannot_command_someone_elses_mac(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.8.8")
    _login(client, app, HARP)
    r = _cmd(client, cmd="relaunch_app")
    assert r.status_code == 404 and r.json()["error"] == "not_your_device"
    _login(client, app, ALEX, role="super_admin")
    assert "command" not in _beat(client, tok, version="0.8.8")


def test_signed_out_callers_are_refused(client, app, env, published):
    assert _cmd(client, cmd="restart_browser").status_code == 401


def test_recovery_and_the_result_reach_the_web_app(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.8.8")
    cid = _cmd(client, cmd="restart_browser").json()["id"]
    _beat(client, tok, version="0.8.8")
    _beat(client, tok, version="0.8.8",
          bridge={"running": True, "recovery": {
              "state": "recovering", "failures": 4, "step": "clear-locks",
              "steps": ["clear-locks"], "reason": "signal=SIGABRT" * 100,
              "retryInSecs": 20, "junk": "x"}},
          command={"id": cid, "cmd": "restart_browser", "ok": True,
                   "error": None, "at": 1765600000000})
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["commands_supported"] is True
    rec = dev["bridge_recovery"]
    assert rec["failures"] == 4 and rec["step"] == "clear-locks"
    from neo.core import devices as dv
    assert "junk" not in rec and len(rec["reason"]) <= dv._ERROR_CLIP
    assert dev["command_result"]["id"] == cid and dev["command_result"]["ok"] is True


def test_force_update_is_carried_for_a_same_version_relaunch(client, app, env, published):
    published("0.8.8")
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.8.8")
    r = client.post("/api/desktop/devices/Air/update?force=1")
    assert r.status_code == 200, r.text
    assert r.json().get("force") is True
    assert _beat(client, tok, version="0.8.8")["update_now"].get("force") is True


def test_a_turns_forced_update_is_asked_what_its_relaunch_is_asked(
        client, app, env, published, monkeypatch):
    """Forced, it relaunches the app and closes every signed-in tab."""
    published("0.8.9")
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.8.8")
    monkeypatch.setattr("neo.web.browser_broker_glue.from_turn", lambda r: True)
    for kw in ({"params": {"force": "1"}}, {"json": {"force": True}}):
        r = client.post("/api/desktop/devices/Air/update", **kw)
        assert r.status_code == 409 and r.json()["error"] == "human_tap_required"
    assert "update_now" not in _beat(client, tok, version="0.8.8")
    assert client.post("/api/desktop/devices/Air/update").status_code == 200    # the plain one stays free


def test_supports_commands_compares_versions():
    from neo.core import devices as dv
    assert dv.supports_commands("0.8.8") and dv.supports_commands("0.10.0")
    assert not dv.supports_commands("0.8.5") and not dv.supports_commands(None)


def test_neo_device_cli_is_registered():
    from tools import neo_cli
    assert "device" in neo_cli.SUBS
