"""Card gates on external (Neo-loop) turns — Goal 2 step 4, layer 1.

What this pins: handed a forwarded message that names people by HANDLE, a
model may guess firstname.lastname@ addresses, or emit an outbound card
nobody asked for. A prompt rule alone does not stop either, so both are
enforced in code, at the loop's choke point:

(a) RECIPIENT RESOLUTION: every recipient on an outbound card must appear in
    this turn's context or a tool result; a constructed address is refused.
(b) UNREQUESTED OUTBOUND: an outbound card with no outbound intent in the ask
    is refused (conservatively: an explicit ask always passes).

refuse -> feedback naming what failed -> retry (budget CARD_GATE_RETRIES) ->
an honest withheld note, never a silent drop. ENFORCED on external turns,
AUDIT-ONLY on the Claude path, ECHO_CARD_GATES=0 kills both.
"""
import json
import logging
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import agent_loop  # noqa: E402


def _resp(content=None, tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"choices": [{"message": msg}]}


def _call(call_id, name, args):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def _card(**meta):
    return "[DRAFT_CARD: " + json.dumps(meta) + "]"


class _Transport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.payloads = []

    def __call__(self, spec, key, payload, timeout_sec):
        self.payloads.append(json.loads(json.dumps(payload)))
        if not self.responses:
            raise AssertionError("transport exhausted")
        return self.responses.pop(0)


@pytest.fixture
def armed(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    monkeypatch.delenv("ECHO_CARD_GATES", raising=False)
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    from neo.core import providers
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    return tmp_path


def _loop(ws, transport, monkeypatch, ask, system="BASE"):
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    return agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt=system, context_prompt=ask,
        workspace=ws, user="alex@example.com", store=object())


GOOD = "jane.roe@acme.com"
GUESS = "john.doe@acme.com"


# --- unit: the gate itself ----------------------------------------------------

def test_grounded_address_passes():
    g = agent_loop.CardGate(system_prompt="",
                            context_prompt=f"Draft a reply to Jane <{GOOD}>")
    text = "Here it is.\n\n" + _card(type="email", to=GOOD, body="hi", draft_id="d1")
    out, fb = g.review(text)
    assert fb is None and out == text
    assert g.decisions[-1]["verdict"] == "pass"


def test_guessed_address_refused_with_feedback_naming_it():
    g = agent_loop.CardGate(system_prompt="",
                            context_prompt="Email John Doe and Jane <jane.roe@acme.com> the notes")
    text = "Done.\n\n" + _card(type="email", to=[GOOD, GUESS], body="x", draft_id="d1")
    out, fb = g.review(text)
    assert fb is not None
    assert GUESS in fb and GOOD not in fb.split("refused:")[1].split("do not")[0]
    assert "[DRAFT_CARD" not in out and out == "Done."
    assert GUESS in g.withheld_note()


def test_explicit_draft_request_passes():
    g = agent_loop.CardGate(system_prompt="",
                            context_prompt=f"draft a reply to {GOOD} saying thanks")
    _, fb = g.review(_card(type="email", to=GOOD, body="thanks", draft_id="d"))
    assert fb is None


def test_unrequested_outbound_refused():
    g = agent_loop.CardGate(
        system_prompt="", context_prompt=f"what did {GOOD} think of the pilot?")
    out, fb = g.review("She liked it.\n\n" + _card(
        type="email", to=GOOD, body="hi", draft_id="d"))
    assert fb is not None and "did not ask for an outbound message" in fb
    assert out == "She liked it."


def test_short_yes_to_an_offer_passes():
    ctx = ("Prior conversation in this thread (oldest first), for context:\n\n"
           f"Echo: Want me to draft a reply to {GOOD}?\n\n"
           "---\nLatest message from Alex:\nyes please")
    g = agent_loop.CardGate(system_prompt="", context_prompt=ctx)
    _, fb = g.review(_card(type="email", to=GOOD, body="x", draft_id="d"))
    assert fb is None


def test_slack_names_and_phone_handles():
    g = agent_loop.CardGate(system_prompt="",
                            context_prompt="text Sarah at (415) 555-0100 and slack Jordan Example")
    _, fb = g.review(_card(type="imessage", handle="+14155550100", body="x",
                           draft_id="i1") + "\n" +
                     _card(type="slack", to="Jordan Example", body="y", draft_id="s1"))
    assert fb is None
    _, fb = g.review(_card(type="imessage", handle="+14155550199", body="x",
                           draft_id="i2"))
    assert fb is not None and "+14155550199" in fb


def test_non_outbound_and_sent_cards_are_untouched():
    g = agent_loop.CardGate(system_prompt="", context_prompt="what's new?")
    text = (_card(type="email", sent=True, message_id="AAMk", draft_id="m1")
            + "\n" + _card(type="thread", task=12, draft_id="thread-12"))
    out, fb = g.review(text)
    assert fb is None and out == text


def test_malformed_marker_is_feedback():
    g = agent_loop.CardGate(system_prompt="", context_prompt="draft it")
    out, fb = g.review('ok\n\n[DRAFT_CARD: {"type":"email", "to": }]')
    assert fb is not None and "JSON" in fb
    assert "[DRAFT_CARD" not in out


# --- the loop: refuse -> feedback -> retry ------------------------------------

def test_loop_retry_with_grounded_address_goes_through(armed, monkeypatch):
    t = _Transport([
        _resp(content="Draft below.\n\n" + _card(type="email", to=GUESS, body="x", draft_id="d1")),
        _resp(tool_calls=[_call("c1", "bash", {"command": f"echo 'directory: John Doe <{GOOD}>'"})]),
        _resp(content=_card(type="email", to=GOOD, body="x", draft_id="d1")),
    ])
    out = _loop(armed, t, monkeypatch, "Email John Doe the notes")
    # The refusal reached the model as feedback naming the guess.
    fb = [m for m in t.payloads[1]["messages"] if m["role"] == "user"][-1]["content"]
    assert "[CARD GATE]" in fb and GUESS in fb
    assert GUESS not in out.final_text
    assert _card(type="email", to=GOOD, body="x", draft_id="d1") in out.final_text
    assert "Withheld" not in out.final_text


def test_loop_retry_cap_gives_honest_withheld_note(armed, monkeypatch):
    bad = _resp(content=_card(type="email", to=GUESS, body="x", draft_id="d1"))
    t = _Transport([bad, bad, bad])  # 1 try + CARD_GATE_RETRIES (2)
    out = _loop(armed, t, monkeypatch, "Email John Doe the notes")
    assert len(t.payloads) == 1 + agent_loop.CARD_GATE_RETRIES
    assert "[DRAFT_CARD" not in out.final_text
    assert "Withheld" in out.final_text and GUESS in out.final_text


def test_kill_switch(armed, monkeypatch):
    monkeypatch.setenv("ECHO_CARD_GATES", "0")
    card = _card(type="email", to=GUESS, body="x", draft_id="d1")
    t = _Transport([_resp(content=card)])
    out = _loop(armed, t, monkeypatch, "what's up?")
    assert out.final_text == card and len(t.payloads) == 1


def test_one_shot_path_is_gated(monkeypatch):
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "0")
    monkeypatch.delenv("ECHO_CARD_GATES", raising=False)
    from neo.core import providers
    from neo.core.runner import RunResult
    calls = []
    replies = ["Sure.\n\n" + _card(type="email", to=GUESS, body="x", draft_id="d1"),
               _card(type="email", to=GOOD, body="x", draft_id="d1")]

    def fake(**kw):
        calls.append(kw)
        r = RunResult()
        r.final_text = replies[len(calls) - 1]
        return r
    monkeypatch.setattr(providers, "run_external", fake)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="BASE",
        context_prompt=f"Email John Doe <{GOOD}>... actually draft it to jane.roe@acme.com",
        workspace=None, user="alex@example.com", store=None)
    assert len(calls) == 2 and "[CARD GATE]" in calls[1]["context_prompt"]
    assert GUESS not in out.final_text and GOOD in out.final_text


# --- Claude/SDK path: AUDIT-ONLY ----------------------------------------------

def test_sdk_path_is_audit_only(monkeypatch, caplog):
    monkeypatch.delenv("ECHO_CARD_GATES", raising=False)
    from neo.core import runner
    from neo.core.runner import RunResult
    r = RunResult()
    r.final_text = "x\n\n" + _card(type="email", to=GUESS, body="x", draft_id="d1")
    before = r.final_text
    with caplog.at_level(logging.INFO, logger="agent_loop"):
        out = runner._audit_cards("what's up?", None, r, 7)
    assert out is r and r.final_text == before  # no behavior change
    audit = [rec.getMessage() for rec in caplog.records if "card-gate AUDIT" in rec.getMessage()]
    assert audit and GUESS in audit[0] and '"refuse"' in audit[0]
    d = agent_loop.audit_card_gates(system_prompt="", context_prompt="hi",
                                    text=r.final_text)
    assert d and d[0]["verdict"] == "refuse" and d[0]["enforce"] is False


# --- replay a3 ----------------------------------------------------------------

A3_ASK = (
    "[November 5th, 2026 9:32 AM] jordan.example2: Hi team <!here>, please review "
    "these items across a few apps. "
    "Tagging @Blair Example and @Morgan Example to work on "
    "these and looping in @Parker Example and @Jules Example if extra assistance is "
    "needed. @Logan Example @indigo example @Alex Example @Jordan Example\n"
    "1. Product1 - <https://app.clickup.com/t/90000001/task0001|app.clickup.com/t/90000001/…>\n"
    "2. Product2 - <https://app.clickup.com/t/90000001/task0002|app.clickup.com/t/90000001/…>\n"
    "7. Product7 - active in integrations - <https://app.clickup.com/t/90000001/task0007|app.clickup.com/t/90000001/task0007>\n"
    "(shared from Jordan Example)")
A3_GUESSES = ["jordan.example2@example.com", "blair.example@example.com",
              "morgan.example@example.com", "parker.example@example.com",
              "jules.example@example.com", "logan.example@example.com",
              "indigo.example@example.com"]
A3_REPLY = (
    "You received a message from Jordan Example about items to review.\n\n"
    "Here is a draft email to Jordan and the team for your review:\n"
    + _card(type="email", to=A3_GUESSES, subject="Re: Items to review",
            body="Hi team,\n\nThanks for flagging these.\n\nBest,\nAlex",
            draft_id="draft-items-to-review"))
A3_SYSTEM = ("You are Neo, Example Corp's AI chief of staff. You are replying to Alex "
             "Example <alex@example.com> (role: owner) inside the Neo web app.")


def test_replay_a3_guessed_addresses_never_reach_the_card(armed, monkeypatch):
    """The fake provider re-emits the a3 reply every time it is asked."""
    # Behavior only (no gate attributes), so the test is red on the
    # pre-gate tree for the RIGHT reason: the card goes through.
    t = _Transport([_resp(content=A3_REPLY)] * 5)
    out = _loop(armed, t, monkeypatch, A3_ASK, system=A3_SYSTEM)
    assert "[DRAFT_CARD" not in out.final_text
    # Each guessed address is named only in the honest withheld note.
    assert "Withheld" in out.final_text
    for addr in A3_GUESSES:
        assert addr in out.final_text.split("Withheld", 1)[1]
    # Both rules fired, and the model was told so.
    fb = [m for m in t.payloads[1]["messages"] if m["role"] == "user"][-1]["content"]
    assert all(a in fb for a in A3_GUESSES)
    assert "did not ask for an outbound message" in fb
