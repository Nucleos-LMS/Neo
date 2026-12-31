"""Tests for the swarm-integration-smoke architectural fix.

Ticket: arch-5-swarm-integration-smoke.

Pins:

- `neo/tests/integration/share_flow_smoke.py::run_smoke` exits 0
  when the merged share-flow code is healthy.
- It exits 1 with a detailed assertion + traceback when any one of the
  end-state assertions fails.
- The stub Slack client used by the smoke supports the five API calls
  the share-flow journey exercises (conversations.create / .invite /
  .replies, conversations_history, chat.postMessage), each with
  deterministic return values.
- Retroactive coverage: each of the four share-flow bugs
  surfaces as a smoke failure when re-introduced. One test per bug.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

REPO_DIR = Path(__file__).resolve().parents[2]

from neo.tests.integration import share_flow_smoke  # noqa: E402
from neo.tests.integration.share_flow_smoke import (  # noqa: E402
    BOT, CREATED_CHANNEL_ID, ALEX, SOURCE_DM_CHANNEL, DREW,
    SmokeResult, StubSlackClient, run_smoke,
)


# ---------------------------------------------------------------------------
# Env: env vars set in run_smoke() should not leak between tests.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    monkeypatch.setenv("NEO_SLACK_PRIMARY_USER_ID", ALEX)
    monkeypatch.setenv("NEO_SLACK_PRIMARY_USER_ID", ALEX)
    monkeypatch.setenv("NEO_SLACK_BOT_USER_ID", BOT)
    monkeypatch.setenv("NEO_DM_CHANNEL", SOURCE_DM_CHANNEL)
    yield


# ---------------------------------------------------------------------------
# 1. Mock Slack client surface area (acceptance criterion)
# ---------------------------------------------------------------------------


def test_stub_slack_client_supports_create_invite_replies_history_post():
    """The smoke's mock must speak the share-flow API surface with
    deterministic ids. This is a contract test — the dispatcher's smoke
    relies on `conversations.create` minting C0XYZ and `chat.postMessage`
    minting a unique ts per call."""
    slack = StubSlackClient()
    created = slack.conversations_create(name="alex-drew-bot",
                                          is_private=True)
    assert created["channel"]["id"] == CREATED_CHANNEL_ID

    inv = slack.conversations_invite(channel=CREATED_CHANNEL_ID,
                                      users=DREW)
    assert inv["ok"] is True
    assert DREW in slack.members_by_channel[CREATED_CHANNEL_ID]

    p1 = slack.chat_postMessage(channel=CREATED_CHANNEL_ID, text="hello")
    p2 = slack.chat_postMessage(channel=CREATED_CHANNEL_ID, text="world",
                                 thread_ts=p1["ts"])
    assert p1["ts"] != p2["ts"], "chat_postMessage must mint unique ts per call"
    replies = slack.conversations_replies(channel=CREATED_CHANNEL_ID,
                                           ts=p1["ts"])
    assert len(replies["messages"]) == 2

    hist = slack.conversations_history(channel=CREATED_CHANNEL_ID)
    assert len(hist["messages"]) >= 2


def test_stub_slack_client_resolves_users_info_with_email_domain():
    """privacy_posture.classify_channel reads `profile.email` — the stub
    must hand back example.com so the share-flow journey resolves to
    'self' or 'internal' instead of 'external' (which would over-redact)."""
    slack = StubSlackClient()
    resp = slack.users_info(user=DREW)
    assert resp["user"]["profile"]["email"].endswith("@example.com")


# ---------------------------------------------------------------------------
# 2. run_smoke happy path (acceptance criterion: exits 0 when all pass)
# ---------------------------------------------------------------------------


def test_run_smoke_passes_on_clean_share_flow():
    result = run_smoke("deadbeef")
    assert isinstance(result, SmokeResult)
    assert result.passed, (
        f"smoke unexpectedly failed:\n"
        f"  assertion: {result.assertion}\n"
        f"  journey:\n    " + "\n    ".join(result.journey)
        + (f"\n  trace:\n{result.trace}" if result.trace else "")
    )
    # Pin the journey breadth: every step we care about must have fired.
    journey_text = "\n".join(result.journey)
    for needle in [
        "parse_share_intent",
        "numbered create-prompt posted",
        "conversations.create + invite called",
        "forward_thread received valid kwargs",
        "opener with title posted",
        "source-thread confirmation references real channel",
        "on_message allows private_channel",
        "index has C0XYZ with bot in set",
        "second share returns proposed_reuse",
    ]:
        assert needle in journey_text, f"missing journey step: {needle}"


def test_smoke_module_cli_exits_zero_on_pass():
    """The dispatcher invokes the smoke as `python3 -m
    neo.tests.integration.share_flow_smoke`. That path must exit 0 when the
    code is healthy — Bash/CI gates the merge on the exit code."""
    proc = subprocess.run(
        [sys.executable, "-m", "neo.tests.integration.share_flow_smoke",
         "--merged-sha", "abc1234"],
        cwd=REPO_DIR, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, (
        f"smoke exited {proc.returncode}\nstdout:\n{proc.stdout}\n"
        f"stderr:\n{proc.stderr}"
    )
    assert "SMOKE PASS" in proc.stdout


# ---------------------------------------------------------------------------
# 3. run_smoke failure path (acceptance: exits 1 with detailed traceback)
# ---------------------------------------------------------------------------


def test_run_smoke_exit_one_with_assertion_message_on_failure(monkeypatch):
    """Force an assertion failure (parse_share_intent stubbed to return
    None) and verify the SmokeResult carries the assertion text + the
    journey-so-far context Alex needs to triage."""
    from neo.channels import share_intent  # type: ignore
    monkeypatch.setattr(share_intent, "parse_share_intent", lambda *_a, **_kw: None)
    # share_flow_smoke imported parse_share_intent at run_smoke time.
    # Reimport happens inside run_smoke, so monkeypatch on module is enough.

    result = run_smoke("badsha")
    assert result.passed is False
    assert "parse_share_intent" in result.assertion
    # The journey must include at least the sandbox-setup step that
    # ran before the failure point — proves the smoke reports progress.
    assert any("sandbox at" in step for step in result.journey)


def test_smoke_module_cli_exits_one_on_failure(tmp_path):
    """Run the CLI in a subprocess with `share_handler` monkey-broken so
    the smoke crashes inside `run_smoke`. The subprocess exit code must
    be 1 and the output must include the SMOKE FAIL banner + a Trace
    section so the dispatcher can echo it to Alex."""
    runner = tmp_path / "run_broken_smoke.py"
    runner.write_text(textwrap.dedent("""\
        import sys
        from neo.channels import share_handler
        def _boom(*a, **kw):
            raise RuntimeError("forced smoke failure for test")
        share_handler.handle_share_request = _boom
        from neo.tests.integration.share_flow_smoke import main
        sys.exit(main([]))
    """))
    # The runner is a script in tmp_path; the tree reaches it via PYTHONPATH.
    env = dict(os.environ, PYTHONPATH=str(REPO_DIR))
    proc = subprocess.run(
        [sys.executable, str(runner)],
        cwd=REPO_DIR, env=env, capture_output=True, text=True, timeout=120,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 1, out
    assert "SMOKE FAIL" in out, out
    assert "forced smoke failure for test" in out, out
    assert "Trace:" in out, out


# ---------------------------------------------------------------------------
# 4. Retroactive: each of the 4 today-found bugs surfaces as smoke fail
# ---------------------------------------------------------------------------


def test_retroactive_bug_a_forward_thread_store_kwarg(monkeypatch):
    """Bug A: share_handler._default_create_channel was
    passing `store=` into `thread_forward.forward_thread`, which doesn't
    accept that kwarg. Re-introduce the bug by swapping in a buggy
    create_channel that still does the conversations.create + invite
    work but calls forward_thread with `store=`. The smoke must catch
    the leak via the kwargs assertion."""
    from neo.channels import share_handler  # type: ignore
    from neo.channels import thread_forward  # type: ignore
    from neo.channels import channel_membership  # type: ignore

    def _buggy_create_channel(client, **kwargs):
        # Real prod flow: create the channel, invite members, index it,
        # THEN call forward_thread with the bug payload.
        resp = client.conversations_create(name=kwargs["name"],
                                            is_private=True)
        ch_id = resp["channel"]["id"]
        members = [u for u in kwargs["member_ids"]
                   if u != share_handler._bot_user_id()]
        if members:
            client.conversations_invite(channel=ch_id,
                                         users=",".join(members))
        # Bug: pass store= into forward_thread.
        try:
            thread_forward.forward_thread(
                source_channel=kwargs["source_channel"],
                source_thread_ts=kwargs["source_thread"],
                target_channel=ch_id,
                posture="self",
                client=client,
                store=kwargs.get("store"),  # <-- the bug
            )
        except TypeError:
            pass
        channel_membership.index_channel(
            kwargs["store"], ch_id, "private_channel", kwargs["name"],
            set(kwargs["member_ids"]),
        )
        return {"channel_id": ch_id, "channel_name": kwargs["name"]}

    monkeypatch.setattr(share_handler, "_default_create_channel",
                        _buggy_create_channel)

    result = run_smoke("buga")
    assert result.passed is False, result.assertion
    # Assertion must explicitly call out the store= kwarg leak.
    assert "store" in result.assertion.lower(), result.assertion
    assert ("Bug A" in result.assertion
            or "unexpected" in result.assertion.lower())


def test_retroactive_bug_b_missing_default_create_channel(monkeypatch):
    """Bug B: `_default_create_channel` was missing, so the
    `create_channel` hook in `answer_share_press` produced
    `{}` and the source-thread reply was the literal placeholder
    `Created <#new-channel>`. Re-introduce the bug by stubbing the
    default factory to `{}`. The smoke catches it: either through the
    conversations.create count (it's 0 because the buggy stub doesn't
    call Slack) OR through the source-thread confirmation text."""
    from neo.channels import share_handler  # type: ignore
    monkeypatch.setattr(share_handler, "_default_create_channel",
                        lambda *a, **kw: {})

    result = run_smoke("bugb")
    assert result.passed is False, result.assertion
    msg = result.assertion.lower()
    assert (
        "_default_create_channel" in msg
        or "missing" in msg
        or "new-channel" in result.assertion
        or "bug b" in msg
        or "conversations.create" in msg
    ), f"Bug B reintroduction did not produce a recognisable assertion: {result.assertion}"


def test_retroactive_bug_c_on_message_rejects_private_channel(
    monkeypatch, tmp_path,
):
    """Bug C: bot.py's `on_message` allowlist didn't
    include 'private_channel', so events from the share-flow target
    channel were silently dropped. The smoke checks bot.py's source —
    we point its reader at a tampered copy missing 'private_channel'."""
    # Patch the source-resolver to read from a tampered bot.py.
    real_bot = share_flow_smoke.BOT_PY.read_text()
    broken = real_bot.replace(
        '("im", "mpim", "group", "private_channel")',
        '("im", "mpim", "group")',
        1,
    )
    fake_dir = tmp_path / "fake_slack_bot"
    fake_dir.mkdir()
    (fake_dir / "bot.py").write_text(broken)
    monkeypatch.setattr(share_flow_smoke, "BOT_PY", fake_dir / "bot.py")

    result = run_smoke("bugc")
    assert result.passed is False
    assert ("private_channel" in result.assertion
            or "Bug C" in result.assertion
            or "on_message" in result.assertion)


def test_retroactive_bug_d_target_set_missing_bot(monkeypatch):
    """Bug D: `handle_share_request` built target_set from
    just {initiator, *targets} — the bot user_id was missing, so the
    channel-membership index for `{Alex, Drew, Bot}` never resolved
    on second-attempt share, duplicating the channel. The smoke catches
    this by asserting the index has the bot in the set + that a second
    share routes to 'proposed_reuse'."""
    from neo.channels import share_handler  # type: ignore
    original = share_handler.handle_share_request

    def _buggy(event, client, store, *, target_user_ids, initiator,
               now=None):
        """Reintroduce: target_set omits the bot user."""
        import time as _time
        source_channel = event["channel"]
        source_thread = event.get("thread_ts") or event["ts"]
        now = int(now if now is not None else _time.time())
        if not target_user_ids:
            return "no_targets"
        # Bug: no bot_user in the set.
        target_set: set[str] = {initiator, *target_user_ids}
        existing = share_handler._find_channel_for_members_safe(
            store, target_set,
        )
        from neo.channels.share_intent import slack_channel_name as _name  # noqa: F401
        if existing:
            prompt = share_handler.build_reuse_prompt(
                existing, target_user_ids, target_user_ids,
            )
            existing_channel_id = existing.get("channel_id")
            result = "proposed_reuse"
        else:
            prompt = share_handler.build_create_prompt(
                target_user_ids, target_user_ids,
            )
            existing_channel_id = None
            result = "proposed_create"
        posted = client.chat_postMessage(channel=source_channel,
                                         thread_ts=source_thread, text=prompt)
        store.set_pending_share_decision(
            channel=source_channel, thread_ts=source_thread,
            target_set=sorted(target_set),
            existing_channel_id=existing_channel_id,
            initiator=initiator, created_at=now, prompt_ts=posted["ts"],
        )
        return result

    monkeypatch.setattr(share_handler, "handle_share_request", _buggy)
    # `answer_share_press` reads the parked target_set and
    # uses it to index the channel — with the bot missing, the index
    # row will hash on {Alex, Drew} only. So a second
    # find_channel_for_members({Alex, Drew, Bot}) misses.

    result = run_smoke("bugd")
    assert result.passed is False
    # Must call out either the missing bot or the duplicate-channel risk.
    assert ("Bug D" in result.assertion
            or "bot" in result.assertion.lower()
            or "proposed_reuse" in result.assertion
            or "missing" in result.assertion.lower())
