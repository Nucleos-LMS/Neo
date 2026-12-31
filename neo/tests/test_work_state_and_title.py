"""Tests for the working-state ledger (work_state.py + turn_tool_log) and the
checkpoint-based thread namer (set_ai_title + turn_meta [TITLE:])."""
import os
import sys
import tempfile
from pathlib import Path

from neo.core import work_state  # noqa: E402
from neo.core.storage import Store  # noqa: E402


def _store():
    return Store(Path(tempfile.mktemp(suffix=".db")))


def _task(s):
    tn, _ = s.get_or_create_task(
        thread_ts="web-x", session_uuid="u1", conversation_id=None,
        local_task_id="web-x", user_message="New conversation", now=1000,
        task_kind="dm_claude",
    )
    return tn


# ---- work_state extraction -------------------------------------------------

def test_extract_targets_dedups_and_drops_targetless():
    rows = work_state.extract_targets([
        {"name": "Read", "input": {"file_path": "/a.py"}},
        {"name": "Read", "input": {"file_path": "/a.py"}},   # in-turn dup
        {"name": "Edit", "input": {"file_path": "/b.py"}},
        {"name": "WebFetch", "input": {"url": "https://x.com"}},
        {"name": "Bash", "input": {"command": "ls"}},        # no reuse target
    ])
    targets = [(r["tool_name"], r["target"]) for r in rows]
    assert ("Read", "/a.py") in targets
    assert targets.count(("Read", "/a.py")) == 1
    assert ("WebFetch", "https://x.com") in targets
    assert not any(t[0] == "Bash" for t in targets)


def test_build_state_block_classifies_read_vs_edited():
    s = _store()
    tn = _task(s)
    s.log_turn_tools(tn, "u1", 1001, [
        {"tool_name": "Read", "target": "/read_only.py", "input_hash": "h1"},
        {"tool_name": "Read", "target": "/later_edited.py", "input_hash": "h2"},
    ])
    s.log_turn_tools(tn, "u2", 1002, [
        {"tool_name": "Edit", "target": "/later_edited.py", "input_hash": "h3"},
    ])
    block = work_state.build_state_block(s, tn)
    assert "/read_only.py" in block
    assert "/later_edited.py" in block
    # read_only stays under "already read"; later_edited moves to "edited"
    read_section = block.split("edited/created")[0]
    assert "/read_only.py" in read_section
    assert "/later_edited.py" not in read_section


def test_build_state_block_empty_when_no_activity():
    s = _store()
    tn = _task(s)
    assert work_state.build_state_block(s, tn) == ""


def test_record_turn_fails_open_on_bad_store():
    # None store / no task → 0, never raises.
    assert work_state.record_turn(None, 1, "u", [{"name": "Read", "input": {}}], now=1) == 0


# ---- checkpoint namer ------------------------------------------------------

def test_set_ai_title_checkpoints_then_keeps_reviewing_at_doubling_counts():
    s = _store()
    tn = _task(s)
    s.set_ai_title(tn, "First", msg_count=2)      # checkpoint 1
    assert s.get_task(tn)["ai_title"] == "First"
    s.set_ai_title(tn, "NoChange", msg_count=2)    # no new checkpoint
    assert s.get_task(tn)["ai_title"] == "First"
    s.set_ai_title(tn, "Refined", msg_count=4)     # checkpoint 3
    assert s.get_task(tn)["ai_title"] == "Refined"
    s.set_ai_title(tn, "Twenty", msg_count=25)     # checkpoint 20
    s.set_ai_title(tn, "TooEarly", msg_count=39)   # 40 not reached → unchanged
    assert s.get_task(tn)["ai_title"] == "Twenty"
    s.set_ai_title(tn, "Forty", msg_count=40)      # doubling checkpoint 40
    assert s.get_task(tn)["ai_title"] == "Forty"
    s.set_ai_title(tn, "Still", msg_count=79)      # between 40 and 80 → unchanged
    assert s.get_task(tn)["ai_title"] == "Forty"
    s.set_ai_title(tn, "Eighty", msg_count=2858)   # every doubling since is a checkpoint
    assert s.get_task(tn)["ai_title"] == "Eighty"
    # 2858 reached the 2560 checkpoint; nothing moves until 5120.
    s.set_ai_title(tn, "Nope", msg_count=5119)
    assert s.get_task(tn)["ai_title"] == "Eighty"


def test_title_checkpoint_ladder():
    from neo.core.storage import Store
    assert [Store.title_checkpoint(n) for n in (0, 1, 2, 3, 19, 20, 39, 40, 80, 159, 160, 2858)] == \
        [0, 1, 1, 3, 10, 20, 20, 40, 80, 80, 160, 2560]


def test_lock_title_blocks_auto_namer_even_with_force():
    s = _store()
    tn = _task(s)
    s.lock_title(tn, "Human Name")
    s.set_ai_title(tn, "auto", msg_count=99, force=True)
    t = s.get_task(tn)
    assert t["ai_title"] == "Human Name"
    assert t["title_locked"] == 1


def test_turn_meta_extracts_title():
    from neo.web import turn_meta
    clean, tools, summary, title = turn_meta.extract(
        'Done.\n[TOOLS: github]\n[SUMMARY: did a thing]\n[TITLE: "Scoped Sudo For Neo."]'
    )
    assert clean == "Done."
    assert title == "Scoped Sudo For Neo"  # quotes + trailing period stripped
    assert tools == ["github"]
