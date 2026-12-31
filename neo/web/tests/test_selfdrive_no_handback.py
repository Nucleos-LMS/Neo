"""Autopilot is the owner's delegate: it never speaks for them.

Autopilot posts as the owner, so a line like "The device code is mine to enter,
I'll handle that" promises something the real owner never said. So do "only I
can type the password" and "I'll get someone with DNS access".

Contract:
 1. scrub_selfdrive_handback replaces any message that speaks for the human's
    own plans or takes Neo's work onto them with HANDBACK_NUDGE.
 2. Instructions to Neo pass byte-identical.
 3. The poller (one path ahead of both the park and the hands-free send)
    carries the NUDGE, never the handback, and audits
    ``selfdrive_handback_blocked``.
 4. The drafting rules say so (no "proceed with its best default" handback).
"""
from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from neo.web.routes import tasks as tasks_mod  # noqa: E402
from neo.web.selfdrive_guard import (  # noqa: E402
    HANDBACK_AUDIT_EVENT, HANDBACK_NUDGE, scrub_selfdrive_handback,
)


@pytest.mark.parametrize("handback", [
    # The core shapes.
    "The device code is mine to enter, I'll handle that.",
    "Only I can type the password, so leave that step.",
    "I'll get someone with DNS access to add the TXT record.",
    # Variants the model reaches for.
    "I’ll enter the code myself.",
    "I will sign in on my phone.",
    "I'm going to type the password now.",
    "That step is on me.",
    "Leave it to me from here.",
    "Hand it back to me when you hit the password page.",
    "I can handle the sign-in.",
])
def test_a_handback_is_replaced_by_the_push(handback):
    out, hits = scrub_selfdrive_handback(handback)
    assert out == HANDBACK_NUDGE
    assert hits


@pytest.mark.parametrize("instruction", [
    "Keep going: screenshot the pane and click Sign in.",
    "You drive the pane until you are blocked, then let me know what you tried.",
    "Use the vault entry for the Microsoft login and carry on.",
    "Go with the Acme Store quote.",
    "Take the sample item price.",
    "Wait for the gate check before touching the branch.",
    "",
])
def test_an_instruction_to_neo_passes_untouched(instruction):
    out, hits = scrub_selfdrive_handback(instruction)
    assert out == instruction
    assert hits == []


def test_the_nudge_itself_is_not_a_handback():
    out, hits = scrub_selfdrive_handback(HANDBACK_NUDGE)
    assert hits == [] and out == HANDBACK_NUDGE


def test_the_rules_forbid_speaking_for_the_user_and_accepting_handbacks():
    rules = tasks_mod.SELF_DRIVE_RULES
    assert "best default" not in rules           # the old handback rule
    assert "NEVER accept a handback" in rules
    assert "mine to enter" in rules              # the quoted example
    assert "first person AS THE USER" not in rules
    assert "delegate" in tasks_mod.SELF_DRIVE_ROLE


# -- the poller wires it in -------------------------------------------------

@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


class _App:
    def __init__(self, store):
        self.state = types.SimpleNamespace(store=store)


@pytest.fixture
def idle(monkeypatch):
    monkeypatch.setattr(tasks_mod, "_live_worker_ages", lambda n: [])


@pytest.fixture
def model_says(monkeypatch):
    box = {"text": "Go on."}
    monkeypatch.setattr(tasks_mod, "_self_drive_compose",
                        lambda task, rows, **kw: box["text"])
    return box


def _armed(store):
    n, _ = store.get_or_create_task(
        thread_ts=f"t-{time.time_ns()}", session_uuid="s", conversation_id=None,
        local_task_id=None, user_message="sign in", now=int(time.time()),
        task_kind="dm_claude", owner_email="alex@example.com",
    )
    for who, body in (("alex@example.com", "sign in to AKS"),
                      ("echo", "I'm stuck on the password page; it's yours.")):
        store.append_vulcan_message(task_number=n, author=who, source="vulcan",
                                    kind="message", body=body,
                                    now=int(time.time()))
    store.set_self_driving(n, enabled=True)
    return n


def test_a_handback_parks_as_the_push_and_is_audited(store, idle, model_says):
    n = _armed(store)
    model_says["text"] = "The device code is mine to enter, I'll handle that."
    assert tasks_mod.poll_self_driving(_App(store)) == 1
    drafts = [m for m in store.list_vulcan_messages(n, since_id=0)
              if (m.get("kind") or "") == "draft"]
    body = json.loads(drafts[-1]["draft_meta_json"])["body"]
    assert body == HANDBACK_NUDGE
    audit = store.list_turn_audit(event=HANDBACK_AUDIT_EVENT)
    assert len(audit) == 1 and audit[0]["task_number"] == n


def test_a_clean_instruction_parks_untouched_with_no_audit(store, idle, model_says):
    n = _armed(store)
    model_says["text"] = "Screenshot the pane and click Sign in."
    assert tasks_mod.poll_self_driving(_App(store)) == 1
    drafts = [m for m in store.list_vulcan_messages(n, since_id=0)
              if (m.get("kind") or "") == "draft"]
    assert json.loads(drafts[-1]["draft_meta_json"])["body"] == \
        "Screenshot the pane and click Sign in."
    assert store.list_turn_audit(event=HANDBACK_AUDIT_EVENT) == []
