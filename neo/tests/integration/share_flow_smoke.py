"""Integration smoke for the share-flow batch (PRs #27-31).

What this smoke does
====================

Spins up a sandbox (empty SQLite + a stub Slack client with deterministic
channel/message ids) and replays the canonical user journey from
`bugs/share-1-channel-membership-detection.md`'s `## Integration scenario`
block:

  1. Alex sends "add @drew"          → parse + handler dispatch
  2. Numbered create-prompt is posted     (options 1/2/3)
  3. Alex presses the first button       → create_channel actually called
  4. conversations.create returns C0XYZ  → invite called with Drew
  5. forward_thread called with valid kwargs (no `store=` leak)
  6. Opener message posted in C0XYZ with title
  7. bot.on_message accepts events from C0XYZ (channel_type='private_channel')
  8. channel_membership index has C0XYZ with {Alex, Drew, Bot}
  9. A second "add @drew" returns "found existing", not a fresh create.

The assertions on the END state catch all four bugs the share-flow batch
shipped to prod:

  Bug A: `forward_thread()` got an unexpected `store=` kwarg from
         `share_handler._default_create_channel`.
         → assertion: kwargs captured by the wrapped `forward_thread`
                       must NOT contain `store`.

  Bug B: `_default_create_channel` was missing → the `create_channel`
         hook returned `{}`, so the source-thread reply was the literal
         placeholder "Created <#new-channel>".
         → assertion: post in source thread references C0XYZ, not the
                       string "new-channel".

  Bug C: `on_message` rejected `channel_type='private_channel'`.
         → assertion: bot.py's `on_message` accepts a private_channel
                       event without dropping it.

  Bug D: `target_set` missed the bot user → the channel-membership
         index missed the bot → a second share attempt didn't find
         the existing channel.
         → assertion: a fresh `parse_share_intent` + `handle_share_request`
                       for the same target_set returns `proposed_reuse`,
                       not `proposed_create`.

Public API
==========

`run_smoke(merged_master_sha: str) -> SmokeResult`

Returns a `SmokeResult` with `passed`, a one-line `assertion`, and a
multi-line `trace`. The CLI entry (`__main__`) prints the result and
exits 0 on pass / 1 on fail. The dispatcher reads stdout for those two
lines so it can surface them to Alex via DM.

The mock Slack client is intentionally tiny — just enough surface area
to support the share-flow journey (conversations.create, .invite,
.history/.replies, chat.postMessage, plus users_info + chat_getPermalink
for the forward path). Tests in `test_dispatch_smoke.py` exercise the
mock directly to pin the contract.
"""
from __future__ import annotations

import dataclasses
import io
import os
import re
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable


# The dispatcher runs this as `python -m neo.tests.integration.share_flow_smoke`
# from the code dir, and pytest's rootdir puts the code dir on sys.path, so
# `neo.*` imports resolve either way.
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
BOT_PY = REPO_ROOT / "neo" / "channels" / "slack" / "bot.py"


# ---------------------------------------------------------------------------
# Result envelope
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class SmokeResult:
    passed: bool
    assertion: str = ""  # one-line "what failed"
    trace: str = ""      # multi-line traceback
    journey: list[str] = dataclasses.field(default_factory=list)

    def to_text(self) -> str:
        if self.passed:
            return "SMOKE PASS — share-flow journey end-state matched."
        out = [
            "SMOKE FAIL — share-flow integration scenario broke.",
            "",
            f"Failed assertion: {self.assertion}",
            "",
            "Journey so far:",
        ]
        out.extend(f"  - {step}" for step in self.journey)
        if self.trace:
            out.extend(["", "Trace:", self.trace.rstrip()])
        return "\n".join(out)


# ---------------------------------------------------------------------------
# Mock Slack client
# ---------------------------------------------------------------------------


# Canonical identities used throughout the journey.
ALEX = "UEXAMPLE01"
DREW = "U0EXAMPLE3"
BOT = "UNEOBOT000"

# The channel id `conversations.create` will hand back. Pinned so the
# end-state assertions can match deterministically.
CREATED_CHANNEL_ID = "C0XYZ"
SOURCE_DM_CHANNEL = "D_OWNER_DM"


class StubSlackClient:
    """Predictable, in-memory Slack API stand-in.

    Implements just the surface the share-flow journey touches:

      - conversations_create(name, is_private)  → {"channel": {"id": ...}}
      - conversations_invite(channel, users)    → {"ok": True}
      - conversations_members(channel, ...)     → {"members": [...]}
      - conversations_replies(channel, ts, ...) → {"messages": [...]}
      - conversations_history(channel, ...)     → {"messages": [...]}  (alias)
      - chat_postMessage(**kwargs)              → {"ts": <auto>, ...}
      - chat_getPermalink(channel, message_ts)  → {"permalink": "..."}
      - users_info(user)                        → {"user": {...}}

    All writes go into in-memory dicts keyed by channel id so the smoke
    can introspect the end state.
    """

    def __init__(
        self,
        *,
        users: dict[str, str] | None = None,
        seed_thread: list[dict] | None = None,
        next_channel_id: str = CREATED_CHANNEL_ID,
    ) -> None:
        self._users = dict(users or {ALEX: "Alex", DREW: "Drew", BOT: "neo"})
        # channel_id -> ordered list of posted messages (each a dict with
        # at minimum {"ts": ..., "text": ..., "thread_ts": ...}).
        self.posts_by_channel: dict[str, list[dict]] = {}
        # channel_id -> set of member user_ids
        self.members_by_channel: dict[str, set[str]] = {
            SOURCE_DM_CHANNEL: {ALEX, BOT},
        }
        # channel_id -> {"name": ..., "is_private": True/False}
        self.channels_meta: dict[str, dict] = {
            SOURCE_DM_CHANNEL: {"name": "alex-dm", "is_private": True},
        }
        # All recorded API calls. Each entry is (method_name, kwargs).
        self.calls: list[tuple[str, dict]] = []
        # Pre-seeded source thread so forward_thread has something to read.
        self._seed_thread = list(seed_thread or [
            {"user": ALEX, "ts": "1700000000.000100",
             "text": "Alex's original message about a customer follow-up."},
        ])
        self.posts_by_channel[SOURCE_DM_CHANNEL] = list(self._seed_thread)
        # Channel-id counter (only used if more than one create happens).
        self._next_channel_id = next_channel_id
        self._extra_channel_counter = 0
        # Monotonic timestamp generator so every post has a unique ts.
        self._ts_counter = 1700000100.0

    # -- write side --------------------------------------------------------

    def _new_ts(self) -> str:
        self._ts_counter += 1.0
        return f"{self._ts_counter:.6f}"

    def conversations_create(self, **kwargs):
        self.calls.append(("conversations_create", kwargs))
        # Mint a deterministic channel id. First create returns C0XYZ;
        # subsequent ones get a suffix so accidental duplicates are
        # visible in the assertion output.
        if self._extra_channel_counter == 0:
            ch_id = self._next_channel_id
        else:
            ch_id = f"{self._next_channel_id}_{self._extra_channel_counter}"
        self._extra_channel_counter += 1
        name = kwargs.get("name", "")
        is_private = bool(kwargs.get("is_private", True))
        self.channels_meta[ch_id] = {"name": name, "is_private": is_private}
        # Slack treats the creator (bot) as a member from the start.
        self.members_by_channel[ch_id] = {BOT}
        self.posts_by_channel.setdefault(ch_id, [])
        return {"ok": True, "channel": {"id": ch_id, "name": name,
                                         "is_private": is_private}}

    def conversations_invite(self, **kwargs):
        self.calls.append(("conversations_invite", kwargs))
        channel = kwargs.get("channel", "")
        users = kwargs.get("users", "") or ""
        for uid in [u.strip() for u in users.split(",") if u.strip()]:
            self.members_by_channel.setdefault(channel, set()).add(uid)
        return {"ok": True, "channel": {"id": channel}}

    def chat_postMessage(self, **kwargs):
        self.calls.append(("chat_postMessage", kwargs))
        channel = kwargs.get("channel", "")
        ts = self._new_ts()
        row = {
            "ts": ts,
            "thread_ts": kwargs.get("thread_ts"),
            "text": kwargs.get("text", ""),
            "user": BOT,
        }
        self.posts_by_channel.setdefault(channel, []).append(row)
        return {"ok": True, "ts": ts, "channel": channel}

    # -- read side ---------------------------------------------------------

    def conversations_replies(self, **kwargs):
        self.calls.append(("conversations_replies", kwargs))
        channel = kwargs.get("channel", "")
        ts = kwargs.get("ts", "")
        msgs = self.posts_by_channel.get(channel, [])
        # Match the parent + anything replying to it.
        out = [m for m in msgs if m["ts"] == ts or m.get("thread_ts") == ts]
        return {"ok": True, "messages": out}

    def conversations_history(self, **kwargs):
        # Alias of replies for the smoke — full thread history.
        self.calls.append(("conversations_history", kwargs))
        channel = kwargs.get("channel", "")
        return {"ok": True, "messages": list(self.posts_by_channel.get(channel, []))}

    def conversations_members(self, **kwargs):
        self.calls.append(("conversations_members", kwargs))
        channel = kwargs.get("channel", "")
        members = list(self.members_by_channel.get(channel, set()))
        return {"ok": True, "members": members}

    def conversations_list(self, **kwargs):
        # Minimal: only used by refresh_index_from_slack; no smoke step
        # calls it but we expose it for completeness.
        self.calls.append(("conversations_list", kwargs))
        channels = []
        for cid, meta in self.channels_meta.items():
            channels.append({
                "id": cid, "name": meta.get("name", ""),
                "is_private": meta.get("is_private", True),
                "is_im": False, "is_mpim": False,
            })
        return {"ok": True, "channels": channels,
                "response_metadata": {"next_cursor": ""}}

    def users_info(self, user: str | None = None, **kwargs):
        uid = user or kwargs.get("user", "")
        self.calls.append(("users_info", {"user": uid}))
        name = self._users.get(uid)
        if not name:
            return {"ok": False, "user": None}
        return {
            "ok": True,
            "user": {
                "id": uid, "name": name,
                "profile": {"display_name": name, "real_name": name,
                            "email": f"{name.lower()}@example.com"},
            },
        }

    def chat_getPermalink(self, **kwargs):
        self.calls.append(("chat_getPermalink", kwargs))
        ch = kwargs.get("channel", "")
        ts = kwargs.get("message_ts", "")
        return {"ok": True, "permalink": f"https://slack.test/{ch}/p{ts}"}


# ---------------------------------------------------------------------------
# Smoke runner
# ---------------------------------------------------------------------------


_ALLOWLIST_RE = re.compile(
    r"""(?P<kind>chtype|channel_type)\s+not\s+in\s*\(\s*(?P<list>[^)]*)\)""",
)


def _bot_on_message_accepts_private_channel() -> bool:
    """Bug C: read bot.py's on_message handler and confirm
    `channel_type='private_channel'` is in the allowlist.

    We don't import the live `bot` module (it requires SLACK_BOT_TOKEN
    + slack_bolt at import time). Source-level inspection is enough:
    locate the `if chtype not in (...):` line inside on_message and
    require 'private_channel' as one of the tuple's literals. The
    comment lines mentioning 'private_channel' don't satisfy the check
    — we only look at the tuple body itself.
    """
    src = BOT_PY.read_text()
    idx = src.find("def on_message(")
    if idx < 0:
        return False
    # Slice the on_message body. End is the next `def ` at column 0
    # (so we don't accidentally pick up an allowlist from a later
    # handler like on_mention).
    body_end_match = re.search(r"\n(?:def |async def )\b", src[idx + 1:])
    body_end = (idx + 1 + body_end_match.start()) if body_end_match else len(src)
    body = src[idx:body_end]
    m = _ALLOWLIST_RE.search(body)
    if not m:
        return False
    return "'private_channel'" in m.group("list") \
        or '"private_channel"' in m.group("list")


def run_smoke(
    merged_master_sha: str = "",
    *,
    db_factory: Callable[[Path], Any] | None = None,
) -> SmokeResult:
    """Replay the canonical share-flow journey and assert the end state.

    `merged_master_sha` is informational — the dispatcher passes the git
    SHA of the merged batch so the smoke result can be cross-referenced
    in the run summary. The smoke itself runs against the in-process
    code, which is the merged code at the time of invocation.
    """
    journey: list[str] = []

    # Env identities — the share_handler resolves these at call-time.
    os.environ["NEO_SLACK_PRIMARY_USER_ID"] = ALEX
    os.environ["NEO_SLACK_PRIMARY_USER_ID"] = ALEX
    os.environ["NEO_SLACK_BOT_USER_ID"] = BOT
    os.environ["NEO_DM_CHANNEL"] = SOURCE_DM_CHANNEL

    try:
        # ----- setup ----------------------------------------------------
        import tempfile
        from neo.core.storage import Store  # type: ignore
        from neo.channels import share_handler  # type: ignore
        from neo.channels.share_intent import parse_share_intent  # type: ignore
        from neo.channels import thread_forward  # type: ignore

        tmpdir = Path(tempfile.mkdtemp(prefix="smoke-share-"))
        if db_factory is not None:
            store = db_factory(tmpdir)
        else:
            store = Store(tmpdir / "state.db")
        journey.append(f"sandbox at {tmpdir}, fresh SQLite")

        slack = StubSlackClient()
        journey.append("stub Slack client ready")

        # Wrap thread_forward.forward_thread to record kwargs (Bug A).
        ft_kwargs_seen: list[dict] = []
        original_forward_thread = thread_forward.forward_thread

        def _wrapped_forward_thread(*args, **kwargs):
            ft_kwargs_seen.append(dict(kwargs))
            return original_forward_thread(*args, **kwargs)

        thread_forward.forward_thread = _wrapped_forward_thread  # type: ignore
        try:
            # ----- step 1: parse "add @drew" ------------------------
            user_msg_text = f"@neo add <@{DREW}> to this thread"
            targets = parse_share_intent(user_msg_text)
            if targets != [DREW]:
                return SmokeResult(
                    passed=False,
                    assertion=("parse_share_intent did not extract Drew's "
                               f"user_id from {user_msg_text!r}"),
                    journey=journey,
                )
            journey.append("step 1: parse_share_intent → [DREW]")

            # ----- step 2: handler proposes create ----------------------
            source_thread_ts = "1700000000.000100"
            event_share = {
                "channel": SOURCE_DM_CHANNEL, "ts": source_thread_ts,
                "thread_ts": source_thread_ts, "user": ALEX,
                "channel_type": "im",
            }
            result = share_handler.handle_share_request(
                event_share, slack, store,
                target_user_ids=targets, initiator=ALEX, now=1700000050,
            )
            if result != "proposed_create":
                return SmokeResult(
                    passed=False,
                    assertion=(f"handle_share_request returned {result!r}, "
                               "expected 'proposed_create' on first share"),
                    journey=journey,
                )
            create_prompts = [
                m for m in slack.posts_by_channel[SOURCE_DM_CHANNEL]
                if "1. Create private channel" in m["text"]
            ]
            if len(create_prompts) != 1:
                return SmokeResult(
                    passed=False,
                    assertion=("expected exactly one numbered create-prompt "
                               f"in source thread; got {len(create_prompts)}"),
                    journey=journey,
                )
            journey.append("step 2: numbered create-prompt posted")

            # ----- step 3: Alex presses button 1 → create + forward -----
            refused = share_handler.answer_share_press(
                slack, store, channel=SOURCE_DM_CHANNEL,
                prompt_ts=create_prompts[0]["ts"], user_id=ALEX,
                decision="create_forward",
            )
            if refused:
                return SmokeResult(
                    passed=False,
                    assertion=(f"answer_share_press refused Alex's press: {refused}; "
                               "the create branch never ran"),
                    journey=journey,
                )
            journey.append("step 3: answer_share_press handled the press")

            # ----- step 4: conversations.create was called --------------
            creates = [c for c in slack.calls if c[0] == "conversations_create"]
            if len(creates) != 1:
                return SmokeResult(
                    passed=False,
                    assertion=("conversations.create call count = "
                               f"{len(creates)}; expected exactly 1 "
                               "(missing _default_create_channel?)"),
                    journey=journey,
                )
            invites = [c for c in slack.calls if c[0] == "conversations_invite"]
            if not invites or DREW not in (
                invites[0][1].get("users", "") or ""
            ):
                return SmokeResult(
                    passed=False,
                    assertion=("conversations.invite was not called with "
                               f"Drew's user_id ({DREW}); invites="
                               f"{invites}"),
                    journey=journey,
                )
            journey.append(
                f"step 4: conversations.create + invite called (channel "
                f"{CREATED_CHANNEL_ID}, invited {DREW})"
            )

            # ----- step 5 (Bug A): forward_thread received valid kwargs --
            if not ft_kwargs_seen:
                return SmokeResult(
                    passed=False,
                    assertion=("thread_forward.forward_thread was never "
                               "invoked; the create_forward branch did not "
                               "wire the forward step"),
                    journey=journey,
                )
            last_kwargs = ft_kwargs_seen[-1]
            if "store" in last_kwargs:
                return SmokeResult(
                    passed=False,
                    assertion=("forward_thread was called with unexpected "
                               "`store=` kwarg — share_handler is leaking "
                               "the store into the forward signature "
                               "(Bug A)"),
                    journey=journey,
                )
            required_ft_kwargs = {"source_channel", "source_thread_ts",
                                  "target_channel", "posture", "client"}
            missing = required_ft_kwargs - set(last_kwargs)
            if missing:
                return SmokeResult(
                    passed=False,
                    assertion=("forward_thread missing required kwargs: "
                               f"{sorted(missing)}; got {sorted(last_kwargs)}"),
                    journey=journey,
                )
            journey.append("step 5: forward_thread received valid kwargs "
                           "(no store= leak)")

            # ----- step 6 (Bug B): opener posted in C0XYZ with title ----
            target_posts = slack.posts_by_channel.get(CREATED_CHANNEL_ID, [])
            opener = next(
                (m for m in target_posts
                 if "Forwarded context:" in m["text"]),
                None,
            )
            if opener is None:
                return SmokeResult(
                    passed=False,
                    assertion=("no 'Forwarded context:' opener message in "
                               f"{CREATED_CHANNEL_ID}; opener creation broke"),
                    journey=journey,
                )
            journey.append("step 6: opener with title posted in created channel")

            # The source-thread reply must reference the real channel id,
            # not the literal placeholder "new-channel" (Bug B).
            source_posts = slack.posts_by_channel.get(SOURCE_DM_CHANNEL, [])
            created_reply = next(
                (m for m in source_posts
                 if "Created <#" in m["text"]),
                None,
            )
            if created_reply is None:
                return SmokeResult(
                    passed=False,
                    assertion=("no 'Created <#...>' confirmation posted in "
                               "source thread"),
                    journey=journey,
                )
            if "new-channel" in created_reply["text"]:
                return SmokeResult(
                    passed=False,
                    assertion=("source-thread confirmation references the "
                               "placeholder 'new-channel' instead of the "
                               f"real id {CREATED_CHANNEL_ID} "
                               "(Bug B — _default_create_channel missing)"),
                    journey=journey,
                )
            if CREATED_CHANNEL_ID not in created_reply["text"]:
                return SmokeResult(
                    passed=False,
                    assertion=("source-thread confirmation does not "
                               f"reference the created channel "
                               f"{CREATED_CHANNEL_ID}; text="
                               f"{created_reply['text']!r}"),
                    journey=journey,
                )
            journey.append("step 7 (Bug B): source-thread confirmation "
                           f"references real channel {CREATED_CHANNEL_ID}")

            # ----- step 7 (Bug C): on_message accepts private_channel ---
            if not _bot_on_message_accepts_private_channel():
                return SmokeResult(
                    passed=False,
                    assertion=("bot.py::on_message does not include "
                               "'private_channel' in its channel_type "
                               "allowlist — events from the share-flow "
                               "target channel would be dropped "
                               "(Bug C)"),
                    journey=journey,
                )
            journey.append("step 8 (Bug C): on_message allows private_channel")

            # ----- step 8 (Bug D): index has bot user → reuse on retry --
            from neo.channels.channel_membership import find_channel_for_members  # type: ignore
            cached = find_channel_for_members(
                store, {ALEX, DREW, BOT},
            )
            if not cached or cached.get("channel_id") != CREATED_CHANNEL_ID:
                return SmokeResult(
                    passed=False,
                    assertion=("channel_membership index missing "
                               f"{CREATED_CHANNEL_ID} for member set "
                               "{Alex, Drew, Bot}; second share would "
                               "duplicate the channel "
                               "(Bug D — target_set missed bot user)"),
                    journey=journey,
                )
            journey.append("step 9 (Bug D): index has C0XYZ with bot in set")

            # ----- step 9: a second 'add @drew' reuses, not creates -
            slack.calls.clear()  # focus the next-step assertion
            second_event = {
                "channel": "D_OWNER_DM_2", "ts": "1700000200.000300",
                "thread_ts": "1700000200.000300", "user": ALEX,
                "channel_type": "im",
            }
            second_targets = parse_share_intent(user_msg_text)
            second_result = share_handler.handle_share_request(
                second_event, slack, store,
                target_user_ids=second_targets, initiator=ALEX,
                now=1700000250,
            )
            if second_result != "proposed_reuse":
                return SmokeResult(
                    passed=False,
                    assertion=("second 'add @drew' returned "
                               f"{second_result!r}, expected "
                               "'proposed_reuse' — index lookup failed "
                               "(Bug D — duplicate channel would be created)"),
                    journey=journey,
                )
            journey.append("step 10: second share returns proposed_reuse")

            return SmokeResult(passed=True, journey=journey)

        finally:
            thread_forward.forward_thread = original_forward_thread  # type: ignore

    except Exception as e:
        return SmokeResult(
            passed=False,
            assertion=f"smoke crashed with {type(e).__name__}: {e}",
            trace=traceback.format_exc(),
            journey=journey,
        )


# ---------------------------------------------------------------------------
# CLI entry — the dispatcher invokes this as a subprocess.
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    argv = list(argv if argv is not None else sys.argv[1:])
    merged_sha = ""
    for i, arg in enumerate(argv):
        if arg == "--merged-sha" and i + 1 < len(argv):
            merged_sha = argv[i + 1]
            break
    result = run_smoke(merged_sha)
    print(result.to_text())
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
