"""D2/S2 — every Slack send leaves through ONE door.

Neo's MAIN reply path was the one outbound send in the system that nothing
counted. G4 freezes direct-transmit call sites in
``tools/transmit_allowlist.txt`` and a promotion gate greps for them — but
Neo's answer left through Bolt's injected ``say``, which lives in the
installed ``slack_bolt`` package, outside this repo and so outside the gate's
file walk. The seven allowlisted raw-post sites in ``bot.py`` were the
peripheral ones (reaper, pollers, approval notice). The same bypass skipped
``env_guard``: ``say`` would happily put bytes in a real channel from a test
or a staging box.

Pinned here:
  1. ``neo/channels/slack/bot.py`` reaches Slack through ``slack_transmit`` only — no
     raw post API, no Bolt ``say``, and ``_process`` takes no sender.
  2. ``slack_transmit.post`` sends when armed; in soak mode it LOGS the
     refusal and sends anyway (the live reply path is not where you discover
     an unresolvable identity); with enforcement on it raises and the wire is
     never touched.
  3. ``unarmed="send"`` (the recovery reaper) always
     delivers, attributed or not — an answer nobody sees is worse.
  4. ``post_probe`` is the liveness-marker escape hatch and its caller set is
     exactly the socket-mode watchdog.
  5. The replier arms each post with the turn's resolved requester.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[2]

from neo.domain.app_plugins.slack import transmit as slack_transmit  # noqa: E402
from neo.core.transmit import TransmitRefused  # noqa: E402

BOT_SRC = (REPO / "neo/channels/slack/bot.py").read_text(encoding="utf-8")

# The gate's own patterns (tools/neo_promote.py::_TRANSMIT_PATTERNS).
_RAW_POST = re.compile(r"chat_postMessage|chat\.postMessage")
BOT_AST = ast.parse(BOT_SRC)


@pytest.fixture()
def import_bot(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    import importlib
    return importlib.import_module("neo.channels.slack.bot")


# --------------------------------------------------------------------------
# 1. bot.py has no second door
# --------------------------------------------------------------------------

def test_bot_never_calls_the_raw_slack_post_api():
    hits = [
        f"{i}: {ln.strip()}"
        for i, ln in enumerate(BOT_SRC.splitlines(), 1)
        if _RAW_POST.search(ln)
    ]
    assert not hits, (
        "neo/channels/slack/bot.py reaches Slack's raw post API:\n  " + "\n  ".join(hits)
        + "\nEvery Slack send goes through neo.domain.app_plugins.slack.transmit (which "
          "calls slack_api.post_message — env-guarded and allowlisted)."
    )


def test_bot_never_sends_through_bolts_say():
    """A real CALL to a bare ``say(...)`` — parsed, not grepped, so the
    module's own prose about the thing it removed doesn't count."""
    hits = [
        f"line {n.lineno}"
        for n in ast.walk(BOT_AST)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        and n.func.id == "say"
    ]
    assert not hits, (
        "neo/channels/slack/bot.py still sends through Bolt's `say` at " + ", ".join(hits)
        + ". `say` lives in the installed slack_bolt package — outside this "
          "repo, so outside the one-transmit-path gate's file walk, and "
          "outside env_guard. Use the turn's _SlackReplier."
    )


def test_process_takes_no_injected_sender(import_bot):
    import inspect

    params = list(inspect.signature(import_bot._process).parameters)
    assert params == ["event", "client"], (
        "each ingestion path used to hand _process its own sender (Bolt's "
        f"say, two _say_factory closures, two shortcut senders); got {params}"
    )
    defs = [
        n.name for n in ast.walk(BOT_AST)
        if isinstance(n, ast.FunctionDef) and n.name in ("_say", "_say_factory")
    ]
    assert not defs, f"a poller is inventing its own Slack sender again: {defs}"


# --------------------------------------------------------------------------
# 2-3. The door's policy
# --------------------------------------------------------------------------

@pytest.fixture()
def fake_api(monkeypatch):
    api = MagicMock()
    api.post_message = MagicMock(return_value={"ok": True, "ts": "9.9"})
    monkeypatch.setattr(slack_transmit, "_slack_api", lambda: api)
    monkeypatch.delenv(slack_transmit.ENFORCE_ENV, raising=False)
    return api


def test_armed_post_reaches_the_one_sender(fake_api):
    out = slack_transmit.post(
        channel="D1", text="hello", thread_ts="1.0",
        armed_by="alex@example.com", task_number=42,
    )
    assert out == {"ok": True, "ts": "9.9"}
    fake_api.post_message.assert_called_once()
    args, kwargs = fake_api.post_message.call_args
    assert args == ("D1", "hello", "1.0")
    assert kwargs == {"blocks": None, "unfurl": True}


@pytest.mark.parametrize("who", [None, "", "echo", "web", "selfdrive-auto",
                                 "not-an-email"])
def test_soak_mode_logs_the_refusal_and_still_delivers(fake_api, caplog, who):
    with caplog.at_level("ERROR", logger="neo.slack_transmit"):
        slack_transmit.post(channel="D1", text="hi", armed_by=who)
    assert fake_api.post_message.call_count == 1, (
        "soak mode must never swallow a reply — the live reply path is not "
        "where an unresolvable identity gets discovered"
    )
    assert any("WOULD REFUSE" in r.message for r in caplog.records)


@pytest.mark.parametrize("who", [None, "", "echo", "not-an-email"])
def test_enforcing_refuses_and_never_touches_the_wire(fake_api, monkeypatch, who):
    monkeypatch.setenv(slack_transmit.ENFORCE_ENV, "1")
    with pytest.raises(TransmitRefused):
        slack_transmit.post(channel="D1", text="hi", armed_by=who)
    fake_api.post_message.assert_not_called()


def test_enforcing_still_sends_an_armed_post(fake_api, monkeypatch):
    monkeypatch.setenv(slack_transmit.ENFORCE_ENV, "1")
    slack_transmit.post(channel="D1", text="hi", armed_by="alex@example.com")
    assert fake_api.post_message.call_count == 1


def test_recovery_post_delivers_unattributed(fake_api, monkeypatch, caplog):
    """Alex: a reaper replaying a dead run has no live human. Post
    anyway — an unattributed recovery beats a lost answer — and log it."""
    monkeypatch.setenv(slack_transmit.ENFORCE_ENV, "1")
    with caplog.at_level("WARNING", logger="neo.slack_transmit"):
        slack_transmit.post(
            channel="D1", text="[recovered]", armed_by=None, unarmed="send",
        )
    assert fake_api.post_message.call_count == 1
    assert any("UNATTRIBUTED" in r.message for r in caplog.records)


def test_chunked_splits_long_text_on_newlines(fake_api):
    body = ("a" * 40 + "\n") * 10          # 410 chars
    slack_transmit.post_chunked(
        channel="D1", text=body, armed_by="alex@example.com", limit=100,
    )
    sent = [c.args[1] for c in fake_api.post_message.call_args_list]
    assert len(sent) > 1
    assert "".join(sent) == body           # nothing dropped, nothing doubled
    assert all(len(s) <= 100 for s in sent)


def test_chunked_does_not_post_empty_text(fake_api):
    assert slack_transmit.post_chunked(
        channel="D1", text="", armed_by="alex@example.com",
    ) is None
    fake_api.post_message.assert_not_called()


# --------------------------------------------------------------------------
# 4. The probe escape hatch stays one caller wide
# --------------------------------------------------------------------------

def test_probe_sends_without_an_identity(fake_api):
    slack_transmit.post_probe(
        channel="D1", text=":heartbeat: hb-1", reason="socket-mode watchdog",
    )
    fake_api.post_message.assert_called_once_with(
        "D1", ":heartbeat: hb-1", None, unfurl=False,
    )


def test_probe_has_exactly_one_caller_in_neo():
    """post_probe skips the identity check because a liveness marker has no
    human behind it. That is only safe while the socket-mode watchdog is its
    only user — a second caller means model output could ride it."""
    callers = []
    # Scan the whole neo tree, minus the modules that define post_probe.
    for p in sorted((REPO / "neo").rglob("*.py")):
        if "tests" in p.parts or p.relative_to(REPO).as_posix() in (
                "neo/core/outbound.py",                       # the mechanism
                "neo/domain/app_plugins/slack/transmit.py"):  # Slack's door
            continue
        for i, ln in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if "post_probe(" in ln and not ln.lstrip().startswith("#"):
                callers.append(f"{p.relative_to(REPO)}:{i}")
    assert callers == ["neo/channels/slack/bot.py:" + str(
        next(i for i, ln in enumerate(BOT_SRC.splitlines(), 1)
             if "post_probe(" in ln and not ln.lstrip().startswith("#"))
    )], f"post_probe is not a general-purpose sender; callers={callers}"


# --------------------------------------------------------------------------
# 5. The replier carries the turn's identity
# --------------------------------------------------------------------------

def test_replier_arms_posts_with_the_turns_requester(import_bot, monkeypatch):
    posts = MagicMock(return_value={"ok": True, "ts": "1.0"})
    monkeypatch.setattr(import_bot.slack_transmit, "post", posts)

    replier = import_bot._SlackReplier("D1", armed_by="blair@example.com")
    replier.task_number = 77
    replier(text="here you go", thread_ts="1.0")

    kwargs = posts.call_args.kwargs
    assert kwargs["channel"] == "D1"
    assert kwargs["text"] == "here you go"
    assert kwargs["thread_ts"] == "1.0"
    assert kwargs["armed_by"] == "blair@example.com"
    assert kwargs["task_number"] == 77


def test_replier_never_raises_into_the_worker_thread(import_bot, monkeypatch):
    """A refusal or a Slack outage ends the post, not the turn — the rest of
    the turn's bookkeeping (task status, mirrors, dedup) must still run."""
    def _refuse(**_kw):
        raise TransmitRefused(channel="slack", reason="no identity")

    monkeypatch.setattr(import_bot.slack_transmit, "post", _refuse)
    assert import_bot._SlackReplier("D1", armed_by=None)(text="x") is None

    def _explode(**_kw):
        raise RuntimeError("slack 500")

    monkeypatch.setattr(import_bot.slack_transmit, "post", _explode)
    assert import_bot._SlackReplier("D1", armed_by="n@x.com")(text="x") is None


def test_replier_with_no_channel_is_a_noop(import_bot, monkeypatch):
    posts = MagicMock()
    monkeypatch.setattr(import_bot.slack_transmit, "post", posts)
    assert import_bot._SlackReplier("", armed_by="n@x.com")(text="x") is None
    posts.assert_not_called()
