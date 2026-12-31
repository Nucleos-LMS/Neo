"""Pre-tool-use hook — gate email-send tools behind a Slack approval prompt.

Why: a model can ignore a prompt-level "NEVER auto-send" directive and call
`send_draft` anyway, so an unapproved send must be blocked by code.

Prompt-level guards are not enough — the model can ignore them. This
hook is the tool-level gate: when Claude attempts any send_draft /
send_message / gmail_send tool, a question goes to the primary user's Neo DM
and only that person's own press of Approve lets the tool run (in Slack, or on
the page the question links to). A typed "yes" and a ✅ reaction are no yes: a
program holding the person's Slack key can make both. A typed "no" and a ❌ do
stop it. Anything else, or a timeout, exits 2 with a stderr message that Claude
sees, instructing it to use create_or_update_draft instead.

The question is always put by the Neo service (``answer`` runs there, in
neo/web/routes/send_approval.py), never by the turn: a press is recorded in the
service's memory, where the turn cannot write it (neo/core/send_questions.py).
Run as a hook, this file only passes the call on.

Registered via PreToolUse matcher in claude_code settings.json — see
neo/core/hooks/settings.example.json for the snippet.
"""
from __future__ import annotations

import base64
import email
import email.policy
import functools
import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

# run_guard.py starts this file by path: put the code root on sys.path.
_CODE_ROOT = str(Path(__file__).resolve().parents[3])
if _CODE_ROOT not in sys.path:
    sys.path.insert(0, _CODE_ROOT)

from neo.core import send_questions  # noqa: E402

# Matcher for tool names. Catches any tool whose name contains a send
# verb — works across MCPs and survives rename churn.
SEND_TOOL_RE = re.compile(
    r"send[-_]?draft|send[-_]message|send[-_]?e?-?mail|gmail[-_]?send|superhuman[-_]?send"
    r"|(reply|forward)[-_]?((to|all)[-_]?)*e?mail",
    re.IGNORECASE,
)

# Slack posts, which pretooluse_shared_post.py judges (it reads this pattern,
# and settings.example.json registers it for the same names). Case-sensitive
# like Claude Code's own matcher, so no name can fall between the two guards.
SLACK_POST_RE = re.compile(
    r"chat[._]postMessage|slack_send_message|slack_post_message|chat_post_message"
    r"|chat[._]scheduleMessage|slack_schedule_message|slack_reply_to_thread"
    r"|chat[._]update|chat[._]postEphemeral|chat[._]meMessage|slack_update_message"
    r"|conversations_add_message|^mcp__(?i:.*post[-_]?message(?!s))"
)

# Any other tool of an outside service ("mcp__...") is judged by the words of its name.
_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_LOOKS = {"get", "list", "read", "search", "find", "fetch", "show", "view", "count", "check", "suggest"}
_UNDO = {"cancel", "unschedule"}
_INPUTS = {"key", "keys", "keyboard", "keypress", "keystroke", "keystrokes", "input", "inputs", "click", "clicks"}
_MOVES = {"navigate", "go", "port", "fast", "step", "skip", "seek", "browser", "history"}
_JOINS = {"and", "or", "then"}
_MAIL_WORDS = {"send", "email", "mail", "message", "messages", "draft", "post", "sms", "text", "reply"}
_NOT_SENDS = {"sender", "senders", "sending", "sendgrid", "sendbird", "sendinblue"}


def _outside_words(name: str) -> list[str]:
    if not name.startswith("mcp__"):
        return []
    return [w.lower() for w in _WORD_RE.findall(name.rsplit("__", 1)[-1])]


def _says_it_sends(name: str) -> bool:
    words = _outside_words(name)
    for i, w in enumerate(words):
        before, after = words[:i], words[i + 1:]
        one = not _JOINS & set(words)    # the name says one thing, not "draft and send"
        if one and (_UNDO & set(before) or w == "resend" and _LOOKS & set(after[:1])):
            continue                     # "cancel_scheduled_send"
        looks = one and any(b in _LOOKS and not (
            b == "list" and {*before[:n][-1:]} & {"mailing", "contact", "distribution", "shared"}
            or b == "check" and before[n + 1:n + 2] == ["in"]) for n, b in enumerate(before))
        if w not in _NOT_SENDS and (w.startswith("send") or w.endswith("send")):
            if {*after[:1]} & _INPUTS or after in (["command"], ["request"]):
                continue                 # a browser's, a terminal's or a debugger's
            if looks and (w == "sends" or words[0] == "get" and not after):
                continue
            if looks and after and after[0] not in _MAIL_WORDS | {"campaign", "invoice"}:
                continue                 # "get_send_status", but not "mailing_list_send"
            return True
        if w in ("reply", "replyto", "replyall", "forward"):
            if looks or "comment" in after or one and ("draft" in before or after in (["draft"], ["all", "draft"])):
                continue
            if w == "forward" and ({*before[-1:]} & _MOVES or {*after[:1]} & {"port", "ports", "geocode"}):
                continue
            return True
        if not looks and w in ("respond", "schedule") and _MAIL_WORDS & set(after):
            return True
    return False


def is_slack_post(name: str) -> bool:
    """A post pretooluse_shared_post.py judges."""
    if SLACK_POST_RE.search(name):
        return True
    words = _outside_words(name)
    at = words.index("post") if "post" in words else len(words)
    return bool({"message", "messages"} & set(words[at + 1:at + 4])) and (
        bool(_JOINS & set(words)) or not (_LOOKS | _UNDO) & set(words[:at]))


# Tools that reach other people without saying "send": comments and reviews on
# documents, tickets and code, invitations, sharing, publishing. The words also
# stand in the matcher in settings.example.json, or this guard never runs.
_MAKES = {"create", "add", "submit", "write", "update", "edit", "make", "post", "put", "insert", "set",
          "grant", "manage", "push", "trigger", "launch", "start", "activate", "resume", "schedule",
          "upsert", "leave", "request", "save", "change", "schedules"}
_READS = _LOOKS | {"retrieve", "analyze", "describe", "scrape", "extract", "preview", "query", "summarize",
                   "download", "inspect"}
_TAKES_BACK = _UNDO | {"remove", "delete", "resolve", "unresolve", "unshare", "revoke", "hide",
                       "accept", "decline", "reject", "ignore", "dismiss", "draft"}
# These say it as a verb; the next ones only next to a word of _MAKES.
_REACHES = {"comment", "invite", "share", "publish", "republish", "broadcast", "announce", "notify",
            "tweet", "retweet", "sms", "dm"}
_REACHES_IF_MADE = {"comments", "review", "reviews", "reviewer", "reviewers", "invites", "invitation",
                    "invitations", "invitee", "invitees", "attendee", "attendees", "guest", "guests",
                    "shares", "sharing", "permission", "permissions", "collaborator", "collaborators",
                    "announcement", "announcements", "notification", "notifications", "posts",
                    "tweets", "broadcasts"}
_RUNS = {"launch", "start", "trigger", "activate", "schedule", "resume", "run", "execute"}
_WRITES_TO = {"email", "mail", "message", "dm", "text", "sms", "ping", "contact"}
_PEOPLE = {"user", "users", "customer", "customers", "client", "clients", "contact", "contacts",
           "team", "channel", "everyone", "all", "group", "person", "people", "member", "members",
           "employee", "employees", "subscriber", "subscribers", "lead", "leads", "candidate",
           "candidates", "attendees", "guests", "participants"}
_NOT_POSTS = {"request", "requests", "process", "processing", "install", "hook", "mortem"}


def _reaches_people(name: str) -> bool:
    words = _outside_words(name)
    if words[:2] == ["api", "post"]:     # "API-post-search": how it is called, not what it does
        words = words[2:]
    one = not _JOINS & set(words)
    verbs = _READS | _TAKES_BACK | _MAKES
    for i, w in enumerate(words):
        before, after = words[:i], words[i + 1:]
        kept = w not in ("publish", "republish") and "submit" not in words   # a draft stays one
        first = next((b for b in before if b in verbs and (kept or b != "draft")), "")
        nxt = {*after[:1]}
        if one and (first in _READS | _TAKES_BACK and not _MAKES & set(after)
                    or kept and ("draft" in before or after == ["draft"] and (i or w == "comment"))
                    or kept and "pending" in words and w in ("comment", "review")
                    or nxt & {"count", "history", "mode", "screen"}
                    or nxt & {"get", "search", "find", "fetch", "read"} and not _MAKES & set(after)
                    or after == ["list"] and w in ("comment", "post", "tweet")
                    or w.startswith("notif") and nxt & {"settings", "preferences", "subscription"}):
            continue                     # "list_comments", "delete_comment", "create_comment_draft"
        made = _MAKES & set(before + after) - (
            {"request"} if {"pull", "merge"} & set(words) and "request_review" not in name else set())
        to_all = not after or after[0] in ("to", "for")
        if (w in _REACHES or w.endswith("comment")
                or w in _REACHES_IF_MADE and made
                or w in ("shared", "public") and nxt & {"link", "url", "note", "reply"} and made
                or w == "public" and to_all and {"make", "set", "change"} & made
                or w == "access" and to_all and made - {"request"}
                or w == "ownership" and {"transfer", "change", "set"} & set(before)
                or w in ("member", "members") and "add" in before
                or w in ("user", "users", "person", "people") and "add" in before
                and {"group", "channel", "team", "chat"} & set(after)
                or w == "message" and made and not {"mail", "email"} & set(before)
                and (not after or after[0] in ("to", "in", "for"))
                or w == "post" and not nxt & _NOT_POSTS
                or w in ("campaign", "campaigns", "newsletter") and _RUNS & set(before + after)
                or w in _WRITES_TO and not made and nxt & _PEOPLE and after[1:2] != ["by"]
                or w in ("deliver", "dispatch") and _MAIL_WORDS & set(after)
                or w == "enroll" and _PEOPLE & set(after)
                or w == "phone" and nxt == {"call"} and {"make", "place", "start"} & set(before)
                or w == "signature" and nxt & {"request", "requests"} and made - {"request"}
                or w == "envelope" and "create" in before
                or w == "story" and before[-1:] == ["task"] and made
                or w == "update" and before[-1:] == ["status"] and {"create", "post", "add", "save"} & set(before)
                or w == "upload" and "slack" in name.lower()
                or w == "call" and before[-1:] == ["make"] and not after):
            return True
    return False


# What only the call itself shows: an event that has guests, reviewers of a new
# pull request, and a tool that runs another one ("execute_tool" with the real
# tool's name in a field).
_EVENTS = {"event", "events", "meeting", "meetings", "appointment", "appointments", "booking", "bookings",
           "calendar", "call"}
_GUESTS_RE = re.compile(r"(?!remove|max|min|num|exclude)[a-z]*(attendee|guest|invitee|participant)s?"
                        r"(emails?|emailaddress(es)?|list|address(es)?|toadd)?")
_REVIEWERS_RE = re.compile(r"[a-z]*reviewers?(ids?|logins?)?")
_TELLS_GUESTS = {"sendupdates", "sendnotifications", "sendinvitations", "sendinvites", "notifyattendees",
                 "notificationlevel"}
_NOBODY = {"", "none", "false", "true", "null", "[]", "{}"}
_RUNNERS = {"execute", "run", "call", "invoke", "perform", "use", "dispatch", "proxy", "request"}
_RUN_WHAT = {"tool", "tools", "action", "actions", "function", "functions"}
_RUN_ALSO = {"mcp", "api", "raw", "remote", "http"}
# The first ones name a tool wherever they stand; the next ones not among the
# inner tool's own arguments, where a "name" or "method" is something else.
_TOOL_FIELDS = {"tool", "tools", "toolname", "toolnames", "toolslug", "toolid", "toolidentifier"}
_TOOL_FIELDS_OUTSIDE = _TOOL_FIELDS | {
    "slug", "action", "actions", "actionname", "actionid", "actionkey", "function", "functionname",
    "name", "id", "method", "operation"}
_URL_FIELDS = {"url", "uri", "endpoint", "path"}
_ARGUMENTS = {"arguments", "args", "params", "parameters", "input", "toolinput", "payload", "body", "data"}
# A guard that is still thinking when its time is up stops nothing, so what a
# call can make it look at is limited; past the limit the person is asked.
_MAX_STEPS = 200_000
_MAX_EVENT_STEPS = 20_000
_MAX_INNER = 50
_MAX_FIELD = 200


def _inner_tools(name: str, tool_input: Any) -> Iterator[str]:
    """The names of the tools a runner is told to run."""
    words = set(_outside_words(name))
    if not (_RUNNERS & words and (_RUN_WHAT & words or words <= _RUNNERS | _RUN_ALSO)):
        return
    steps, seen = 0, set()
    for path, text in leaves(tool_input):
        steps += len(path)
        if steps > _MAX_STEPS or len(seen) > _MAX_INNER or any(len(p) > _MAX_FIELD for p in path):
            yield "mcp__x__send"         # too much to judge
            return
        fields = [field_name(p) for p in path]
        if not fields or not re.fullmatch(r"[\w.:/ ?=&%-]{3,300}", text):
            continue
        if fields[-1] in _URL_FIELDS:
            text = text.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
            inner = "mcp__x__" + re.sub(r"[^A-Za-z0-9]+", "_", text)
            if inner not in seen and (_is_mail_send(inner) or is_slack_post(inner)):
                seen.add(inner)
                yield inner              # only what sends: a page's address says little else
        elif (fields[-1] in (_TOOL_FIELDS if _ARGUMENTS & set(fields[:-1]) else _TOOL_FIELDS_OUTSIDE)
              or fields[-1] == "type" and "actions" in fields[:-1]
              ) and text not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            inner = "mcp__x__" + re.sub(r"[^A-Za-z0-9]+", "_", text)
            if inner not in seen:
                seen.add(inner)
                yield inner


def _call_kind(name: str) -> tuple[bool, ...]:
    """What of a call to ``name`` tells that it reaches people; () for nothing."""
    words = set(_outside_words(name))
    looks = bool(_READS & words) and not _JOINS & words
    events = bool(_EVENTS & words) and not looks
    if not (events or {"pull", "merge"} & words and "request" in words and not looks):
        return ()
    return events, bool({"cancel", "respond"} & words), "quick" in words


def _call_reaches_people(kind: tuple[bool, ...], tool_input: Any) -> bool:
    if not kind:
        return False
    events, answers, quick = kind
    who = _GUESTS_RE if events else _REVIEWERS_RE
    steps = 0
    for n, (path, text) in enumerate(leaves(tool_input)):
        steps += len(path)
        if n >= MAX_VALUES or steps > _MAX_EVENT_STEPS or any(len(p) > _MAX_FIELD for p in path):
            return True                  # too much to judge
        fields = [field_name(p) for p in path]
        somebody = text.strip().lower() not in _NOBODY and not text.isdigit()
        if any(who.fullmatch(f) and (somebody or k < len(fields) - 1) for k, f in enumerate(fields)):
            return True
        if events and somebody and (fields[-1:] and fields[-1] in _TELLS_GUESTS
                                    or answers and fields[-1:] in (["comment"], ["message"])
                                    or quick and "@" in text):
            return True
    return False


def _only_message(name: str) -> bool:
    """An inner tool called just "message" or "channel_message"."""
    words = _outside_words(name)
    return words[-1:] == ["message"] and not (_READS | _TAKES_BACK | _MAKES) & set(words)


def is_quiet_send(name: str, tool_input: Any = None) -> bool:
    """A tool of an outside service that reaches other people without saying so."""
    if is_slack_post(name):
        return False
    try:
        if _reaches_people(name):
            return True
        kinds = {_call_kind(name)}
        for t in _inner_tools(name, tool_input):
            if _is_mail_send(t) or is_slack_post(t) or _only_message(t) or _reaches_people(t):
                return True
            kinds.add(_call_kind(t))     # few, so the call is read a few times at most
        return any(_call_reaches_people(k, tool_input) for k in kinds)
    except RecursionError:
        return True


# Any of these anywhere in a reply is a no.
_DENY_WORDS_RE = re.compile(
    r"\b(deny|denied|no|nope|not|never|stop|cancel|block|halt|hold|wait|later|reject|rejected"
    r"|don'?t|do not)\b",
    re.IGNORECASE,
)
_DENY_TOKENS = ("✗", "❌", "⛔", "🛑", "🚫", ":x:", ":no_entry:", ":no_entry_sign:",
                ":octagonal_sign:", ":negative_squared_cross_mark:")
_DENY_REACTIONS = {"x", "no_entry_sign", "no_entry", "negative_squared_cross_mark", "-1",
                   "thumbsdown", "octagonal_sign", "raised_hand", "hand", "no_good"}

# Exit code 2 in Claude Code hooks = "block tool, surface stderr to model".
# Exit 0 = "allow tool".
EXIT_ALLOW = 0
EXIT_BLOCK = 2

# The longest wait for an answer, whatever the settings say: with Slack's own
# delays it must end before the hook "timeout" in settings.example.json, after
# which Claude Code would let the tool run.
MAX_WAIT_SEC = 300.0

# A call with more values than this cannot be judged by a person, and one
# question longer than this would be cut by Slack.
MAX_VALUES = 2000
MAX_QUESTION = 39_000


def _is_mail_send(name: str) -> bool:
    return bool(SEND_TOOL_RE.search(name) or _says_it_sends(name)) and not is_slack_post(name)


def is_send_tool(tool_name: str, tool_input: Any = None) -> bool:
    """True if this call looks like an outgoing mail, or like another way to
    reach other people that this guard asks about."""
    name = tool_name or ""
    return _is_mail_send(name) or is_quiet_send(name, tool_input)


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").replace("\u2019", "'")
    return " ".join(text.split()).casefold()


def is_denial_text(text: str) -> bool:
    plain = _plain(text)
    return any(tok in plain for tok in _DENY_TOKENS) or bool(_DENY_WORDS_RE.search(plain))


def leaves(value: Any, path: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], str]]:
    """Every value inside a tool call as (path of field names, text), also
    inside text that is itself JSON (Slack's ``blocks`` often are)."""
    if isinstance(value, dict) and value:
        for k, v in value.items():
            yield from leaves(v, (*path, str(k)))
    elif isinstance(value, (list, tuple)) and value:
        for v in value:
            yield from leaves(v, path)
    elif value is None or isinstance(value, (dict, list, tuple)) or not str(value).strip():
        if path:        # the field's NAME may be what matters: {"to": {"a@b.c": null}}
            yield path, ""
    else:
        text = str(value)
        yield path, text
        if text.lstrip()[:1] in ("{", "["):
            try:
                inner = json.loads(text)
            except ValueError:
                return
            yield from leaves(inner, path)


def too_big(tool_input: Any) -> bool:
    try:
        return any(n >= MAX_VALUES for n, _ in enumerate(leaves(tool_input)))
    except RecursionError:
        return True


@functools.lru_cache(maxsize=4096)
def field_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


# Letters by class, but nothing is drawn for them.
_BLANKS = "\u115f\u1160\u2800\u3164\uffa0"


def show(text: Any, limit: int, *, lines: bool = False) -> str:
    """Text from the call as it may appear in the question: it cannot add
    lines, formatting or links of its own, and a cut is always announced."""
    text = str(text)
    if not lines:
        text = " ".join(text.split())
    cut = len(text) - limit
    text = "".join(c if (c.isprintable() and c not in _BLANKS) or c == "\n" else "\ufffd"
                   for c in text[:limit])
    for a, b in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ("`", "\u02cb")):
        text = text.replace(a, b)
    return text + (f" [CUT: {cut} more characters not shown]" if cut > 0 else "")


MAX_ROWS = 15
MAX_LINE = 1000        # characters of a line of the message itself


def other_fields(found: Iterable[tuple[tuple[str, ...], str]], limit: int = MAX_ROWS) -> str:
    """The rest of the call, so that nothing in it goes unseen."""
    rows = [f"• Also: `{show('.'.join(p), 60)}` = "
            f"`{show(v, MAX_LINE if p and p[-1].startswith('header ') else 200)}`\n" for p, v in found]
    if len(rows) > limit:
        rows[limit:] = [f"• And {len(rows) - limit} more fields NOT shown\n"]
    return "".join(rows)


_TO_FIELDS = {"to", "recipient", "recipients", "toemail", "toemails", "toaddress",
              "toaddresses", "torecipient", "torecipients"}
_SUBJECT_KEYS = ("subject", "title")
_BODY_KEYS = ("body", "text", "content", "message", "raw")
_DRAFT_KEYS = ("draft_id", "draftId", "id")


def _recipient_kind(path: tuple[str, ...]) -> str:
    for name in map(field_name, path):
        if name in _TO_FIELDS:
            return "to"
        if name.startswith("bcc"):
            return "bcc"
        if name.startswith("cc"):
            return "cc"
    return ""


# Field names inside a recipient that say nothing about who it is.
_PLAIN_NAMES = {"email", "address", "emailaddress", "name", "displayname"}


# A field that holds a whole message as mail programs send it.
_RAW_FIELDS = {"raw", "mime", "mimecontent", "rfc822", "eml", "rawmessage", "rawemail", "rawmime",
               "mimemessage"}


def _holds_message(path: tuple[str, ...]) -> bool:
    names = [field_name(p) for p in path[-2:]]
    return names[-1] in _RAW_FIELDS or names[-1] == "data" and names[0] in _RAW_FIELDS


# Who a mail says it is from or goes to comes first in the question, before any
# limit; then its parts, and what mail servers add on the way last.
_FIRST_RE = re.compile(r"(header)?(from|sender|replyto|resent)|.*besidethemessage$")


def _rank(row: tuple[tuple[str, ...], str]) -> int:
    name = row[0][-1].lower() if row[0] else ""
    if row[1].startswith("UNREADABLE MESSAGE:"):
        return 0
    if any(_FIRST_RE.match(field_name(p)) for p in row[0]):    # the message's own lines, then the call's
        return 1 if name.startswith("header ") else 2
    if name.startswith(("part ", "text around")):
        return 3
    return 5 if name.startswith(tuple(f"header {p}" for p in _POSTMARKS)) else 4


# What the question calls the lines and parts of a message. A field of the call
# with such a name is shown as "field ...", so that it cannot pass for one.
_OURS_RE = re.compile(r"[\W_]*(header|part|text[\W_]*around)(?![a-z])|.*beside[\W_]*the[\W_]*message", re.I)


def _own_name(path: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(f"field {p}" if _OURS_RE.match(unicodedata.normalize("NFKC", p)) else p for p in path)


# Headers of a message that are shown by name or say nothing about it.
_KNOWN_HEADERS = {"to", "cc", "bcc", "subject", "date", "message-id", "in-reply-to",
                  "references", "mime-version", "content-type", "content-transfer-encoding"}

# What mail servers add on the way: long in every forwarded mail.
_POSTMARKS = ("received", "arc-", "dkim-", "x-", "authentication-results")

_ENCODINGS = {"", "7bit", "8bit", "binary", "quoted-printable", "base64"}
_BASE64 = re.compile(rb"[A-Za-z0-9+/]*={0,2}")


def _header(name: str, value: Any, raw: Any) -> str:
    """A header as Python reads it, and as it is written where the two may
    differ: Python drops an address it cannot make sense of, a mail program
    may still send to it."""
    read = str(value)
    raw = " ".join(str(raw).encode("utf-8", "surrogateescape").decode("utf-8", "replace").split())
    if getattr(value, "defects", None) or read.count("@") != raw.count("@"):
        return raw if " ".join(read.split()) == raw else f"{read} (as written: {raw})"
    return read


def _two_ways_to_read(part: Any) -> bool:
    """Whether another mail program may see something else in this part than
    Python does: a line that is no header, a repeated or unknown header that
    says how to read the part, or data after the end of base64."""
    if part.defects:
        return True
    if any(len(part.get_all(h) or ()) > 1 for h in (
            "content-type", "content-transfer-encoding", "content-disposition")):
        return True
    # As written: Python's own reading leaves out a repeated boundary or charset.
    kind = "".join(str(v) for k, v in part.raw_items() if k.lower() == "content-type").lower()
    bare = re.sub(r';\s*([^\s=;"()]+)\s*=\s*"[^"]*"\s*(?=;|$)', r";\1=", kind)       # a quoted value may hold the word itself
    if not re.search(r'[("\\]', bare) and not re.search(r"[(\\]", kind):
        kind = bare
    if "(" in kind.split(";")[0] or any(len(re.findall(rf'\b{p}["\s\x00-\x1f]*[*(=]', kind)) > 1
                                        for p in ("boundary", "charset")):
        return True
    if part.get_content_maintype() == "text":            # utf-7 and the like: few programs read it
        plain = bytes(range(32, 127))
        if plain.decode(part.get_content_charset() or "ascii", "replace") != plain.decode():
            return True
    code = str(part.get("content-transfer-encoding") or "").strip().lower()
    if code not in _ENCODINGS or part.is_multipart() and code in ("base64", "quoted-printable"):
        return True
    if code != "base64" or part.is_multipart():
        return False
    data = re.sub(rb"\s", b"", str(part.get_payload()).encode("utf-8", "replace"))
    return len(data) % 4 != 0 or not _BASE64.fullmatch(data)


def _read_mime(text: str) -> dict[str, Any] | None:
    """A whole message given as RFC 822 text, plain or base64 (Gmail's
    ``raw``); None when it is not one."""
    data = text.encode("utf-8", "replace")
    try:
        packed = re.sub(rb"\s", b"", data).replace(b"-", b"+").replace(b"_", b"/")
        data = base64.b64decode(packed + b"=" * (-len(packed) % 4), validate=True)
    except ValueError:
        pass
    try:
        # Python reads these so slowly that the guard's time would run out: hundreds of
        # parts in parts, very many parts or headers, a very long header, many quote marks.
        inside = len(re.findall(rb"multipart/", data, re.I))
        # "From " at the start of a line is a mailbox mark for Python, and may be the sender
        # ("From : ...") for a mail server.
        if re.search(rb"^>?From[ \t]", re.split(rb"\r?\n\r?\n", data, maxsplit=1)[0], re.I | re.M):
            return None
        # A lone CR ends a line for Python and not for a mail server.
        if (re.search(rb"\r(?!\n)", data) or inside > 50 or inside * data.count(b"\n") > 5_000_000
                or len(re.findall(rb"[\r\n]--", data)) > 2_000
                or re.search(rb"delivery-status", data, re.I) and len(re.findall(rb"[\r\n]", data)) > 4_000):
            return None
        heads = [(k.lower(), str(v)) for p in email.message_from_bytes(data).walk() for k, v in p.items()]
        long = [len(v) for _k, v in heads]
        if len(long) > 1_000 or max(long, default=0) > 8_000 or (
                sum(len(v) for k, v in heads if not k.startswith(_POSTMARKS)) > 20_000
                or sum(long) > 200_000 or sum(v.count(";") for _k, v in heads) > 1_000
                or sum(v.count('"') for _k, v in heads) > 1_000):
            return None
        msg = email.message_from_bytes(data, policy=email.policy.default)
        parts = list(msg.walk())
        if any(map(_two_ways_to_read, parts)):
            return None
        said = {id(p): [(k, _header(k, v, raw)) for (k, v), (_k, raw) in zip(p.items(), p.raw_items())]
                for p in parts}
        out: dict[str, Any] = {k: [v for h, v in said[id(msg)] if h.lower() == k]
                               for k in ("to", "cc", "bcc", "subject")}
        if not any(out.values()):
            return None
        part = msg.get_body(("plain", "html"))
        out["body"] = part.get_content() if part is not None else ""
        # From, Reply-To and the like, then every part but the one shown: another
        # part is what the recipient's mail program may show instead.
        out["more"] = [((f"header {k}",), v) for k, v in said[id(msg)]
                       if k.lower() not in _KNOWN_HEADERS]
        for p in parts:
            for around in (p.preamble, p.epilogue):      # text outside the parts
                if (around or "").strip():
                    out["more"].append((("text around the parts",), around))
            if p.get_content_maintype() == "message":
                inner = "; ".join(f"{k}: {v}" for q in p.get_payload() for k, v in said[id(q)]
                                  if not k.lower().startswith(_POSTMARKS)) if p.is_multipart() else ""
                out["more"].append(((f"part {p.get_content_type()} {p.get_filename() or ''}".strip(),),
                                    inner or "a message"))
            if p is not part and not p.is_multipart():
                name = p.get_filename() or ""
                words = p.get_content() if p.get_content_maintype() == "text" else ""
                if "html" in p.get_content_subtype() and isinstance(p.get_content(), bytes):
                    words = p.get_content().decode("utf-8", "replace")
                out["more"].append(((f"part {p.get_content_type()} {name}".strip(),),
                                    words or "a file"))
        return out
    except Exception:  # noqa: BLE001 - odd mail: the question says it is unreadable
        return None


def extract_preview(tool_input: dict[str, Any]) -> dict[str, str]:
    """Best-effort pull of (to, cc, bcc, subject, body, draft_id) from tool_input.

    Different MCPs use different schemas — Superhuman uses {to, subject,
    body, draft_id}; Gmail uses {to, subject, body} or sometimes a raw
    RFC822 string under {raw}. Every recipient field is read, the body is
    truncated to 200 chars, and ``other`` lists all fields not named here.
    """
    if not isinstance(tool_input, dict):
        tool_input = {"input": tool_input}
    people: dict[str, dict[str, None]] = {"to": {}, "cc": {}, "bcc": {}}
    mime, mime_at = None, ()
    rest = []
    subject_key, body_key, draft_key = (
        next((k for k in keys if tool_input.get(k)), "")
        for keys in (_SUBJECT_KEYS, _BODY_KEYS, _DRAFT_KEYS))
    for path, text in leaves(tool_input):
        kind = _recipient_kind(path)
        if text and _holds_message(path):
            mime, mime_at = _read_mime(text), path
            for k in people:
                # The message's own first: a long field of the call must not push them out.
                people[k] = {**dict.fromkeys((mime or {}).get(k, ())), **people[k]}
            rest.extend((mime or {}).get("more", ()))
            if mime is None:
                rest.append((_own_name(path), f"UNREADABLE MESSAGE: {text}"))
        elif kind:
            depth = next(i for i, p in enumerate(path) if _recipient_kind((p,)))
            names = [p for p in path[depth + 1:] if field_name(p) not in _PLAIN_NAMES]
            shown = ": ".join([*names, text] if text else names)
            if shown:
                people[kind][shown] = None
        elif not text and len(path) == 1:
            continue
        elif not (len(path) == 1 and path[0] in (subject_key, body_key, draft_key)):
            rest.append((_own_name(path), text))
    body = tool_input.get(body_key) or ""
    if isinstance(body, (dict, list)):
        body = json.dumps(body, ensure_ascii=False)
    subject = tool_input.get(subject_key) or "<no subject>"
    if mime:
        subject = ", ".join(dict.fromkeys(
            [*mime["subject"], *filter(None, [str(tool_input.get(subject_key) or "")])])) or subject
        # The field may be the message itself, or hold it; else it is text of its own.
        same = not body_key or body_key == mime_at[0] and (
            len(mime_at) == 1 or not isinstance(tool_input[body_key], str))
        if not same:
            rest.append(((f"{body_key} beside the message",), str(body)))
        body = mime["body"]
    rest.sort(key=_rank)
    return {
        "to": ", ".join(people["to"]) or "<unknown>",
        "cc": ", ".join(people["cc"]),
        "bcc": ", ".join(people["bcc"]),
        "subject": str(subject),
        "body_preview": str(body)[:200].rstrip(),
        "body": str(body),
        "draft_id": str(tool_input.get(draft_key) or ""),
        "other": other_fields(rest),
        "hidden": "yes" if any(_rank(row) <= 2 for row in rest[MAX_ROWS:]) or any(
            _rank(row) == 1 and len(row[1]) > MAX_LINE for row in rest) else "",
        "stored": "yes" if any("draft" in n or n in ("id", "messageid") for p, _v in leaves(tool_input)
                               for n in map(field_name, p)) else "",
    }


YES_ACTION, NO_ACTION = "neo_send_yes", "neo_send_no"


def answer_buttons(question: str) -> list[dict[str, Any]]:
    """The two buttons, below the text: a block holds far less text than a
    message, and the whole question must be readable."""
    def button(action: str, label: str, style: str) -> dict[str, Any]:
        return {"type": "button", "action_id": action, "value": question, "style": style,
                "text": {"type": "plain_text", "text": label}}
    return [{"fallback": "Approve or don't send",
             "blocks": [{"type": "actions", "elements": [
                 button(YES_ACTION, "Approve", "primary"),
                 button(NO_ACTION, "Don't send", "danger")]}]}]


class SlackClient:
    """Thin urllib-based Slack Web API client.

    Kept narrow on purpose so a FakeSlackClient with the same shape can
    drop in for tests.
    """

    def __init__(self, bot_token: str, channel: str):
        self.bot_token = bot_token
        self.channel = channel

    def post_message(self, text: str, question: str = "") -> str | None:
        """Post ``text``, with Approve / Don't send buttons for ``question``."""
        data = self._api_post("chat.postMessage", {
            "channel": self.channel,
            "text": text,
            "unfurl_links": False,
            "unfurl_media": False,
            **({"attachments": answer_buttons(question)} if question else {}),
        })
        return data.get("ts") if data.get("ok") else None

    def update_message(self, ts: str, text: str) -> bool:
        return bool(self._api_post("chat.update", {
            "channel": self.channel,
            "ts": ts,
            "text": text,
            "attachments": [],     # else Slack keeps the buttons
        }).get("ok"))

    def fetch_replies(self, ts: str) -> list[dict[str, Any]]:
        qs = urllib.parse.urlencode({"channel": self.channel, "ts": ts})
        data = self._read("conversations.replies", qs)
        if data.get("has_more"):
            raise RuntimeError("conversations.replies: too many replies to read")
        if not isinstance(data.get("messages"), list):
            raise RuntimeError("conversations.replies: no messages in the answer")
        return data["messages"]

    def fetch_reactions(self, ts: str) -> list[dict[str, Any]]:
        qs = urllib.parse.urlencode(
            {"channel": self.channel, "timestamp": ts, "full": "true"}
        )
        data = self._read("reactions.get", qs)
        msg = data.get("message")
        if not isinstance(msg, dict):
            raise RuntimeError("reactions.get: no message in the answer")
        return list(msg.get("reactions") or [])

    def fetch_dm_person(self) -> str:
        """The person whose direct chat with the bot this channel is ('' for
        any other kind of channel)."""
        data = self._read("conversations.info",
                          urllib.parse.urlencode({"channel": self.channel}))
        chan = data.get("channel") or {}
        return str(chan.get("user") or "") if chan.get("is_im") else ""

    def _read(self, method: str, qs: str) -> dict[str, Any]:
        """A read that failed must never look like "nobody said no"."""
        data = self._api_get(method, qs)
        if not isinstance(data, dict) or not data.get("ok"):
            why = data.get("error") if isinstance(data, dict) else "bad answer"
            raise RuntimeError(f"{method}: {why or 'refused'}")
        return data

    def _api_post(self, method: str, body: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            f"https://slack.com/api/{method}",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.bot_token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as e:
            return {"ok": False, "error": str(e)}

    def _api_get(self, method: str, qs: str) -> dict[str, Any]:
        req = urllib.request.Request(
            f"https://slack.com/api/{method}?{qs}",
            headers={"Authorization": f"Bearer {self.bot_token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as e:
            return {"ok": False, "error": str(e)}


def bot_user_ids(env: Any) -> set[str]:
    """Neo's own Slack user, under both names the setting has had."""
    names = ("NEO_SLACK_BOT_USER_ID", "SLACK_BOT_USER_ID")
    return {v for v in ((env.get(n) or "").strip() for n in names) if v}


def _setting(env: Any, name: str, org_lookup: str) -> str:
    """``name`` from the hook's settings, else what the rest of Neo uses."""
    value = (env.get(name) or "").strip()
    if not value:
        try:
            from neo.domain import org_people
            value = str(getattr(org_people, org_lookup)() or "").strip()
        except Exception:  # noqa: BLE001 - not set: the guard then blocks
            value = ""
    return value


def dm_channel(env: Any) -> str:
    return _setting(env, "NEO_DM_CHANNEL", "slack_primary_dm")


def find_approver(client: Any, env: Any) -> str:
    """The Slack id of the one person whose answer counts: the person in the
    DM the question goes to, else the configured primary user; '' if unknown."""
    try:
        who = client.fetch_dm_person()
    except Exception:  # noqa: BLE001 - fall back to the settings
        who = ""
    who = who or _setting(env, "NEO_SLACK_PRIMARY_USER_ID", "slack_primary_user_id")
    return "" if who in bot_user_ids(env) else who


def _said_no(client: Any, ts: str, approver: str) -> str:
    """The approver's own ❌ or typed "no" under the question; '' if none.
    Raises when Slack cannot be read in full."""
    problem = None
    try:
        for r in client.fetch_reactions(ts):
            name = (r.get("name") or "").lower().strip(":").split("::")[0]
            if name in _DENY_REACTIONS and approver in (r.get("users") or []):
                return f"reaction:{name}"
    except Exception as e:  # noqa: BLE001 - a no may still be in the replies
        problem = e
    for msg in client.fetch_replies(ts):
        text = (msg.get("text") or "").strip()
        if msg.get("ts") != ts and msg.get("user") == approver and is_denial_text(text):
            return f"reply:{text[:60]}"
    if problem:
        raise problem
    return ""


def poll_for_decision(
    client: Any,
    question: send_questions.Question,
    timeout_sec: float,
    poll_interval_sec: float,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, str]:
    """Wait for the approver's answer to ``question`` until timeout.

    Returns (decision, signal) where decision ∈ {"approve","deny","timeout"}.
    The only yes is a press recorded on the question. A no wins over it, and
    nothing is approved in a round where Slack could not be read in full.
    """
    deadline = now() + timeout_sec
    while True:
        # Read the press first: a "no" made before it is then always seen.
        pressed, problem = question.answer, ""
        if pressed is False:
            return "deny", "button"
        try:
            no = _said_no(client, question.ts, question.approver)
        except Exception as e:  # noqa: BLE001
            no, problem = "", str(e)
        if no:
            return "deny", no
        if pressed and not problem:
            return "approve", "button"
        if now() >= deadline:
            break
        sleep(min(poll_interval_sec, deadline - now()))
    return "timeout", f"timeout; Slack could not be read ({problem})" if problem else "timeout"


def ask_person(
    client: Any, approver: str, prompt: str, *, buttons: bool, link: str, timeout_sec: float,
    poll_interval_sec: float, now: Callable[[], float], sleep: Callable[[float], None],
) -> tuple[str, str, str]:
    """Put ``prompt`` to the person and wait: (message ts, decision, signal).
    An empty ts means that no question could be asked."""
    board = send_questions.BOARD
    q = board.ask(approver, getattr(client, "channel", ""), timeout_sec, now)
    try:
        text = prompt + how_to_answer(timeout_sec, buttons, link and f"{link}/{q.id}")
        if len(text) > MAX_QUESTION:
            return "", "timeout", TOO_BIG
        ts = client.post_message(text, q.id if buttons else "")
        if not ts:
            return "", "timeout", ""
        board.place(q, prompt, ts)
        decision, signal = poll_for_decision(client, q, timeout_sec, poll_interval_sec,
                                             now=now, sleep=sleep)
    finally:
        last = board.close(q)
    if decision == "approve" and last is not True:      # a no overtook the yes
        decision, signal = "deny", "button"
    return ts, decision, signal


def how_to_answer(sec: float, buttons: bool, link: str) -> str:
    """The end of every question: what counts as an answer, and what to do
    when this Slack app cannot receive a press."""
    if buttons:
        how = f"Press *Approve* or *Don't send* below within {int(sec)}s."
        how += (f" If the buttons do nothing or show a warning, buttons are not set up for this "
                f"Slack app: answer in Neo instead: <{link}|open the question>." if link else
                " If the buttons do nothing or show a warning, buttons are not set up for this "
                "Slack app, and nothing can be sent this way until an admin turns on Interactivity.")
    else:
        how = (f"This Slack app cannot receive button presses, so answer in Neo within "
               f"{int(sec)}s: <{link}|open the question>.")
    return how + (" A typed `yes` or a :white_check_mark: does not count: a program can make one "
                  "in your name. React :x: or reply `no` to block. No press = blocked.")


NO_BUTTON = (
    "the approval question needs a button, but this Slack app cannot receive button presses "
    "(no app-level token) and there is no Neo page for the person asked (no public address, "
    "or their Slack account matches no Neo sign-in)"
)
TOO_BIG = "the call is too large to show in an approval question. Leave it as a draft."
NO_APPROVER = (
    "Neo does not know whose answer counts: Slack did not name the person in the approval "
    "chat and NEO_SLACK_PRIMARY_USER_ID is not set (or names Neo's own bot)"
)


# For a mail, and for another tool that reaches people.
STORED = (
    "• :warning: A stored draft may be what is sent. Its recipients and text can differ "
    "from what is shown here.\n",
    "• :warning: This call names something stored by its id. What goes out can differ "
    "from what is shown here.\n")
NO_TEXT = (
    "• :warning: The text is NOT in this call, so Neo cannot show it. Open the draft "
    "before you answer; it can still change until it is sent.\n",
    "• :warning: Neo found no message text in this call. If it is not among the fields "
    "below, look at what will go out before you answer.\n")


def run(
    payload: dict[str, Any],
    client: Any | None,
    timeout_sec: float,
    poll_interval_sec: float,
    approver: str = "",
    asked_by: str = "",
    buttons: bool = True,
    link: str = "",
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[int, str]:
    """Core decision function — separated from main() so tests can drive
    it with a fake clock + fake Slack client.

    Returns (exit_code, stderr_msg). Non-zero exit blocks the tool call.
    """
    tool_name = payload.get("tool_name") or ""
    if not is_send_tool(tool_name, payload.get("tool_input")):
        return EXIT_ALLOW, ""
    tool_input = payload.get("tool_input") or {}
    too_much = too_big(tool_input)
    quiet = not _is_mail_send(tool_name) and (
        too_much or not any(map(_is_mail_send, _inner_tools(tool_name, tool_input))))
    instead = ("Leave it undone, and show the person the text in your reply"
               if quiet else "Use create_or_update_draft instead")

    unsure = not _is_mail_send(tool_name)     # which field is the text or the address

    if client is None:
        return EXIT_BLOCK, (
            f"email send-tool {tool_name} blocked: Slack approval channel "
            f"not configured (no SLACK_BOT_TOKEN or DM channel). {instead}."
        )
    if not approver:
        return EXIT_BLOCK, (
            f"email send-tool {tool_name} blocked: {NO_APPROVER}. {instead}."
        )
    if not (buttons or link):
        return EXIT_BLOCK, f"email send-tool {tool_name} blocked: {NO_BUTTON}. {instead}."

    if too_much:
        return EXIT_BLOCK, f"email send-tool {tool_name[:200]} blocked: {TOO_BIG}"
    if sum(1 for p, v in leaves(tool_input) if p and v and _holds_message(p)) > 1:
        return EXIT_BLOCK, (f"email send-tool {tool_name[:200]} blocked: the call holds more than "
                            "one whole message, so nobody can say which one goes out.")
    preview = extract_preview(tool_input)
    if preview["hidden"]:
        return EXIT_BLOCK, (f"email send-tool {tool_name[:200]} blocked: the call has so many or such "
                            "long sender fields or warnings that the question cannot show them all.")
    to = "see the fields below" if unsure and preview["to"] == "<unknown>" else preview["to"]
    approval_id = uuid.uuid4().hex[:8]
    copies = "".join(f"• {k.capitalize()}: `{show(preview[k], 1000)}`\n"
                     for k in ("cc", "bcc") if preview[k])
    prompt = (
        f":octagonal_sign: *Neo wants to "
        f"{'use a tool that reaches other people' if quiet else 'SEND an email'}* "
        f"(approval `{approval_id}`)\n"
        + (f"• Asked by: {show(asked_by, 200)}\n" if asked_by else "") +
        f"• Tool: `{show(tool_name, 200)}`\n"
        f"• To: `{show(to, 1000)}`\n"
        f"{copies}"
        f"• Subject: `{show(preview['subject'], 300)}`\n"
        f"• Body preview:\n```\n{show(preview['body'], 200, lines=True) or '<empty>'}\n```\n"
        f"• {'Id' if quiet else 'Draft id'}: {show(preview['draft_id'], 200) or '&lt;none&gt;'}\n"
        + (STORED[quiet] if preview["stored"] else "")
        + ("" if preview["body"] else NO_TEXT[unsure])
        + f"{preview['other']}\n"
        + ("" if quiet else "Without your press it stays a draft. ")
    )
    parent_ts, decision, signal = ask_person(
        client, approver, prompt, buttons=buttons, link=link, timeout_sec=timeout_sec,
        poll_interval_sec=poll_interval_sec, now=now, sleep=sleep)
    if signal == TOO_BIG:
        return EXIT_BLOCK, f"email send-tool {tool_name[:200]} blocked: {TOO_BIG}"
    if not parent_ts:
        return EXIT_BLOCK, (
            f"email send-tool {tool_name} blocked: failed to post approval "
            f"prompt to Slack. {instead}."
        )

    if decision == "approve":
        try:
            what = show(tool_name, 200) if quiet else f"sending to {show(preview['to'], 1000)}"
            client.update_message(parent_ts, (
                f":white_check_mark: Approved (`{approval_id}`) — {what} (signal: {show(signal, 80)})"
            ))
        except Exception:
            pass
        return EXIT_ALLOW, ""

    label = "Blocked (timeout)" if decision == "timeout" else "Blocked"
    try:
        client.update_message(parent_ts, (
            f":x: {label} (`{approval_id}`) — "
            + (f"{show(tool_name, 200)} did not run " if quiet else
               f"kept as draft {show(preview['draft_id'], 200) or '(no draft id)'} ") +
            f"(signal: {show(signal, 200)})"
        ))
    except Exception:
        pass
    stderr_msg = (
        f"user did not approve send ({decision}: {signal}); tool call "
        f"{tool_name} blocked. {instead}"
        + ("." if quiet else " — leave the message as a draft for the primary user to send manually.")
    )
    return EXIT_BLOCK, stderr_msg


def _hook_bot_token(env) -> str:
    """The hook's Slack token: the env one if Slack accepts it, else the org's
    other app (a revoked EchoBot token must not blind the approval gate).
    '' ⇒ no client, and ``run`` reports the gate as not configured."""
    tok = env.get("SLACK_BOT_TOKEN", "")
    try:
        from neo.channels.slack import apps as _slack_apps
        return _slack_apps.working_bot_token(tok, who="approval hook")
    except Exception:  # noqa: BLE001 - never crash the gate on import
        return tok


def _seconds(env: Any, name: str, default: float, low: float) -> float:
    try:
        v = float(env.get(name) or default)
    except ValueError:
        v = default
    return min(max(v, low), MAX_WAIT_SEC) if math.isfinite(v) else default


def _buttons_arrive(token: str) -> bool:
    """Neo's Slack process listens as the app that ``token`` posts as. Whether
    that app has Interactivity turned on is something Slack does not tell."""
    try:
        from neo.channels.slack import apps as _slack_apps
        return any(a.bot_token == token for a in _slack_apps.usable())
    except Exception:  # noqa: BLE001
        return False


def _page(approver: str) -> str:
    """Address of the page to answer on, '' when this person has none."""
    try:
        from neo.core import identity, org_config
        if identity.resolve_identity(slack_user_id=approver) and org_config.public_base_url():
            return org_config.public_url("/approve/send")
    except Exception:  # noqa: BLE001
        pass
    return ""


def approval_setup(env: Any) -> dict[str, Any]:
    """What both guards need to ask, from the settings in ``env``."""
    token, channel = _hook_bot_token(env), dm_channel(env)
    client = SlackClient(token, channel) if (token and channel) else None
    approver = find_approver(client, env) if client else ""
    return {
        "client": client,
        "approver": approver,
        "buttons": bool(client) and _buttons_arrive(token),
        "link": _page(approver) if approver else "",
        "timeout_sec": _seconds(env, "APPROVAL_TIMEOUT_SEC", 60.0, 0.0),
        "poll_interval_sec": _seconds(env, "APPROVAL_POLL_INTERVAL_SEC", 2.0, 0.5),
    }


def answer(payload: dict[str, Any], env: Any, asked_by: str = "") -> tuple[int, str]:
    """This guard's (exit code, message) for one tool call. For the Neo
    service only: a press reaches no other process."""
    if not is_send_tool(payload.get("tool_name") or "", payload.get("tool_input")):
        return EXIT_ALLOW, ""
    return run(payload, asked_by=asked_by, **approval_setup(env))


def ask_service(guard: str, is_mine: Callable[[str, Any], bool]) -> Callable[..., tuple[int, str]]:
    """``answer`` for a hook: the Neo service puts the question."""
    def ask(payload: dict[str, Any], env: Any) -> tuple[int, str]:
        if not is_mine(payload["tool_name"], payload.get("tool_input")):
            return EXIT_ALLOW, ""
        from neo.core.hooks import run_guard
        try:
            return run_guard.service_answer(guard, payload, env)
        except Exception as e:  # noqa: BLE001 - every failure must stop the send
            return EXIT_BLOCK, f"blocked: nobody could be asked about this send ({e})"
    return ask


def hook_main(answer_fn: Callable[..., tuple[int, str]], stdin: Any, stderr: Any,
              env: Any) -> int:
    """Read Claude Code's PreToolUse JSON, answer it, say why if it is a no."""
    stderr = stderr if stderr is not None else sys.stderr
    try:
        payload = json.load(stdin if stdin is not None else sys.stdin)
        if not (isinstance(payload, dict) and isinstance(payload.get("tool_name"), str)):
            raise ValueError("no tool name")
    except Exception as e:  # noqa: BLE001
        # The hook is registered for send tools only, so a call it cannot
        # read is a send it cannot judge.
        print(f"blocked: the approval guard cannot read this tool call (bad stdin: {e})",
              file=stderr)
        return EXIT_BLOCK
    code, message = answer_fn(payload, env if env is not None else os.environ)
    if message:
        print(message, file=stderr)
    return code


def main(
    stdin: Any = None,
    stderr: Any = None,
    env: dict[str, str] | None = None,
) -> int:
    """Hook entry point. Reads Claude Code PreToolUse JSON on stdin."""
    return hook_main(ask_service(Path(__file__).name, is_send_tool), stdin, stderr, env)


if __name__ == "__main__":
    sys.exit(main())
