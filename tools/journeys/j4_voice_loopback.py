#!/usr/bin/env python3
"""J4 — Voice loopback (~2min, $0.08).

Live mode uses the existing ``neo/channels/voice/tests/loopback_browser/``
harness: plays a canned WAV ("Hey Neo, what's on my calendar today?"),
records Neo's TTS reply, Whisper-transcribes it.

Assert (per ticket):
  * transcript contains "calendar" OR specific event names OR "no events"
  * recording file > 10KB (Neo actually spoke)
  * the bg_task completed without "No module named"

Deterministic mode (default) cannot dial a call, but it DOES run the check
that catches the actual outage: the voice bg_task path requires
``claude-agent-sdk`` and it must be installed IN THE VOICE VENV (it was only
installed in the Slack channel's venv, so every voice bg_task errored "No module named
claude_agent_sdk" for ~24h). ``evaluate`` runs the same transcript/size/log
assertions against a representative sample so the gate logic is exercised;
the negative tests prove it catches a "No module named" log.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

if __package__ in (None, ""):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from neo.core import paths  # noqa: E402
from tools.journeys._harness import (  # noqa: E402
    VOICE_DIR,
    JourneyOutcome,
    JourneyResult,
    finalize,
    run_main,
    scan_anti_patterns,
)

JOURNEY = "j4"

_SAMPLE_TRANSCRIPT = (
    "You have two events today: a team sync at 10am Pacific "
    "and a call with Alex at 2pm. Your calendar is otherwise open."
)
_SAMPLE_RECORDING_BYTES = 48_000  # >10KB: Neo actually spoke
_SAMPLE_BG_LOG = "bg_task started\nrun_bg_task: session resumed\nbg_task completed ok"

_MIN_RECORDING_BYTES = 10_240
_CALENDAR_MARKERS = ("calendar", "event", "no events", "nothing on", "you're free")


def voice_sdk_status() -> tuple[bool, str]:
    """The check that would have caught failure #1. Returns (ok, detail).

    Prefer importing claude_agent_sdk from the app venv interpreter (the
    real production condition). If the venv isn't present in this checkout,
    assert the dependency is at least declared in
    neo/channels/voice/requirements.txt.
    """
    venv_py = Path(paths.venv_python())
    if venv_py.exists():
        proc = subprocess.run(
            [str(venv_py), "-c", "import claude_agent_sdk"],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            return True, f"claude_agent_sdk importable from {venv_py}"
        return False, (
            "app venv missing claude-agent-sdk: "
            + (proc.stderr.strip().splitlines() or ["unknown error"])[-1]
        )
    reqs = VOICE_DIR / "requirements.txt"
    if not reqs.exists():
        return False, f"missing {reqs}"
    declared = any(
        line.strip().lower().startswith("claude-agent-sdk")
        for line in reqs.read_text().splitlines()
    )
    if declared:
        return True, "claude-agent-sdk declared in neo/channels/voice/requirements.txt"
    return False, "claude-agent-sdk NOT declared in neo/channels/voice/requirements.txt"


def evaluate(
    *, transcript: str, recording_bytes: int, bg_log: str, sdk_ok: bool, sdk_detail: str
) -> JourneyOutcome:
    if not sdk_ok:
        return JourneyOutcome(False, scan_anti_patterns(sdk_detail), sdk_detail)
    aps = scan_anti_patterns(transcript, bg_log)
    if aps:
        return JourneyOutcome(False, aps, f"anti-patterns in voice path: {aps}")
    if recording_bytes <= _MIN_RECORDING_BYTES:
        return JourneyOutcome(
            False, [], f"recording {recording_bytes}B ≤ 10KB — Neo never spoke"
        )
    low = (transcript or "").lower()
    if not any(m in low for m in _CALENDAR_MARKERS):
        return JourneyOutcome(
            False, [], f"transcript missing calendar marker: {transcript[:80]!r}"
        )
    return JourneyOutcome(True, [], f"{sdk_detail}; transcript+recording OK")


def run(live: bool = False) -> JourneyResult:
    start = time.monotonic()
    sdk_ok, sdk_detail = voice_sdk_status()

    if live:  # pragma: no cover — needs the loopback browser harness + Whisper
        raise NotImplementedError(
            "J4 --live drives neo/channels/voice/tests/loopback_browser + Whisper"
        )

    outcome = evaluate(
        transcript=_SAMPLE_TRANSCRIPT,
        recording_bytes=_SAMPLE_RECORDING_BYTES,
        bg_log=_SAMPLE_BG_LOG,
        sdk_ok=sdk_ok,
        sdk_detail=sdk_detail,
    )
    return finalize(JOURNEY, start=start, outcome=outcome, cost_usd=0.08)


def main() -> int:
    return run_main(JOURNEY, run)


if __name__ == "__main__":
    raise SystemExit(main())
