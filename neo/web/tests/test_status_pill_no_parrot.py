"""The live "Working on it" box never repeats a posted message.

~13s into a turn the box showed the first 140 chars of
the mid-turn reply already posted above it. Causes fixed here:
* api poll fell back to Neo's newest posted message when no progress row existed;
* ProgressRowWriter.text() / ActivityLine.on_text() stored the model's own text
  (the same text that is posted as a chat message) as the status.
The poll also maps every stored label onto plain words (no raw commands/paths).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.web.tests.test_api_chat import app, client, store, vulcan_env, _login  # noqa: E402,F401
from neo.web.tests.test_live_pill_never_blank import _seed_live  # noqa: E402

MID_TURN = ("Looking into the Slack allowlist now. I will read the bot config, then check "
            "how the poller handles an empty list before changing anything at all here.")


def _poll(client, n):
    page = client.get(f"/api/tasks/{n}/messages").json()
    if not page.get("is_live"):
        pytest.skip("seeded task not live in this store build")
    return page


def _msg(store, n, body, ts, kind="message"):
    store.append_vulcan_message(task_number=n, author="echo", source="vulcan", kind=kind,
                                body=body, now=ts)


def test_screenshot_case_mid_turn_reply_posted_no_progress_row(client, app, store):
    now = int(time.time()); _login(client, app)
    n = _seed_live(store, now=now)
    _msg(store, n, MID_TURN, now + 1)
    label = (_poll(client, n).get("activity") or {}).get("label") or ""
    assert label and label not in MID_TURN and MID_TURN[:40] not in label
    assert label == "Working on the next step"


def test_before_any_reply_it_says_reading_your_message(client, app, store):
    now = int(time.time()); _login(client, app)
    n = _seed_live(store, now=now)
    assert (_poll(client, n)["activity"] or {})["label"] == "Reading your message"


def test_several_posted_messages_never_appear_in_the_box(client, app, store):
    now = int(time.time()); _login(client, app)
    n = _seed_live(store, now=now)
    posted = ["First I will check the calendar for the week.",
              "Found two conflicts; reading the invites next.",
              "Drafting the reply to the organiser now."]
    for i, b in enumerate(posted):
        _msg(store, n, b, now + 1 + i)
        label = (_poll(client, n)["activity"] or {})["label"]
        assert all(b2 not in label and label not in b2 for b2 in posted[: i + 1]), label


def test_progress_row_holding_posted_text_is_not_parroted(client, app, store):
    """Rows written by the old writer (the first 100 chars of the text)."""
    now = int(time.time()); _login(client, app)
    n = _seed_live(store, now=now)
    _msg(store, n, MID_TURN, now + 1)
    _msg(store, n, f"⏳ Working — {MID_TURN[:100]}", now + 2, kind="progress")
    assert (_poll(client, n)["activity"] or {})["label"] == "Writing a reply"


@pytest.mark.parametrize("stored,plain", [
    ("⏳ Working — step 4 · 20s — Bash: cat /etc/secret_token", "Running a command"),
    ("⏳ Working — step 2 · 5s — Read: app/creds.json", "Reading a file"),
    ("⏳ Working — using mcp__claude_ai_Gmail__search_threads", "Using Gmail"),
    ("⏳ Working — using ToolSearch", "Finding the right tool"),
    ("⏳ Working — 3s — thinking", "Thinking it through"),
    ("⏳ Working — step 3 · 9s — Gmail search threads", "Using Gmail"),
    # prose that merely looks like "<Word> <words>:" is never mistaken for a tool
    ("⏳ Working — Found it: an empty list means deny everyone.", "Writing a reply"),
    ("⏳ Working — Checking the calendar: two conflicts", "Writing a reply"),
])
def test_tool_steps_are_plain_words_without_commands_or_paths(client, app, store, stored, plain):
    now = int(time.time()); _login(client, app)
    n = _seed_live(store, now=now)
    _msg(store, n, stored, now + 2, kind="progress")
    label = (_poll(client, n)["activity"] or {})["label"]
    assert label == plain and "/" not in label and "secret" not in label


def test_progress_row_from_an_earlier_turn_does_not_leak(client, app, store):
    now = int(time.time()); _login(client, app)
    n = _seed_live(store, now=now)
    _msg(store, n, "⏳ Working — using Gmail", now - 900, kind="progress")
    assert (_poll(client, n)["activity"] or {})["label"] == "Reading your message"


class _Store:
    def __init__(self): self.rows = []
    def append_vulcan_message(self, **kw): self.rows.append(kw); return len(self.rows)
    def update_vulcan_message_body(self, mid, body): self.rows[mid - 1]["body"] = body


def test_writer_text_does_not_store_the_models_words():
    from neo.core.progress_rows import ProgressRowWriter
    st = _Store(); w = ProgressRowWriter(st, 5)
    w.text(MID_TURN)
    assert MID_TURN[:30] not in st.rows[0]["body"]
    assert st.rows[0]["body"].endswith("Writing a reply")


def test_activity_line_text_does_not_store_the_models_words():
    from neo.core.activity_line import ActivityLine
    line = ActivityLine(now=0).on_text(MID_TURN, now=3)
    assert MID_TURN[:30] not in line and "writing a reply" in line
