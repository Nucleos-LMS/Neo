"""Offer the update, and say why it hasn't happened by itself.

When a newer version is available the user should be prompted to click.

Why a prompt is needed: the desktop app DOES update itself, but it
defers while a window is open or the bridge Chrome has pages open — and a
LEAKED page defers it forever, so a Mac can sit on an old build
indefinitely while the fix is already published on this server.
From the web app the two states rendered identically: a version number and
nothing else. The server knew both halves — the version every beat reports and
the manifest it serves — and compared them nowhere.

So: the payload says a device is behind, says WHY it is holding, and a tap
leaves a command the next heartbeat carries down.
"""
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web.tests.test_device_identity import (  # noqa: E402,F401
    HARP, ALEX, _login, _pair_and_register, app, client, env,
)


@pytest.fixture
def published(monkeypatch, tmp_path):
    """Pin what this server publishes, without touching the real manifest
    (which is a deploy artifact and is not in the repo at all)."""
    from neo.core import devices as dv

    def _publish(version: str | None):
        path = tmp_path / "manifest.json"
        if version:
            path.write_text(json.dumps({"version": version}))
        elif path.exists():
            path.unlink()
        monkeypatch.setattr(dv, "DESKTOP_MANIFEST", path)

    _publish("0.5.1")
    return _publish


def _beat(client, token, **body):
    r = client.post("/api/desktop/register",
                    json={"secret": token, "cdp_url": "https://tunnel.example/cdp",
                          "label": "Air", **body})
    assert r.status_code == 200, r.text
    return r.json()


def _pair(client, label="Air"):
    r = client.post("/api/desktop/pair", json={"label": label})
    assert r.status_code == 200, r.text
    return r.json()["token"]


# --- is this Mac behind? -------------------------------------------------------

def test_a_device_on_an_old_build_is_marked_behind(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    _beat(client, _pair(client), version="0.5.0")
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["update_available"] is True
    assert dev["latest_version"] == "0.5.1"


def test_a_current_device_is_not_nagged(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    _beat(client, _pair(client), version="0.5.1")
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["update_available"] is False


def test_an_unknown_version_is_never_called_behind(client, app, env, published):
    """An app too old to report its version would otherwise be offered an
    update forever — and it is the one build that cannot accept the command."""
    _login(client, app, ALEX, role="super_admin")
    _beat(client, _pair(client))
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["update_available"] is False


def test_no_manifest_means_nothing_to_offer(client, app, env, published):
    published(None)
    _login(client, app, ALEX, role="super_admin")
    _beat(client, _pair(client), version="0.5.0")
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["update_available"] is False and dev["latest_version"] is None


def test_versions_compare_numerically_not_as_text(env, published):
    from neo.core import devices as dv
    assert dv.update_available_for("0.9.0", "0.10.0") is True, "0.10 > 0.9"
    assert dv.update_available_for("0.10.0", "0.9.0") is False


# --- why it hasn't updated itself ----------------------------------------------

def test_the_hold_reason_reaches_the_web_app(client, app, env, published):
    """THE bug: 'held behind 30 leaked tabs' and 'up to date' looked the
    same. The beat carries the app's own reason; the row prints it."""
    _login(client, app, ALEX, role="super_admin")
    _beat(client, _pair(client), version="0.5.0", update={
        "available": "0.5.1", "installing": False,
        "hold": "a browser run is using the bridge (30 tabs open)",
    })
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["update_hold"] == "a browser run is using the bridge (30 tabs open)"
    assert dev["updating"] is False


def test_a_sparse_beat_does_not_blank_what_we_know(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.5.0", update={"hold": "a Neo window is open"})
    _beat(client, tok, version="0.5.0")  # older app, or a beat without the key
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["update_hold"] == "a Neo window is open"


def test_the_stored_update_state_is_bounded(client, app, env, published):
    """The beat is authenticated but still remote input, and it lands in a
    file rewritten every 30 seconds."""
    _login(client, app, ALEX, role="super_admin")
    _beat(client, _pair(client), version="0.5.0",
          update={"hold": "x" * 5000, "junk": "y" * 5000})
    from neo.core import devices as dv
    raw = json.loads(dv._bridge_file().read_text())
    entry = next(iter(raw["devices"].values()))
    assert len(entry["update"]["hold"]) <= 300
    assert "junk" not in entry["update"]


# --- the tap -------------------------------------------------------------------

def test_the_tap_is_handed_to_the_next_heartbeat_exactly_once(
    client, app, env, published
):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.5.0")

    r = client.post("/api/desktop/devices/Air/update")
    assert r.status_code == 200, r.text
    assert r.json()["version"] == "0.5.1"

    first = _beat(client, tok, version="0.5.0")
    assert first.get("update_now", {}).get("version") == "0.5.1"
    # Redelivery would reinstall — and relaunch, taking the bridge down —
    # every 30 seconds for as long as the swap kept failing.
    second = _beat(client, tok, version="0.5.0")
    assert "update_now" not in second


def test_an_ordinary_beat_carries_no_command(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    assert "update_now" not in _beat(client, tok, version="0.5.0")


def test_i_cannot_update_someone_elses_mac(client, app, env, published):
    """Same scoping as unpair: resolved against the CALLER'S OWN devices, so
    a label collision across two people cannot restart the wrong machine."""
    _login(client, app, ALEX, role="super_admin")
    alex_tok = _pair(client)
    _beat(client, alex_tok, version="0.5.0")

    _login(client, app, HARP)
    r = client.post("/api/desktop/devices/Air/update")
    assert r.status_code == 404
    assert r.json()["error"] == "not_your_device"

    # And Alex's device was left alone: no command waiting for it.
    _login(client, app, ALEX, role="super_admin")
    assert "update_now" not in _beat(client, alex_tok, version="0.5.0")


def test_signed_out_callers_are_refused(client, app, env, published):
    assert client.post("/api/desktop/devices/Air/update").status_code == 401


def test_a_stale_command_expires_instead_of_firing_late(
    client, app, env, published, monkeypatch
):
    """A Mac that was asleep for a week must not relaunch itself the moment
    it wakes up because of a tap nobody remembers."""
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.5.0")
    assert client.post("/api/desktop/devices/Air/update").status_code == 200

    from neo.core import devices as dv
    later = time.time() + dv.UPDATE_REQUEST_TTL_SECS + 60
    monkeypatch.setattr(dv.time, "time", lambda: later)
    assert dv.pop_update_command(
        next(iter(json.loads(dv._bridge_file().read_text())["devices"]))
    ) is None


# --- a device that is not running ----------------------------------------------
# The button must not be DISABLED for an offline box. On an iPad a disabled
# button shows no tooltip, so a tap does nothing and reads as "remote update
# is broken". An offline tap queues for the app's next launch, for a day.

_START = time.time()


def _now():
    return _START


def _go_offline(monkeypatch, secs):
    from neo.core import devices as dv
    t = _START + secs
    monkeypatch.setattr(dv.time, "time", lambda: t)
    return dv


def test_an_offline_device_can_be_queued_and_updates_when_it_opens(
    client, app, env, published, monkeypatch
):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.5.0")
    quiet = 4 * 3600
    dv = _go_offline(monkeypatch, quiet)
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["online"] is False and dev["update_queued"] is False

    r = client.post("/api/desktop/devices/Air/update")
    assert r.status_code == 200, r.text
    assert r.json()["when"] == "next_launch"
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["update_queued"] is True  # survives a reload as "Queued"

    # Neo opens on the Mac 6 hours later: the first beat carries the command.
    t = _now() + quiet + 6 * 3600
    monkeypatch.setattr(dv.time, "time", lambda: t)
    first = _beat(client, tok, version="0.5.0")
    assert first.get("update_now", {}).get("version") == "0.5.1"
    assert client.get("/api/desktop/status").json()["devices"][0]["update_queued"] is False


def test_an_offline_tap_still_expires_after_a_day(
    client, app, env, published, monkeypatch
):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.5.0")
    dv = _go_offline(monkeypatch, 3600)
    assert client.post("/api/desktop/devices/Air/update").json()["when"] == "next_launch"
    later = _now() + 3600 + dv.OFFLINE_UPDATE_REQUEST_TTL_SECS + 60
    monkeypatch.setattr(dv.time, "time", lambda: later)
    assert dv.pop_update_command(
        next(iter(json.loads(dv._bridge_file().read_text())["devices"]))
    ) is None


def test_an_online_tap_keeps_the_short_window(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    _beat(client, _pair(client), version="0.5.0")
    r = client.post("/api/desktop/devices/Air/update")
    assert r.json()["when"] == "next_beat"
    from neo.core import devices as dv
    req = next(iter(json.loads(dv._bridge_file().read_text())["devices"].values()))["update_request"]
    assert req["ttl"] == dv.UPDATE_REQUEST_TTL_SECS
