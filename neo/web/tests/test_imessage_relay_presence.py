"""The iMessage relay reports its own health, or the channel is a black box.

WHAT WAS BROKEN. Both halves of the iMessage channel had
shipped: the server records inbound texts and drains an approved outbox
(neo/web/routes/imessage.py), and the Mac app has polled chat.db since 0.3.0
(desktop/imessage.js). The store had nonetheless held ZERO messages the whole
time — and nothing anywhere could say why, because the relay's ``status()``
was consumed only by the Mac's own menu bar. From the server, three different
situations were one identical silence:

  * the relay is stopped,
  * macOS is denying chat.db (no Full Disk Access) — the relay already
    phrases that exact fix in ``lastError``, and it died on the Mac,
  * the relay is fine and nobody has texted.

Those need opposite responses, so the beat carries the relay's status now.
The invariants below are what keep that wire honest.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.core import devices  # noqa: E402

ALEX = "alex@example.com"
TCC_ERROR = (
    "Messages database not readable — grant Neo Full Disk Access "
    "(System Settings → Privacy & Security → Full Disk Access)."
)


def _presence(monkeypatch, tmp_path, **kw):
    creds = tmp_path / "creds"
    creds.mkdir(exist_ok=True)
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "im-test.db"))
    monkeypatch.setattr(devices, "_grant_bridge_read", lambda p: None)
    devices.record_presence(
        "paired-test", label="Owners-MacBook-Air.local", owner_email=ALEX, **kw
    )
    return devices._load_bridge()["devices"]["paired-test"]


def test_the_fix_text_survives_the_beat(monkeypatch, tmp_path):
    """The whole value of the relay's error is that it names the REMEDY.
    A beat that drops it leaves the owner with 'iMessage isn't working'."""
    row = _presence(monkeypatch, tmp_path, imessage={
        "running": True, "supported": True,
        "lastError": TCC_ERROR, "lastSyncAt": None,
    })
    assert "Full Disk Access" in row["imessage"]["lastError"]


def test_a_sparse_beat_does_not_blank_what_we_know(monkeypatch, tmp_path):
    """An older app sends no imessage key at all. Treating that as 'no relay'
    would make every pre-0.6.6 Mac look like a relay that had just stopped —
    the same false-negative the presence-only bridge beat exists to avoid."""
    _presence(monkeypatch, tmp_path, imessage={
        "running": True, "supported": True, "lastSyncAt": 1793130000000,
    })
    row = _presence(monkeypatch, tmp_path, imessage=None)
    assert row["imessage"]["running"] is True, "carried forward, not blanked"
    assert row["imessage"]["lastSyncAt"] == 1793130000000


def test_a_stopped_relay_is_recorded_as_stopped(monkeypatch, tmp_path):
    """The distinction the whole change is for: 'off' is a REPORTED state,
    and must not be confused with the absent key above."""
    row = _presence(monkeypatch, tmp_path, imessage={
        "running": False, "supported": True, "lastError": None,
    })
    assert row["imessage"]["running"] is False


def test_non_mac_devices_report_unsupported(monkeypatch, tmp_path):
    """Alex's Windows box has no Messages.app. 'unsupported' must not render
    as a broken relay someone goes looking for a fix to."""
    row = _presence(monkeypatch, tmp_path, imessage={
        "running": False, "supported": False,
    })
    assert row["imessage"]["supported"] is False


def test_a_noisy_beat_cannot_bloat_the_state_file(monkeypatch, tmp_path):
    """The beat is authenticated but still remote input, and it fires every
    30 seconds into a file every brain read touches."""
    row = _presence(monkeypatch, tmp_path, imessage={
        "running": True, "supported": True, "lastError": "z" * 50_000,
        "junk": "x" * 50_000,
    })
    assert len(row["imessage"]["lastError"]) <= 300
    assert "junk" not in row["imessage"], "unknown keys are dropped, not stored"


def test_garbage_in_the_slot_is_ignored(monkeypatch, tmp_path):
    row = _presence(monkeypatch, tmp_path, imessage={})
    assert row["imessage"] is None


def test_the_relay_status_reaches_the_listing(monkeypatch, tmp_path):
    """End to end: visible_devices is THE listing choke point. A field stored
    but not surfaced there reaches no UI and no turn of the brain."""
    _presence(monkeypatch, tmp_path, cdp_url="https://x.trycloudflare.com",
              imessage={"running": True, "supported": True,
                        "lastError": TCC_ERROR})
    # visible_devices lists what the devices TABLE knows; the real beat
    # upserts the row alongside recording presence (desktop_register).
    devices.upsert_device("paired-test", label="Owners-MacBook-Air.local",
                          owner_email=ALEX)
    devs = {d["device_id"]: d for d in devices.visible_devices(ALEX)}
    assert "paired-test" in devs, "fixture device must be visible to its owner"
    assert devs["paired-test"]["imessage"]["lastError"] == TCC_ERROR


# --- Liveness ---------------------------------------------------------------
# A relay can report running/no-error while Messages.app is signed into a
# different Apple account and chat.db gets no new rows. The beat carries the newest chat.db row and an IDS sign-in hint,
# and the listing turns them into a warning the Settings line shows.

import shutil  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402

DAY_MS = 86_400_000
HEALTHY = {"running": True, "supported": True, "lastError": None}


def test_liveness_fields_survive_the_beat(monkeypatch, tmp_path):
    row = _presence(monkeypatch, tmp_path, imessage={
        **HEALTHY, "newestMessageAt": 1797206400000, "signedIn": True,
    })
    assert row["imessage"]["newestMessageAt"] == 1797206400000
    assert row["imessage"]["signedIn"] is True


def test_liveness_fields_are_typed_not_coerced(monkeypatch, tmp_path):
    """A string "false" must not become a signed-in True, nor a junk date a
    warning. Unknown is dropped, i.e. absent."""
    row = _presence(monkeypatch, tmp_path, imessage={
        **HEALTHY, "newestMessageAt": "yesterday", "signedIn": "false",
    })
    assert "newestMessageAt" not in row["imessage"]
    assert "signedIn" not in row["imessage"]
    (tmp_path / "b").mkdir()
    row = _presence(monkeypatch, tmp_path / "b", imessage={
        **HEALTHY, "newestMessageAt": True, "signedIn": None,
    })
    assert "newestMessageAt" not in row["imessage"]


def test_liveness_carries_forward_when_a_beat_omits_it(monkeypatch, tmp_path):
    """The probes run every 5-10 min and are null right after an app restart;
    that beat must not erase the warning we already had."""
    _presence(monkeypatch, tmp_path, imessage={
        **HEALTHY, "newestMessageAt": 1797206400000, "signedIn": False,
    })
    row = _presence(monkeypatch, tmp_path, imessage={
        **HEALTHY, "lastSyncAt": 1797700000000,
    })
    assert row["imessage"]["newestMessageAt"] == 1797206400000
    assert row["imessage"]["signedIn"] is False
    assert row["imessage"]["lastSyncAt"] == 1797700000000
    # ...and a fresh value replaces it.
    row = _presence(monkeypatch, tmp_path, imessage={
        **HEALTHY, "newestMessageAt": 1797700000000, "signedIn": True,
    })
    assert row["imessage"]["newestMessageAt"] == 1797700000000
    assert row["imessage"]["signedIn"] is True


def test_the_six_silent_days_warn():
    now = 1797724800.0  # 2026-12-20T00:00Z
    im = {**HEALTHY, "newestMessageAt": int(now * 1000) - 6 * DAY_MS,
          "signedIn": True}
    assert devices.imessage_warning(im, now=now) == \
        "No new texts on this Mac for 6 days"


def test_under_three_days_is_quiet():
    now = 1797724800.0
    im = {**HEALTHY, "newestMessageAt": int(now * 1000) - 2 * DAY_MS - 1}
    assert devices.imessage_warning(im, now=now) is None


def test_signed_out_wins_over_staleness():
    now = 1797724800.0
    im = {**HEALTHY, "newestMessageAt": int(now * 1000) - 9 * DAY_MS,
          "signedIn": False}
    assert devices.imessage_warning(im, now=now) == "Messages not signed in"


def test_unknown_is_not_a_warning():
    """null sign-in and no newest row = can't tell; never cry wolf."""
    assert devices.imessage_warning({**HEALTHY}) is None
    assert devices.imessage_warning({**HEALTHY, "signedIn": None}) is None
    assert devices.imessage_warning(None) is None


def test_an_off_or_erroring_relay_keeps_its_own_message():
    stale = {"newestMessageAt": 1, "signedIn": False}
    assert devices.imessage_warning({**stale, "running": False,
                                     "supported": True}) is None
    assert devices.imessage_warning({**stale, **HEALTHY,
                                     "lastError": TCC_ERROR}) is None
    assert devices.imessage_warning({**stale, "running": True,
                                     "supported": False}) is None


def test_the_warning_reaches_the_listing(monkeypatch, tmp_path):
    _presence(monkeypatch, tmp_path, imessage={
        **HEALTHY, "newestMessageAt": int(time.time() * 1000) - 6 * DAY_MS,
        "signedIn": True,
    })
    devices.upsert_device("paired-test", label="Owners-MacBook-Air.local",
                          owner_email=ALEX)
    devs = {d["device_id"]: d for d in devices.visible_devices(ALEX)}
    assert devs["paired-test"]["imessage_warning"] == \
        "No new texts on this Mac for 6 days"


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_relay_liveness_node_suite():
    """The relay's pure helpers: Apple-epoch conversion, the `defaults read`
    sign-in parser, staleDays."""
    import re
    desktop = Path(__file__).resolve().parents[3] / "desktop"
    r = subprocess.run(
        [NODE, "--test", str(desktop / "test" / "imessage_liveness.test.js")],
        capture_output=True, text=True, timeout=120, cwd=str(desktop),
    )
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-4000:]
    assert int(re.search(r"# pass (\d+)", r.stdout).group(1)) >= 8
    assert re.search(r"# fail 0", r.stdout)
