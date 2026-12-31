"""Sharing a thread must update the shared-members chips immediately.

Sharing from a notification used to share the thread but leave the shared
members on the thread page unchanged until it was reopened.

Confirming a share card runs the share SERVER-side (routes/tasks.py
``_confirm_task_action`` -> ``store.share_task`` + the invite mail), but
ParticipantsRow fetched GET /api/tasks/<n>/participants once at mount and
confirming a card does not remount it. So the header kept rendering the
pre-share list: the UI disagreeing with the server about who can read the
thread, which is the one thing a sharing control must never do.

Deliberately Python over the TSX source, same as test_task_header_layout and
test_handsfree_audio_mode: web has no JS test runner and these are
wiring/shape assertions. Run with ECHO_ALLOW_ANY_BRANCH=1 on a selfmod branch.
"""
from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_SRC = _REPO / "web" / "src"
_ROW = _SRC / "components" / "live" / "ParticipantsRow.tsx"
_CHAT = _SRC / "pages" / "TaskChatPage.tsx"
_LIVE = _SRC / "lib" / "live.ts"

EVENT_NAME = "echo-participants-changed"


def test_the_change_signal_exists_and_carries_the_task():
    """One shared constant, not a stringly-typed name in three files."""
    code = _LIVE.read_text()
    assert f"PARTICIPANTS_CHANGED_EVENT = '{EVENT_NAME}'" in code, (
        "lib/live.ts no longer exports the participants-changed event name"
    )
    helper = code[code.index("export function announceParticipantsChanged"):]
    helper = helper[: helper.index("\n}")]
    body = helper[helper.index("{"):]  # past the signature, which names taskNumber
    assert "dispatchEvent" in body, "announceParticipantsChanged dispatches nothing"
    assert "detail" in body and "taskNumber" in body, (
        "the event must carry its task number in detail — an unaddressed event "
        "makes every open thread's row refetch on any share"
    )


def test_confirming_a_card_announces_the_change():
    """The share happens on confirm; the header has to hear about it."""
    code = _CHAT.read_text()
    assert "announceParticipantsChanged" in code, (
        "TaskChatPage no longer announces a participants change — approving a "
        "share card will leave the shared-members chips stale again"
    )
    handler = code[code.index("const handleConfirmAction"):]
    handler = handler[: handler.index("const handleDismissAction")]
    assert "await confirmAction(" in handler
    assert "announceParticipantsChanged(taskNumber)" in handler, (
        "the announcement left handleConfirmAction — it must fire on the "
        "confirm tap, which is what performs the share"
    )


def test_the_row_rereads_instead_of_trusting_its_mount_snapshot():
    """Mount-only fetch is the bug. The row must re-read on the announcement,
    on returning to the tab, and on a backstop tick for shares made outside
    this tab (an email reply that pulls someone onto the thread)."""
    code = _ROW.read_text()
    assert "PARTICIPANTS_CHANGED_EVENT" in code, (
        "ParticipantsRow stopped listening for the share announcement"
    )
    assert "window.addEventListener(PARTICIPANTS_CHANGED_EVENT" in code
    assert "window.removeEventListener(PARTICIPANTS_CHANGED_EVENT" in code, (
        "listener added without a matching cleanup — it leaks per mounted thread"
    )
    assert "visibilitychange" in code, (
        "no refresh on returning to the tab: a share approved on another "
        "device would stay invisible here"
    )
    # The backstop runs through the shared poll scheduler (lib/poll.ts,
    # Never overlapping, bounded, capped page-wide) — a bare
    # setInterval here would be the regression now.
    assert "startPoll(" in code and "PARTICIPANTS_POLL_MS" in code, (
        "the backstop poll is gone — the email/Slack/Teams auto-share paths "
        "cannot announce into this tab"
    )
    assert "setInterval" not in code, (
        "ParticipantsRow must poll through lib/poll.ts startPoll, not its own "
        "setInterval (during a provider outage, stacked polls starved the "
        "message box)"
    )
    # One fetch helper, reused by every trigger: a second inline
    # getParticipants() call is how one of the triggers silently stops
    # updating state.
    assert code.count("getParticipants(") == 1, (
        "more than one getParticipants call site in ParticipantsRow — keep the "
        "single `refresh` helper so every trigger updates the same state"
    )
