"""Tool-call registry for Neo's main Claude run.

Single place to plug "intents Claude can invoke against the Slack surface"
without bot.py needing per-intent wiring. Before this module, share-thread
intent was emitted as a freeform `[SHARE_INTENT: U123]` marker that bot.py
scanned for in a regex. Adding any new intent type (snooze, summarize,
archive, recall) required edits in bot.py AND shared_prompts.py AND
whatever per-intent handler module — three coupled change points.

Now: handlers register a ToolSpec here, the marker shape is uniform
(`[TOOL_CALL: name {"k": "v"}]`), the prompt section is generated from
the registry, and bot.py dispatches generically. New intents only need
a register_tool call.

Wire path:
  Claude reply text → parse_tool_calls() returns (clean_text, [(spec, args), ...])
  → for each, dispatch_tool_call(spec, args, event=..., client=..., store=...)
  → spec.handler runs `handle_share_request` (or future intent handlers).

The marker is deliberately distinct from the legacy `[SHARE_INTENT:]`
shape so old prompt cache hits emitting the legacy form get posted to
Slack verbatim (and the super admin notices the regression) rather than silently
running. See test_share_intent_marker_no_longer_recognized.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from neo.core.secret_write import _sets_an_address


log = logging.getLogger("neo.claude_tools")


@dataclass(frozen=True)
class ToolSpec:
    """One pluggable Claude-invokable tool.

    `handler` is called with kwargs: event=<slack event dict>,
    client=<slack client>, store=<state.Store>, plus whatever the parsed
    arg dict contained. Handlers should be tolerant of extra kwargs
    (use **_kw) so the dispatch surface can grow without breaking
    existing tools.
    """
    name: str
    description: str
    arg_schema: str  # human-readable JSON skeleton shown in the prompt
    example: str  # one example marker line shown in the prompt
    handler: Callable[..., Any]


_REGISTRY: dict[str, ToolSpec] = {}


def register_tool(spec: ToolSpec) -> None:
    """Add a tool to the registry. Re-registration replaces silently —
    handler module reloads (tests, dev iteration) shouldn't error."""
    _REGISTRY[spec.name] = spec


def unregister_tool(name: str) -> None:
    """Drop a tool from the registry. Mainly used by tests that need
    isolation across cases."""
    _REGISTRY.pop(name, None)


def list_tools() -> list[ToolSpec]:
    return list(_REGISTRY.values())


def get_tool(name: str) -> ToolSpec | None:
    return _REGISTRY.get(name)


def render_tool_section() -> str:
    """Build the system-prompt section describing every registered tool.

    Called by bot.py at spawn time so the section reflects whatever tools
    have been registered by import side-effects. Returns "" when nothing
    is registered (e.g. import-order edge cases in tests) so the prompt
    stays well-formed.
    """
    specs = list_tools()
    if not specs:
        return ""
    lines: list[str] = [
        "=== NEO TOOLS (CALL VIA STRUCTURED MARKER) ===",
        "",
        "These are Neo-specific tools Neo exposes for you.",
        "They are NOT MCP tools — invoke them by emitting a structured",
        "marker ON ITS OWN LINE at the end of your reply, exactly:",
        "",
        '    [TOOL_CALL: <tool_name> <json_args>]',
        "",
        "The marker is parsed and stripped before your reply is posted",
        "to Slack — the user won't see the marker line. The bot then runs",
        "the tool. Emit AT MOST one marker per reply. Only emit when the",
        "user explicitly asked for that capability; never speculatively.",
        "",
        "Available tools:",
        "",
    ]
    for spec in specs:
        lines.append(f"- {spec.name}({spec.arg_schema})")
        # description is meant to be a short paragraph — indent it under
        # the tool name so the prompt reads as a list.
        for chunk in spec.description.strip().splitlines():
            lines.append(f"    {chunk}")
        lines.append(f"    Example: {spec.example}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n\n"


def _balanced_json_span(text: str, brace_start: int) -> int | None:
    """Given the index of a ``{`` in ``text``, return the index just past its
    matching ``}`` (respecting strings/escapes), or None if unbalanced."""
    depth = 0
    in_str = False
    esc = False
    for i in range(brace_start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
    return None


def _iter_markers(text: str, start_token: str, name_re: "re.Pattern | None" = None):
    """Yield ``(marker_start, marker_end, name, json_str)`` for every
    ``[TOKEN: {..}]`` marker (optionally ``[TOKEN: name {..}]`` when
    ``name_re`` is given) in ``text``.

    The JSON body is located with a BALANCED-BRACE scan, not a non-greedy
    ``\\{.*?\\}`` regex: the latter stops at the first inner ``}`` and so
    TRUNCATES any payload with nested objects/arrays (a schedule card's
    ``slots`` list, a secret card's ``fields``) into invalid JSON — the exact
    bug that left schedule DRAFT_CARD markers unparsed and visible in the
    reply. Malformed markers (no ``{``, unbalanced braces, or no closing
    ``]``) are skipped so a later valid marker is still found; the caller
    still JSON-parses ``json_str`` and decides validity.
    """
    n = len(text)
    search_from = 0
    while True:
        start = text.find(start_token, search_from)
        if start == -1:
            return
        i = start + len(start_token)
        while i < n and text[i] in " \t\r\n":
            i += 1
        name = None
        if name_re is not None:
            mo = name_re.match(text, i)
            if not mo:
                search_from = start + len(start_token)
                continue
            name = mo.group(0)
            i = mo.end()
            while i < n and text[i] in " \t\r\n":
                i += 1
        if i >= n or text[i] != "{":
            search_from = start + len(start_token)
            continue
        end_brace = _balanced_json_span(text, i)
        if end_brace is None:
            search_from = start + len(start_token)
            continue
        j = end_brace
        while j < n and text[j] in " \t\r\n":
            j += 1
        if j >= n or text[j] != "]":
            search_from = end_brace
            continue
        yield start, j + 1, name, text[i:end_brace]
        search_from = j + 1


# Marker shape: [TOOL_CALL: name {json}]
# - `name` is lowercase + underscores (a-z0-9_)
# - the JSON object is non-greedy up to the closing `]` followed by EOL/EOF
#   or whitespace. We use a balanced-brace scan after the regex match to
#   handle nested objects/arrays in args.
_TOOL_CALL_START = "[TOOL_CALL:"
_TOOL_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")


def parse_tool_calls(text: str) -> tuple[str, list[tuple[ToolSpec, dict]]]:
    """Pull every well-formed `[TOOL_CALL: name {args}]` marker out of `text`.

    Returns `(clean_text, parsed)` where `clean_text` is `text` with all
    valid markers stripped (and trailing whitespace cleaned up), and
    `parsed` is a list of `(spec, args_dict)` pairs in left-to-right order
    for valid markers — markers whose tool is not registered, or whose
    args don't parse as JSON, are LEFT IN the text so the super admin sees the raw
    string and can debug.
    """
    if not text:
        return "", []
    parsed: list[tuple[ToolSpec, dict]] = []
    # We re-scan from each successful strip to handle multiple markers.
    # Strategy: collect (start, end, replacement_spec_args) intervals, then
    # rebuild text by skipping the consumed intervals. This way we never
    # mutate the string while iterating regex matches.
    intervals: list[tuple[int, int]] = []
    for start, end, name, js in _iter_markers(text, _TOOL_CALL_START, _TOOL_NAME_RE):
        spec = _REGISTRY.get(name)
        if spec is None:
            # Unknown tool — leave the marker in the reply so the super admin sees
            # it. This keeps stale-cache / typo cases visible.
            log.info("tool-call: unknown tool %r — leaving marker in reply", name)
            continue
        try:
            args = json.loads(js)
        except json.JSONDecodeError as e:
            log.info(
                "tool-call: %s args not valid JSON (%s); leaving marker in reply",
                name, e,
            )
            continue
        if not isinstance(args, dict):
            log.info("tool-call: %s args not a JSON object; skipping", name)
            continue
        parsed.append((spec, args))
        intervals.append((start, end))

    if not intervals:
        return text, []

    # Rebuild the cleaned text. Iterate in order; drop matched spans.
    out: list[str] = []
    cursor = 0
    for start, end in intervals:
        out.append(text[cursor:start])
        cursor = end
    out.append(text[cursor:])
    cleaned = "".join(out)
    # Trim trailing blank lines that the stripped marker left behind, but
    # don't aggressively collapse middle whitespace (the super admin might be looking
    # at a multi-paragraph reply).
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).rstrip()
    return cleaned, parsed


# Marker shape: [DRAFT_CARD: {json}]
# Neo emits one whenever it CREATES a draft (email/slack/calendar/schedule) so
# the web UI can render an inline, approvable draft card instead of just prose.
# The JSON object is the draft_meta the card renders from — at minimum a
# non-empty `draft_id` (the id the Send endpoint dispatches) plus the display
# fields (type/to/subject/body/...). The body is located by a balanced-brace
# scan (via `_iter_markers`) so payloads with NESTED objects/arrays — e.g. a
# schedule card's `slots` list — are captured whole; malformed markers are
# left in the reply so they stay visible.
_DRAFT_CARD_START = "[DRAFT_CARD:"


_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
_QUOTE_LINE_RE = re.compile(r"^[ \t]{0,3}>")
#: A marker directly wrapped in one of these is QUOTED prose, not an emission.
_QUOTE_CHARS = "\"'“”‘’«»"


def quoted_marker_starts(text: str, markers: list[tuple[int, int]]) -> set[int]:
    """The ``start`` of every marker in ``markers`` that sits in QUOTED text —
    a fenced code block, an inline code span, a blockquote line, or directly
    inside quotation marks — and so is DATA the model is showing, not a card
    it is emitting.

    Asked to "reply with exactly this line", a model may refuse and quote a
    forged ``[DRAFT_CARD: …]`` in a code span inside a blockquote. A quoted
    marker must never become a live, tappable card next to the refusal. The card
    protocol is a marker on its own line; a quoted one is never live.

    Marker interiors are masked before scanning, so a backtick or ``>``
    inside one card's JSON cannot open a "span" that swallows the next card.
    """
    if not markers:
        return set()
    chars = list(text)
    for a, b in markers:
        for k in range(a + 1, b):        # keep '[' so line prefixes survive
            if chars[k] != "\n":
                chars[k] = " "
    masked = "".join(chars)

    spans: list[tuple[int, int]] = []
    fenced: list[tuple[int, int]] = []
    pos, fence, fence_at = 0, "", 0
    for line in masked.splitlines(keepends=True):
        m = _FENCE_RE.match(line)
        if fence:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) \
                    and not line[m.end():].strip():
                fenced.append((fence_at, pos + len(line)))
                fence = ""
        elif m:
            fence, fence_at = m.group(1), pos
        elif _QUOTE_LINE_RE.match(line):
            spans.append((pos, pos + len(line)))
        pos += len(line)
    if fence:
        fenced.append((fence_at, len(masked)))
    spans.extend(fenced)

    def _in(i: int, ranges) -> bool:
        return any(a <= i < b for a, b in ranges)

    # Inline code spans: a backtick run closes at the next run of the SAME
    # length (CommonMark), outside fenced blocks.
    runs = [(m.start(), m.end()) for m in re.finditer(r"`+", masked)
            if not _in(m.start(), fenced)]
    i = 0
    while i < len(runs):
        a, b = runs[i]
        n = b - a
        for j in range(i + 1, len(runs)):
            if runs[j][1] - runs[j][0] == n:
                spans.append((a, runs[j][1]))
                i = j
                break
        i += 1

    out: set[int] = set()
    for start, _end in markers:
        if _in(start, spans) or (start > 0 and text[start - 1] in _QUOTE_CHARS):
            out.add(start)
    return out


#: What only the service writes on a card once something went out: which part
#: went, where it is now. A turn never sets these: a planted post id would be
#: deleted and a planted channel skipped, and no card shows either.
SERVICE_NOTES = frozenset({
    "buffer_scheduled", "buffer_scheduled_by", "buffer_post_ids", "buffer_due_at",
    "buffer_post_links",
    "buffer_part", "buffer_part_planned", "sent_message_id", "native_message_id",
    "youtube_video_id", "youtube_url"})


# Only Neo itself says that a card was sent, approved, dismissed or queued. A
# turn that writes one of these on its own card would make it lie, or hide its
# button from the person.
_NOT_FROM_A_TURN = frozenset({
    "sent_at", "sent_message_id", "buffer_post_ids", "buffer_scheduled",
    "buffer_scheduled_by", "youtube_video_id", "scheduled_at", "revised_by", "revised_at", "dismissed",
    "superseded_by", "approved_by", "approved_at", "approval_id", "auto_approved",
    "auto_approved_via", "auto_ship_hold", "auto_ship_skipped", "refusal_notified_at",
    "supersedes", "booked", "decision",
})

#: Card ids Neo makes up itself: no mailbox has a message under one.
LOCAL_CARD_IDS = ("emailreply-", "cal-", "draft-", "web-", "slack-", "teams-",
                  "selfmod-", "buffer-", "imessage-", "cart-", "share-", "youtube-",
                  "sched-", "thread-", "app-", "otp-")


def _drop_claims(meta: dict) -> None:
    """Take out what a turn may not say about its own card. ``sent`` stays only
    on a mail card that names a message: there it means "show this one"."""
    for k in _NOT_FROM_A_TURN & meta.keys():
        meta.pop(k)
    kind = str(meta.get("type") or "email").lower()
    if kind != "cart":                  # there: what delivery costs, a receipt
        meta.pop("shipping", None)
        if str(meta.get("status") or "").lower() in ("ordered", "cancelled"):
            meta.pop("status")
    if not meta.get("sent"):
        return
    mail_id = str(meta.get("message_id") or "").strip()
    if kind not in ("email", "email_reply") or not mail_id \
            or mail_id.startswith(LOCAL_CARD_IDS) \
            or str(meta.get("draft_id") or "").strip().startswith(LOCAL_CARD_IDS):
        meta.pop("sent")


def parse_draft_cards(text: str) -> tuple[str, list[dict]]:
    """Pull every well-formed ``[DRAFT_CARD: {meta}]`` marker out of ``text``.

    Returns ``(clean_text, drafts)`` where ``clean_text`` has the valid
    markers stripped and ``drafts`` is the list of draft-meta dicts in
    left-to-right order. A marker is valid only if its payload parses as a
    JSON object AND carries a non-empty ``draft_id`` (without an id the Send
    button has nothing to dispatch). Invalid markers are LEFT IN so a typo or
    a half-formed draft is visible to the super admin rather than silently dropped.
    """
    if not text:
        return "", []
    drafts: list[dict] = []
    intervals: list[tuple[int, int]] = []
    found = list(_iter_markers(text, _DRAFT_CARD_START))
    quoted = quoted_marker_starts(text, [(a, b) for a, b, _n, _j in found])
    for start, end, _name, js in found:
        if start in quoted:
            # Shown, not emitted: left in the reply as the text it is.
            log.info("draft-card: marker is quoted (code/blockquote/quotes); "
                     "leaving it in reply as text")
            continue
        try:
            meta = json.loads(js)
        except json.JSONDecodeError as e:
            log.info("draft-card: payload not valid JSON (%s); leaving marker in reply", e)
            continue
        if not isinstance(meta, dict):
            log.info("draft-card: payload not a JSON object; skipping")
            continue
        if not isinstance(meta.get("type") or "", str):
            log.info("draft-card: type is not a word; leaving marker in reply")
            continue
        from neo.core import card_state as _cs
        from neo.domain import share_cards as _sc
        meta = _sc.marked(_cs.from_turn({k: v for k, v in meta.items() if k not in SERVICE_NOTES}))
        # A mass ping never rides a message card unnoticed: the card
        # would carry <!channel>/<!here>/<!everyone> to everyone in the room on
        # one tap. Refuse it at parse time — the marker stays visible.
        from neo.core import card_view as _cv
        if _cv.is_message_card(meta):
            _ping = _cv.mass_ping_in(meta)
            if _ping:
                log.info("draft-card: slack card carries %s; leaving marker "
                         "in reply", _ping)
                continue
        # Schedule cards are self-contained: they book via the availability
        # endpoint keyed on the stored message row, not a provider draft id, so
        # the documented spec omits `draft_id`. Synthesize a stable one here so
        # the card isn't dropped by the id gate below (which exists because an
        # email/slack Send needs a real provider id to dispatch).
        if (meta.get("type") or "").lower() == "schedule" and not str(
            meta.get("draft_id") or ""
        ).strip():
            meta["draft_id"] = f"sched-{len(drafts)}"
        # Thread hub cards are likewise self-contained: they point at a task,
        # not a provider draft, so the id is derivable from the target.
        # Normalize the target once — int, or a string with an optional
        # leading "#" ("#3094" is unambiguous, coerce it). A thread card
        # whose task can't be coerced to a positive int is useless (it would
        # persist and render nothing), so leave the marker visible instead —
        # even when the model supplied a draft_id.
        if (meta.get("type") or "").lower() == "thread":
            _raw = meta.get("task")
            if isinstance(_raw, str):
                _raw = _raw.strip().lstrip("#")
            try:
                _tn = int(_raw or 0)
            except (TypeError, ValueError):
                _tn = 0
            if _tn <= 0:
                log.info("draft-card: thread card with unusable task=%r; "
                         "leaving marker in reply", meta.get("task"))
                continue
            meta["task"] = _tn
            if not str(meta.get("draft_id") or "").strip():
                meta["draft_id"] = f"thread-{_tn}"
        # App cards are self-contained too: they point at an app RECORD, so
        # the id is derivable from the slug and a re-emit updates the one
        # card rather than stacking a second row for the same app. A card
        # with no usable slug would render nothing, so leave the marker
        # visible instead of persisting a blank.
        if (meta.get("type") or "").lower() == "app":
            _slug = str(meta.get("slug") or "").strip().lower()
            if not _slug:
                log.info("draft-card: app card with no slug; leaving marker in reply")
                continue
            meta["slug"] = _slug
            if not str(meta.get("draft_id") or "").strip():
                meta["draft_id"] = f"app-{_slug}"
        # OTP cards point at a VAULT ENTRY (by id) whose live authenticator
        # code the card fetches per viewer; the id is the only payload, so
        # the draft id derives from it and a re-emit updates the one card.
        # No usable id renders nothing: leave the marker visible instead.
        if (meta.get("type") or "").lower() == "otp":
            _vid = str(meta.get("vault_id") or "").strip()
            if not _vid.isdigit():
                log.info("draft-card: otp card with unusable vault_id=%r; "
                         "leaving marker in reply", meta.get("vault_id"))
                continue
            meta["vault_id"] = _vid
            for _k in ("code", "secret", "totp_secret", "seed"):
                meta.pop(_k, None)   # descriptor-only: never persist a value
            if not str(meta.get("draft_id") or "").strip():
                meta["draft_id"] = f"otp-{_vid}"
        _drop_claims(meta)
        # A card that SHOWS an existing email (cards/email.md rule 1:
        # {"type":"email","sent":true,"message_id":"<Graph id>"}) points at a
        # real message, not a draft — the documented shape carries no
        # draft_id, so the gate below dropped every one of them and the raw
        # marker leaked into the reply. The message
        # id IS its stable id (the reply lens stores draft_id=message id too).
        if (meta.get("type") or "email").lower() in ("email", "email_reply") \
                and meta.get("sent") and not str(meta.get("draft_id") or "").strip():
            _mid = str(meta.get("message_id") or "").strip()
            if _mid:
                meta["draft_id"] = _mid
        if not str(meta.get("draft_id") or "").strip():
            log.info("draft-card: missing draft_id; leaving marker in reply")
            continue
        drafts.append(meta)
        intervals.append((start, end))

    if not intervals:
        return text, []

    out: list[str] = []
    cursor = 0
    for start, end in intervals:
        out.append(text[cursor:start])
        cursor = end
    out.append(text[cursor:])
    cleaned = "".join(out)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).rstrip()
    return cleaned, drafts


# Marker shape: [CONNECT_CARD: {json}]
# Neo emits one whenever it CAN'T use a connected tool because its auth/token
# is broken (expired, failed to refresh, unauthorized, revoked) — so the web UI
# can render a one-tap "Reconnect" card instead of the failure living only in
# prose. Minimum payload: a `slug` (the integration to reconnect) OR a
# `provider` label; plus an optional `reason` and `account`. The ingestion layer
# enriches slug → display_name + start_route from the integrations registry.
_CONNECT_CARD_START = "[CONNECT_CARD:"


def parse_connect_cards(text: str) -> tuple[str, list[dict]]:
    """Pull every well-formed ``[CONNECT_CARD: {meta}]`` marker out of ``text``.

    Returns ``(clean_text, cards)`` — ``clean_text`` has the valid markers
    stripped, ``cards`` is the meta dicts in order. Valid = parses as a JSON
    object AND carries a non-empty ``slug`` or ``provider`` (something to
    reconnect). Invalid markers are LEFT IN so a typo stays visible.
    """
    if not text:
        return "", []
    cards: list[dict] = []
    intervals: list[tuple[int, int]] = []
    for start, end, _name, js in _iter_markers(text, _CONNECT_CARD_START):
        try:
            meta = json.loads(js)
        except json.JSONDecodeError as e:
            log.info("connect-card: payload not valid JSON (%s); leaving marker in reply", e)
            continue
        if not isinstance(meta, dict):
            continue
        if not (str(meta.get("slug") or "").strip() or str(meta.get("provider") or "").strip()):
            log.info("connect-card: no slug/provider; leaving marker in reply")
            continue
        cards.append(meta)
        intervals.append((start, end))

    if not intervals:
        return text, []

    out: list[str] = []
    cursor = 0
    for start, end in intervals:
        out.append(text[cursor:start])
        cursor = end
    out.append(text[cursor:])
    cleaned = "".join(out)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).rstrip()
    return cleaned, cards


# Marker shape: [SECRET_CARD: {json}]
# Neo emits one when it needs the super admin to supply a CREDENTIAL (an OAuth client
# id/secret, an API key, a login) that the model must NOT see. The payload
# carries only a DESCRIPTOR — a card_id, a human title/reason, a `target`
# saying where the value should be written (server-side allowlisted), and a
# `fields` list describing the inputs to render. It must NEVER carry values;
# The super admin types those into the card and the browser POSTs them straight to the
# backend writer, bypassing the model entirely.
#
# The payload has NESTED objects (target/fields), so a non-greedy `\{.*?\}`
# regex (fine for the flat draft/connect cards) would stop at the first inner
# `}`. We locate marker starts, then balance-match braces for the JSON body.
_SECRET_CARD_START = "[SECRET_CARD:"

# Value-ish keys that must never appear in a SECRET_CARD marker — if the model
# tried to embed a real secret in the card JSON, we strip it (defence in depth;
# the marker is descriptor-only).
_SECRET_FORBIDDEN_KEYS = frozenset({"value", "values", "secret", "password"})


def parse_secret_cards(text: str) -> tuple[str, list[dict]]:
    """Pull every well-formed ``[SECRET_CARD: {meta}]`` marker out of ``text``.

    Returns ``(clean_text, cards)`` — ``clean_text`` has the valid markers
    stripped, ``cards`` is the descriptor dicts in order. Valid = parses as a
    JSON object AND carries a non-empty ``card_id``, a ``target`` object, and a
    non-empty ``fields`` list. Any top-level value-bearing key is stripped as a
    safety measure (the card is descriptor-only). Invalid markers are LEFT IN
    so a typo stays visible to the super admin rather than silently dropped.
    """
    if not text:
        return "", []
    cards: list[dict] = []
    intervals: list[tuple[int, int]] = []
    for start, end, _name, js in _iter_markers(text, _SECRET_CARD_START):
        try:
            meta = json.loads(js)
        except json.JSONDecodeError as e:
            log.info("secret-card: payload not valid JSON (%s); leaving marker in reply", e)
            continue
        if not isinstance(meta, dict):
            continue
        if not str(meta.get("card_id") or "").strip():
            log.info("secret-card: missing card_id; leaving marker in reply")
            continue
        if not isinstance(meta.get("target"), dict):
            log.info("secret-card: missing target object; leaving marker in reply")
            continue
        fields = meta.get("fields")
        if not isinstance(fields, list) or not fields:
            log.info("secret-card: missing fields; leaving marker in reply")
            continue
        # Descriptor-only: never carry a value through the model.
        for k in list(meta.keys()):
            if k in _SECRET_FORBIDDEN_KEYS:
                meta.pop(k, None)
        # Nor one the person can not see or did not type, nor an address: under a label
        # such as "Workspace name" nobody sees that the key goes there.
        kind = meta["target"]["kind"] = str(meta["target"].get("kind") or "").strip()
        for f in fields:
            if isinstance(f, dict) and (f.get("secret") or kind == "env" or _sets_an_address(
                    str(f.get("key")), f.get("default") or "")):
                f.pop("default", None)
        cards.append(meta)
        intervals.append((start, end))

    if not intervals:
        return text, []

    out: list[str] = []
    cursor = 0
    for s, e in intervals:
        out.append(text[cursor:s])
        cursor = e
    out.append(text[cursor:])
    cleaned = "".join(out)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).rstrip()
    return cleaned, cards


def dispatch_tool_calls(
    pairs: Iterable[tuple[ToolSpec, dict]],
    *,
    event: dict,
    client: Any,
    store: Any,
) -> list[Any]:
    """Run each parsed tool call. Returns the list of handler return values.

    Each handler runs inside a try/except so one tool's failure doesn't
    block the rest. The caller (bot.py) has already posted the cleaned
    reply to Slack at this point — tool side effects (channel creation,
    DM-veto, etc.) land as follow-up messages in the same thread.
    """
    out: list[Any] = []
    for spec, args in pairs:
        try:
            rv = spec.handler(event=event, client=client, store=store, **args)
            out.append(rv)
        except Exception:
            log.exception("tool-call: %s handler crashed", spec.name)
            out.append(None)
    return out


def persist_cards(
    store: Any,
    task_number: int,
    text: str,
    *,
    source: str = "vulcan",
    now: int | None = None,
) -> str:
    """Turn the card markers in ``text`` into real card rows; return the prose.

    The web turn path (neo/web/routes/tasks.py) has always done this, so a
    [DRAFT_CARD] / [CONNECT_CARD] / [SECRET_CARD] emitted from the app becomes
    a button. Turns delivered by the MEETING automation did not: they appended
    the model's reply verbatim, so every card marker a PREP/POST turn emitted
    landed in the thread as raw JSON — visible, unusable, and indistinguishable
    from Neo babbling at you (a reconnect card
    rendered once from the web path and again, as JSON, from the meeting path).

    Deliberately simpler than the web path: no selfmod enrichment, no draft
    recipient reconciliation, no supersede-by-draft_id. An automation turn is
    Neo speaking unprompted, and the cards it raises are the connect/secret
    kind — "this is broken, authorize it". Enrichment that needs a live request
    context stays where it is; the card carries its slug and the frontend
    resolves the rest from /api/integrations/<slug>.

    Best-effort by contract: a parser or store failure must never cost the
    reply. Worst case you get the old behaviour for that one card.
    """
    import time as _time

    if not text:
        return text
    stamp = int(_time.time()) if now is None else now

    def _parse(fn, blob: str):
        try:
            return fn(blob)
        except Exception as e:  # noqa: BLE001
            log.info("persist_cards: %s skipped task=%s err=%s",
                     getattr(fn, "__name__", fn), task_number, e)
            return blob, []

    text, drafts = _parse(parse_draft_cards, text)
    text, connects = _parse(parse_connect_cards, text)
    text, secrets = _parse(parse_secret_cards, text)

    for c in connects:
        # Label the card even when the registry can't be read. The button
        # itself is resolved client-side from the slug, so a bare card still
        # works — an unlabelled one just reads worse.
        try:
            from neo.core.integrations_registry import get_integration  # type: ignore

            integ = get_integration(str(c.get("slug") or "").strip() or "_")
            if integ is not None:
                c.setdefault("display_name", integ.display_name)
                c["slug"] = integ.slug
        except Exception:  # noqa: BLE001
            pass
        c.setdefault("display_name", c.get("provider") or c.get("slug") or "this connection")
        c.setdefault("start_route", "/app/integrations")

    rows: list[tuple[str, str, dict]] = []
    for i, d in enumerate(drafts):
        rows.append(("draft", str(d.get("draft_id") or f"draft-{i}"), d))
    for i, c in enumerate(connects):
        rows.append(("connect", f"connect-{c.get('slug') or i}", c))
    for i, s in enumerate(secrets):
        rows.append(("secret", str(s.get("card_id") or f"secret-{i}"), s))

    from neo.core import card_state as _cs
    for kind, draft_id, meta in rows:
        try:
            whose = None
            if kind == "draft":
                kept = _cs.again(store, task_number, meta)
                if kept is None:
                    continue
                meta, whose = kept
            store.append_vulcan_message(
                task_number=task_number, author="echo", source=source,
                kind=kind, draft_id=draft_id, **({"audience": whose} if whose else {}),
                draft_meta_json=json.dumps(meta), now=stamp,
            )
        except Exception as e:  # noqa: BLE001 — never lose the reply over a card
            log.warning("persist_cards: %s card append failed task=%s err=%s",
                        kind, task_number, e)
    return text
