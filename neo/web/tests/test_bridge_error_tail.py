"""A device's error survives the clip with its REASON attached.

WHAT BROKE (Alex's MacBook Air). The desktop app was taught to
send cloudflared's last lines on the heartbeat, precisely so a dead tunnel
could explain itself without anyone walking to the machine. The server then
kept ``[:300]`` of that — and cloudflared's first 300 characters are its
boilerplate greeting about account-less tunnels. The diagnostic built to say
WHY the tunnel died arrived truncated to the one part that says nothing, and
the bridge stayed unexplained for another day.

The reason is always LAST (the exit line), the error class is always FIRST.
A bound that keeps only the head is worse than no bound at all here.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.core import devices  # noqa: E402

ALEX = "alex@example.com"

# The real shape: a generic prefix, Cloudflare's long greeting, then the line
# that actually matters.
_GREETING = (
    "2026-09-20T20:21:48Z INF Thank you for trying Cloudflare Tunnel. Doing so, "
    "without a Cloudflare account, is a quick way to experiment and try it out. "
    "However, be aware that these account-less Tunnels have no uptime guarantee."
)
# cloudflared is chatty before it quits; the app ships its last 8 lines.
_CHATTER = " | ".join(
    f"2026-09-20T20:21:4{i}Z INF Requesting new quick Tunnel on trycloudflare.com... "
    f"(attempt {i}, edge ams{i}, protocol quic, no account configured)"
    for i in range(1, 6)
)
_REASON = "2026-09-20T20:21:49Z ERR failed to request quick Tunnel: 429 Too Many Requests"
_ERROR = (
    f"cloudflared exited before a tunnel URL appeared — {_GREETING} | "
    f"{_CHATTER} | {_REASON}"
)


def test_the_reason_survives_the_clip():
    """The tail is the whole point: without it the message is noise."""
    assert len(_ERROR) > devices._ERROR_CLIP, "sample must actually need clipping"
    out = devices._clip_error(_ERROR)
    assert _REASON in out, "the failure reason must never be the part dropped"


def test_the_error_class_survives_too():
    """Keep the head as well, so the row still names what broke."""
    out = devices._clip_error("cloudflared exited before a tunnel URL appeared — " + "x" * 5000)
    assert out.startswith("cloudflared exited before a tunnel URL appeared")


def test_a_long_error_is_still_bounded():
    """One noisy beat must not bloat the state file."""
    out = devices._clip_error("y" * 100_000)
    assert len(out) <= devices._ERROR_CLIP


def test_short_errors_pass_through_whole():
    assert devices._clip_error("cloudflared not found on PATH") == "cloudflared not found on PATH"


def test_no_error_clears_the_field():
    assert devices._clip_error(None) is None
    assert devices._clip_error("") is None


def test_the_beat_stores_the_reason(monkeypatch, tmp_path):
    """End to end: what a Mac sends is what the device row shows."""
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "tail-test.db"))
    monkeypatch.setattr(devices, "_grant_bridge_read", lambda p: None)

    devices.record_presence(
        "paired-test", label="Owners-MacBook-Air.local", owner_email=ALEX,
        bridge_running=True, bridge_error=_ERROR,
    )
    row = devices._load_bridge()["devices"]["paired-test"]
    assert _REASON in row["bridge_error"]
