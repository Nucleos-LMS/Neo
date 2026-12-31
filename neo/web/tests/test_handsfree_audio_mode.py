"""Audio-mode updates to hands-free.

Three asks, three gates:
  1. A hands-free toggle in the thread header, beside the steering wheel,
     that starts the mode LISTENING (no playback of the backlog).
  2. An audible receipt when a spoken "send" dispatches (sent.wav earcon).
  3. Listening survives the screen/tab going away: a timer-based engine loop
     (rAF freezes in background tabs) plus a screen wake lock for the session.

Deliberately Python over the TSX source, same as test_home_a11y.py:
web has no JS test runner, and these are presence/shape assertions.
Run with ECHO_ALLOW_ANY_BRANCH=1 on a selfmod branch.
"""
from __future__ import annotations

import wave
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_PROVIDER = _REPO / "web" / "src" / "components" / "HandsFreeProvider.tsx"
_HEADER = _REPO / "web" / "src" / "components" / "TaskHeader.tsx"
_LIB = _REPO / "web" / "src" / "lib" / "handsFree.ts"
_CHIME = _REPO / "web" / "public" / "sent.wav"


def test_sent_chime_ships_and_is_a_real_short_wav():
    assert _CHIME.exists(), "public/sent.wav missing — the send receipt is silent"
    with wave.open(str(_CHIME), "rb") as w:
        secs = w.getnframes() / float(w.getframerate())
    # An earcon, not a jingle: must land fast and never read as speech to the
    # VAD when capture resumes.
    assert 0.05 < secs < 1.5, f"sent.wav is {secs:.2f}s — not an earcon"


def test_provider_plays_the_chime_after_a_send():
    code = _PROVIDER.read_text()
    # Now the earcon lives in lib/sentChime and plays
    # through Web Audio on the mic's running context, never on the shared TTS
    # element (a resumed read aborted it within ~2ms of nearly every send).
    assert "playSentChime(" in code, "provider never plays the sent chime"
    chime = (_REPO / "web" / "src" / "lib" / "sentChime.ts").read_text()
    assert "sent.wav" in chime and "SENT_SRC" in chime


def test_engine_loop_is_a_timer_not_raf():
    """requestAnimationFrame freezes in a hidden tab, which silently killed
    listening when the screen went away — the loop must be timer-driven."""
    code = _PROVIDER.read_text()
    # Call sites, not prose — the provider's comment explaining WHY it is not
    # rAF may name the API.
    assert "requestAnimationFrame(" not in code, (
        "hands-free engine is back on rAF — listening dies in background tabs"
    )
    assert "setTimeout" in code


def test_session_holds_a_screen_wake_lock():
    code = _PROVIDER.read_text()
    assert "wakeLock" in code, "no wake lock — the phone screen sleeps mid-session"
    # Re-acquired on return: wake locks auto-release when the page hides.
    assert "visibilitychange" in code


def test_header_has_a_listen_first_toggle():
    code = _HEADER.read_text()
    assert "HandsFreeToggle" in code
    assert "startListening" in code, "header toggle must arm listen-first, not playback"
    # A real toggle: state exposed to AT, and it must also END a session that
    # was armed from a message's play button.
    assert 'aria-pressed' in code
    lib = _LIB.read_text()
    assert "startListening" in lib, "HandsFree context type lacks startListening"


def test_listen_first_skips_the_backlog():
    """begin(null) marks every existing item spoken — the header toggle must
    never start reading forty old messages at you."""
    code = _PROVIDER.read_text()
    assert "startListening" in code
    assert "begin(null)" in code
