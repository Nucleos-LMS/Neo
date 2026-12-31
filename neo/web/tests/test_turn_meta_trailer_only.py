"""The metadata trailer is parsed only at the END of a reply.

A reply explained the trailer syntax in an inline code
span; the whole-text regex took the example's "…" as the thread title and cut
the example out of the visible sentence. These pin the trailing-block rule,
the punctuation-only title guard, and that every surface shares one parser.
"""
import tempfile
from pathlib import Path

from neo.core import turn_trailer
from neo.web import turn_meta

ROOT = Path(__file__).resolve().parents[3]

# The exact shape of the reply that broke the title.
PROSE = ("Also hides Neo's own `[TITLE: …]` / `[TOOLS: …]` trailer lines "
         "on finished tiles.")
TRAILER = ("[TOOLS: github]\n[SUMMARY: Building the per-task worker panel]\n"
           "[TITLE: Per-Task Worker Panel]")


def test_prose_mention_plus_real_trailer_keeps_real_title_and_prose():
    clean, tools, summary, title = turn_meta.extract(PROSE + "\n\n" + TRAILER)
    assert title == "Per-Task Worker Panel"
    assert clean == PROSE  # the mention survives, untouched
    assert tools == ["github"]
    assert summary == "Building the per-task worker panel"


def test_prose_mention_alone_is_not_metadata():
    clean, tools, summary, title = turn_meta.extract(PROSE)
    assert (clean, tools, summary, title) == (PROSE, [], None, None)


def test_marker_line_mid_reply_is_prose():
    text = "Here is the shape:\n[TITLE: Example]\nthen more prose."
    clean, _t, _s, title = turn_meta.extract(text)
    assert title is None
    assert clean == text


def test_code_fenced_mention_is_prose():
    fenced = ("The trailer looks like:\n```\n[TOOLS: gmail]\n"
              "[TITLE: Example Name]\n```")
    clean, tools, _s, title = turn_meta.extract(fenced)
    assert title is None and tools == []
    assert clean == fenced
    # ... and with a real trailer after the fence, only the trailer goes.
    clean, tools, _s, title = turn_meta.extract(
        fenced + "\n\n[TOOLS: slack]\n[TITLE: Real Name]")
    assert title == "Real Name" and tools == ["slack"]
    assert clean == fenced


def test_punctuation_only_title_rejected():
    for bad in ("…", "...", "-", " — ", "\"\""):
        _c, _t, _s, title = turn_meta.extract(f"Hi.\n[TITLE: {bad}]")
        assert title is None, bad
    assert turn_meta.extract("Hi.\n[TITLE: Q3 2027]")[3] == "Q3 2027"


def test_normal_trailer_unchanged():
    clean, tools, summary, title = turn_meta.extract(
        'Done.\n[TOOLS: github, Google Calendar]\n[SUMMARY: did a thing]\n'
        '[TITLE: "Scoped Sudo For Neo."]')
    assert clean == "Done."
    assert title == "Scoped Sudo For Neo"
    assert tools == ["github", "calendar"]
    assert summary == "did a thing"


def test_trailer_order_cards_and_blank_lines_tolerated():
    card = '[DRAFT_CARD: {"type": "email", "draft_id": "d1", "body": "x [y]"}]'
    multi = ('[DRAFT_CARD: {"type": "progress",\n  "draft_id": "p1",\n'
             '  "feed": "f.json"}]')
    text = ("Body line.\n\n[TITLE: Name First]\n[SUMMARY: s]\n\n" + card
            + "\n[TOOLS: slack]\n" + multi + "\n\n")
    clean, tools, summary, title = turn_meta.extract(text)
    assert (title, summary, tools) == ("Name First", "s", ["slack"])
    import re
    # Cards stay for the card parsers; blank lines left between them are fine.
    assert re.sub(r"\n\s*\n", "\n", clean) == "Body line.\n" + card + "\n" + multi


def test_blocked_still_detected_and_prose_blocked_is_not():
    text = "Need your call.\n[TOOLS: slack]\n[BLOCKED: pick the vendor]"
    assert turn_meta.blocked_reason(text) == "pick the vendor"
    assert turn_meta.extract(text)[0] == "Need your call."
    assert turn_meta.blocked_reason(
        "Add a `[BLOCKED: …]` line when stuck.\n[TITLE: X]") is None


def test_trailer_only_reply_is_empty_for_runner():
    from neo.core import runner
    assert runner._substantive(TRAILER) == ""
    assert runner._substantive(PROSE + "\n" + TRAILER) == PROSE


def test_storage_rejects_meaningless_model_titles_not_human_ones():
    from neo.core.storage import Store
    s = Store(Path(tempfile.mktemp(suffix=".db")))
    tn, _ = s.get_or_create_task(
        thread_ts="web-t", session_uuid="u1", conversation_id=None,
        local_task_id="web-t", user_message="New conversation", now=1000,
        task_kind="dm_claude")
    s.set_provisional_title(tn, "…")
    assert not (s.get_task(tn)["ai_title"] or "")
    s.set_provisional_title(tn, "Early Name")
    s.set_ai_title(tn, "...", msg_count=2)
    assert s.get_task(tn)["ai_title"] == "Early Name"
    s.set_ai_title(tn, "Real Name", msg_count=2)
    assert s.get_task(tn)["ai_title"] == "Real Name"
    s.lock_title(tn, "-")  # a human rename is the human's call
    assert s.get_task(tn)["ai_title"] == "-"


def test_every_surface_shares_the_one_parser():
    """No whole-text trailer regex left on any surface."""
    import re
    pat = re.compile(r"TITLE\|TOOLS|TOOLS\|SUMMARY|SUMMARY\|TITLE")
    for rel in ("neo/web/turn_meta.py", "neo/core/runner.py",
                "neo/domain/triage.py", "neo/channels/email_channel.py",
                "neo/channels/slack/bot.py", "neo/web/routes/teams.py"):
        src = (ROOT / rel).read_text()
        assert not pat.search(src), f"{rel} carries its own trailer regex"
    from neo.channels import email_channel as ec
    from neo.domain import triage
    text = PROSE + "\n" + TRAILER
    assert ec._strip_turn_meta(text) == triage._strip_turn_meta(text) \
        == turn_trailer.strip(text) == PROSE
