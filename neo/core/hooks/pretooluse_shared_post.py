"""Pre-tool-use hook — gate Slack posts to multi-user channels.

The gap being closed:
Neo can be asked to post into a Slack channel that has people
beyond the primary user + bot (teammates, external partners). Some of those
posts are fine ("a project status with a teammate"), some need the primary user's
sign-off ("a financial detail with an external partner"), and some
must never go through ("OAuth token", "bank routing #"). Until now
there was no tool-level gate — only the prompt-level "be careful"
language, which the model can ignore (the email auto-send gate is the
precedent for this whole hook pattern).

This hook reads each chat.postMessage / slack_send_message tool call:

  1. If every channel in the call is the primary user's own DM with the bot →
     exit 0 instantly. That DM is the privacy boundary, not a leak.
  2. Else load <code dir>/rules/share_judgment.md and classify
     the proposed message via share_judgment.classify_pending_share.
  3. If 'refuse' → exit 2 with stderr explaining the always-refuse
     match, so Claude redirects to the primary user's DM instead.
  4. Anything else → post the proposed message to the primary user's DM with an
     approval prompt, wait for that person's press of a button, append the
     decision back to the rules file so the bot learns. No wording of the
     message lets it through without that press.
  5. Timeout → block (fail-safe).

Registered via the PreToolUse matcher in
neo/core/hooks/settings.example.json. Reuses the polling primitives
from pretooluse_email_send.py so we don't drift between the two
approval flows.
"""
from __future__ import annotations

import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

# Allow `python pretooluse_shared_post.py`: put the code root (three
# levels up from neo/core/hooks) on sys.path so neo.* imports resolve.
_HOOK_DIR = Path(__file__).resolve().parent
_CODE_ROOT = _HOOK_DIR.parents[2]
if str(_CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT))

from neo.core.hooks.pretooluse_email_send import (  # noqa: E402
    NO_APPROVER,
    NO_BUTTON,
    TOO_BIG,
    approval_setup,
    ask_person,
    ask_service,
    dm_channel,
    field_name,
    hook_main,
    is_slack_post,
    leaves,
    other_fields,
    show,
    too_big,
)
from neo.channels.share_judgment import (  # noqa: E402
    RULES_PATH,
    append_decision,
    classify_pending_share,
    load_rules,
)


EXIT_ALLOW = 0
EXIT_BLOCK = 2


def is_share_tool(tool_name: str, tool_input: Any = None) -> bool:
    """True if this tool name looks like a Slack post that could go to
    a channel other than the primary user's DM with the bot."""
    return is_slack_post(tool_name or "")


# Fields that say how a post looks or which thread it joins, not where it goes.
_HARMLESS = {"text", "content", "message", "body", "blocks", "attachments", "threadts",
             "replybroadcast", "mrkdwn", "parse", "linknames", "unfurllinks", "unfurlmedia",
             "username", "iconemoji", "iconurl"}
# Fields of a post to the person's own chat that may hold more than one value.
_RICH = {"blocks", "attachments"}
# Slack takes 40,000 characters; no real post comes near this.
MAX_CHARS = 256_000
_TEXT_KEYS = ("text", "content", "message", "body")


def _names_a_channel(path: tuple[str, ...]) -> bool:
    """A field that can name where the post goes. Outside the known text
    fields every unknown field counts, so a new spelling is asked about."""
    names = [field_name(p) for p in path]
    return (not names or names[0] not in _HARMLESS
            or any("channel" in n or "conversation" in n or n.startswith(("to", "recipient", "user"))
                   for n in names[1:]))


_CHANNEL_RE = re.compile(r"[CDGUW][A-Z0-9]{5,14}|#?[a-z]+([-_][a-z]+)*")


def _for_the_rules(found: list[tuple[tuple[str, ...], str]]) -> str:
    """The channels of a post as the rules file may keep them: only what looks
    like one, from a field named for it. Anything else may be the secret."""
    known = {" ".join(v.split()): None for p, v in found
             if p and re.search("channel|conversation", field_name(p[-1]))
             and _CHANNEL_RE.fullmatch(v.strip()) and len(v) <= 40}
    return ", ".join(known)[:200] or "a channel not named here"


def extract_post_preview(tool_input: dict[str, Any]) -> dict[str, Any]:
    """Every channel and every text in the call.

    Slack MCPs vary: native chat.postMessage uses {channel, text};
    slack_send_message uses {channel, content}; some wrappers nest
    under {message: {...}}. ``text`` is what is judged: all values, also
    joined without gaps so a word split over two blocks is still seen.
    """
    found = list(leaves(tool_input))
    channels: dict[str, None] = {}
    rest = []
    main_key = next((k for k in _TEXT_KEYS if isinstance(tool_input, dict)
                     and isinstance(tool_input.get(k), str) and tool_input[k].strip()), "")
    for path, value in found:
        if _names_a_channel(path):
            channels[value or ".".join(path)] = None
        elif value and path != (main_key,):
            rest.append((path, value))
    main_text = tool_input[main_key] if main_key else ""
    joined: dict[str, list[str]] = {}   # per top-level field, its texts without gaps
    for p, v in found:
        if field_name(p[-1] if p else "") not in ("type", "style"):
            root = field_name(p[0]) if p else ""
            joined.setdefault(root, []).append(v)
    return {
        "channels": list(channels),
        "channel": ", ".join(channels),
        "main": main_text,
        "other": other_fields(rest),
        "known": _for_the_rules(found),
        "text": "\n".join([main_text, *(v for _p, v in found), *map("".join, joined.values())]).strip(),
        "summary": " ".join((main_text or " ".join(v for _p, v in rest)).split()),
    }


def only_to_primary_dm(tool_input: Any, primary_dm: str) -> bool:
    """True if the call is a plain post to the primary user's own DM: known
    fields only, and every field that names a channel names that DM."""
    if not isinstance(tool_input, dict):
        return False
    named = False
    for key, value in tool_input.items():
        name = field_name(str(key))
        if name in ("channel", "channelid"):
            if not (isinstance(value, str) and is_primary_dm(value, primary_dm)):
                return False
            named = True
        elif name not in _HARMLESS or (isinstance(value, (dict, list)) and name not in _RICH):
            return False
    return named


def is_primary_dm(channel: str, primary_dm: str) -> bool:
    """True if the target channel is the primary user's own DM with the bot."""
    if not channel:
        # No channel resolved → don't classify as primary-user-only DM. Fall
        # through to the gate so we err on the side of caution.
        return False
    if not primary_dm:
        return False
    return channel.strip() == primary_dm.strip()


def _build_confirm_prompt(
    *, tool_name: str, preview: dict[str, Any], asked_by: str, approval_id: str,
) -> str:
    channels = ", ".join(f"`{show(c, 200)}`" for c in preview["channels"][:20]) or "`&lt;unknown&gt;`"
    more = len(preview["channels"]) - 20
    return (
        f":octagonal_sign: *Neo wants to POST to a shared channel* "
        f"(approval `{approval_id}`)\n"
        + (f"• Asked by: {show(asked_by, 200)}\n" if asked_by else "") +
        f"• Tool: `{show(tool_name, 200)}`\n"
        f"• Channel: {channels}{f' and {more} more NOT shown' if more > 0 else ''}\n"
        f"• Message:\n```\n{show(preview['main'], 500, lines=True) or '<empty>'}\n```\n"
        f"{preview['other']}\n"
    )


def run(
    payload: dict[str, Any],
    client: Any | None,
    *,
    rules_path: Path | str | None = None,
    primary_dm: str = "",
    timeout_sec: float,
    poll_interval_sec: float,
    approver: str = "",
    asked_by: str = "",
    buttons: bool = True,
    link: str = "",
    classifier: Callable[[str, list[str], dict[str, list[str]]], str] | None = None,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[int, str]:
    """Core decision function — separated from main() so tests can drive
    it with a fake clock + fake Slack client + an in-memory rules file.

    Returns (exit_code, stderr_msg). Non-zero exit blocks the tool call.
    """
    tool_name = payload.get("tool_name") or ""
    if not is_share_tool(tool_name):
        return EXIT_ALLOW, ""

    tool_input = payload.get("tool_input") or {}
    if too_big(tool_input) or sum(len(v) for _p, v in leaves(tool_input)) > MAX_CHARS:
        return EXIT_BLOCK, f"shared-channel post blocked: {TOO_BIG}"
    preview = extract_post_preview(tool_input)
    channel = " ".join(preview["channel"].split())[:200]
    known = preview["known"]        # for what is kept: no text of the call
    text = preview["summary"]

    # Rule 1 from the ticket: the primary user's own DM → exit 0 instantly.
    if (only_to_primary_dm(tool_input, primary_dm)
            and all(is_primary_dm(c, primary_dm) for c in preview["channels"])):
        return EXIT_ALLOW, ""

    rules = load_rules(rules_path)
    # Recipients aren't always knowable from tool_input alone, so we
    # pass the channel as a coarse hint. The classifier mostly inspects
    # text content for sensitive-category hits.
    category = classify_pending_share(preview["text"], preview["channels"], rules,
                                      classifier=classifier)

    if category == "refuse":
        # Always-refuse: append the learned bullet so the primary user can review
        # later, then block. No DM round-trip — the rule already says
        # never share this.
        try:
            append_decision(
                "refuse",
                # The text may BE the secret: it is not kept.
                f"auto-blocked post to {known}",
                reason="matched always-refuse rule via hook",
                path=rules_path,
            )
        except Exception:
            pass
        return EXIT_BLOCK, (
            f"shared-channel post blocked: always-refuse rule matched. "
            f"This content (channel {known}) is "
            f"primary-user-only — use the primary user's DM, not a shared channel."
        )

    # Everything else → DM the primary user for sign-off.
    if client is None:
        return EXIT_BLOCK, (
            f"shared-channel post blocked: Slack approval channel not "
            f"configured (no SLACK_BOT_TOKEN). Move the message to "
            f"the primary user's DM or wait for them to approve manually."
        )
    if not approver:
        return EXIT_BLOCK, f"shared-channel post blocked: {NO_APPROVER}."
    if not (buttons or link):
        return EXIT_BLOCK, f"shared-channel post blocked: {NO_BUTTON}."

    approval_id = uuid.uuid4().hex[:8]
    prompt = _build_confirm_prompt(
        tool_name=tool_name,
        preview=preview,
        asked_by=asked_by,
        approval_id=approval_id,
    )
    parent_ts, decision, signal = ask_person(
        client, approver, prompt, buttons=buttons, link=link, timeout_sec=timeout_sec,
        poll_interval_sec=poll_interval_sec, now=now, sleep=sleep)
    if signal == TOO_BIG:
        return EXIT_BLOCK, f"shared-channel post blocked: {TOO_BIG}"
    if not parent_ts:
        return EXIT_BLOCK, (
            f"shared-channel post blocked: failed to post approval prompt "
            f"to the primary user's DM. Hold the message and try again."
        )

    situation = (
        f"post to {known}: "
        f"{text[:140].rstrip() or '<empty>'}"
    )

    if decision == "approve":
        try:
            client.update_message(parent_ts, (
                f":white_check_mark: Approved (`{approval_id}`) — "
                f"posting to {show(channel, 200) or 'unknown'} (signal: {show(signal, 80)})"
            ))
        except Exception:
            pass
        try:
            append_decision(
                "approved",
                situation,
                reason=f"the primary user approved via DM hook ({signal})",
                path=rules_path,
            )
        except Exception:
            pass
        return EXIT_ALLOW, ""

    label = "Blocked (timeout)" if decision == "timeout" else "Blocked"
    try:
        client.update_message(parent_ts, (
            f":x: {label} (`{approval_id}`) — kept private "
            f"(signal: {show(signal, 200)})"
        ))
    except Exception:
        pass
    try:
        # Only persist as an always-refuse if the primary user actively denied.
        # A timeout is a fail-safe block, not a learned rule.
        if decision == "deny":
            append_decision(
                "refuse",
                situation,
                reason=f"the primary user denied via DM hook ({signal})",
                path=rules_path,
            )
    except Exception:
        pass
    stderr_msg = (
        f"shared-channel post not approved ({decision}: {signal}); "
        f"tool call {tool_name} blocked. Move the message to the primary user's DM "
        f"or rephrase to remove the sensitive content."
    )
    return EXIT_BLOCK, stderr_msg


def answer(payload: dict[str, Any], env: Any, asked_by: str = "") -> tuple[int, str]:
    """This guard's (exit code, message) for one tool call. For the Neo
    service only: a press reaches no other process."""
    if not is_share_tool(payload.get("tool_name") or ""):
        return EXIT_ALLOW, ""
    return run(
        payload,
        rules_path=env.get("SHARE_JUDGMENT_RULES_PATH") or RULES_PATH,
        primary_dm=dm_channel(env),
        asked_by=asked_by,
        **approval_setup(env),
    )


def main(
    stdin: Any = None,
    stderr: Any = None,
    env: dict[str, str] | None = None,
) -> int:
    """Hook entry point. Reads Claude Code PreToolUse JSON on stdin."""
    return hook_main(ask_service(Path(__file__).name, is_share_tool), stdin, stderr, env)


if __name__ == "__main__":
    sys.exit(main())
