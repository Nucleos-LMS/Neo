"""What a card SAYS, independent of the app it is rendered in.

A card is how Neo asks a human to act: a draft it wrote, a connection that
needs reconnecting, a credential it needs. Every surface that shows one needs
the same answers — its title, its body, its ONE primary action (if any) and
the link into the web app — and only the final format differs (Block Kit,
an email, a phone prompt). This module is the provider-free half of card rendering
(D2/S4): a registry of CARD TYPES and :func:`view`, which
turns a stored ``draft_meta_json`` into a neutral view. An app's capability
module renders that view in its own format, passing a :class:`Markup` for the
few inline marks a body carries (bold labels, code spans, a done mark).

Pure: no provider calls, no store, no identity. Who may tap, and what a tap
does, is decided HOST-side when the action arrives — never from anything the
model put in the card. The button payload codec lives here too; it is
round-tripped through the app and treated as untrusted on the way back.

ONE primary action per card, by type: ``draft`` → Send; ``selfmod`` →
Approve & ship (merges and restarts Neo — the super admin asked for the card);
``schedule`` → none (a slot pick cannot ride a one-button Send;
the link books one); ``connect``/``secret`` → a LINK only, never an in-app
action (a credential typed into a chat message is in that chat's search index
forever, and an OAuth dance needs a browser).
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Optional

from neo.core.branding import assistant_name as _brand

#: Card kinds a surface renders (anything else renders nothing).
KINDS = ("draft", "connect", "secret")

#: Keep a body preview well inside any app's section limit.
PREVIEW_CHARS = 600

#: What a press sends is shown whole or cannot be sent from there, so it gets
#: more room than a preview does.
SENT_CHARS = 2400

CUT = "This is only the start of it."


@dataclass(frozen=True)
class Markup:
    """The inline marks a card body uses, in the rendering app's syntax."""
    bold: Callable[[str], str]
    code: Callable[[str], str]
    done: str


PLAIN = Markup(bold=lambda s: s, code=lambda s: s, done="✓")


def cut_note(total: int) -> str:
    return (f"✂️ This is not all of it ({total} characters). "
            f"Read the rest in {_brand()} before you send it.")


def _trim_said(text: str) -> str:
    """:func:`trim` for what a press sends out: a cut is said in words."""
    full = (text or "").strip()
    short = trim(full, SENT_CHARS)
    return short if short == full else f"{short}\n{cut_note(len(full))}"


def trim(text: str, limit: int = PREVIEW_CHARS) -> str:
    t = (text or "").strip()
    return t if len(t) <= limit else t[: limit - 1].rstrip() + "…"


# --- the button payload -----------------------------------------------------

def action_value(task_number: int, draft_id: str, mark: str = "") -> str:
    """A primary action's payload: which card, on which task, and the ``mark``
    of what the card showed (``card_seen.digest``): a chat message stays as it
    was drawn while the draft behind it can change, so the tap says which text
    it means. Apps cap button values around 2000 chars; this is never near."""
    return json.dumps({"t": int(task_number), "d": str(draft_id), **({"h": mark} if mark else {})},
                      separators=(",", ":"))


def parse_action_value(raw: str) -> Optional[dict]:
    """Decode a tapped action's payload, or None if it is not ours. Shape is
    checked here; AUTHORITY is checked host-side (the tapping human's
    identity, never anything in this payload)."""
    try:
        d = json.loads(raw or "")
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict):
        return None
    try:
        tn = int(d.get("t"))
    except (TypeError, ValueError):
        return None
    did = str(d.get("d") or "").strip()
    if not (tn > 0 and did):
        return None
    out = {"task_number": tn, "draft_id": did}
    if d.get("h"):
        out["shown"] = str(d["h"])
    return out


# --- schedule slots ---------------------------------------------------------

def slot_label(slot: dict) -> str:
    """'Wed Nov 25, 10:00–10:30 AM' from a schedule slot's local ISO pair.
    The slot is already the requester's local wall clock (cards/email.md
    rule 5), so no zone math — just formatting. Unparseable → raw text."""
    from datetime import datetime

    def _p(v):
        try:
            return datetime.fromisoformat(str(v or "").strip())
        except ValueError:
            return None

    a, b = _p((slot or {}).get("start")), _p((slot or {}).get("end"))
    if a is None:
        return str((slot or {}).get("start") or "?")

    def _t(d):
        return d.strftime("%I:%M").lstrip("0")

    day = a.strftime("%a %b ") + str(a.day)
    if b is None:
        return f"{day}, {_t(a)} {a.strftime('%p')}"
    if a.strftime("%p") == b.strftime("%p"):
        return f"{day}, {_t(a)}–{_t(b)} {b.strftime('%p')}"
    return f"{day}, {_t(a)} {a.strftime('%p')}–{_t(b)} {b.strftime('%p')}"


# --- the card-type registry -------------------------------------------------

@dataclass(frozen=True)
class CardType:
    title: Callable[[dict], str]
    body: Callable[[dict, Markup], str]
    #: the primary action's label (only ever on a ``draft``), None = no action
    primary: Optional[Callable[[], str]] = None
    #: the web-app link's label
    link: Callable[[], str] = lambda: f"Open in {_brand()}"


# --- what a MESSAGE card sends: one resolution for render AND send ---------
#
# A chat-app card rendered ``to`` while
# the sender posted to ``channel`` (channel wins), and a ``channel``+``text``
# card rendered no destination and no message yet carried a live Send. What a
# card SHOWS must be what Send DOES, so the destination and the body below are
# read by the renderer (``_addressed_body``/``view``), by the app's sender in
# ``neo.domain.draft_send``, by ``app_targets.target_of`` and by the web
# confirmation line — never re-derived.

#: Destination keys in send precedence (``channel`` wins).
TARGET_KEYS = ("channel", "to", "user")
#: Body keys in send precedence.
BODY_KEYS = ("body", "preview", "text")
#: Mass-ping tokens a message card may never carry unnoticed.
MASS_PINGS = ("<!channel>", "<!here>", "<!everyone>")


def is_message_card(meta: dict) -> bool:
    """True when the card's type is an app whose capability module declares
    ``MESSAGE_CARD = True`` — its Send goes through :func:`target_of` /
    :func:`body_of`. (Mail keeps its own recipient list and provider-side
    draft.) The app is named by the card, never here."""
    dtype = _dtype(meta) if isinstance(meta, dict) else ""
    if not dtype:
        return False
    try:
        from neo.core import app_plugins
        return getattr(app_plugins.plugin(dtype), "MESSAGE_CARD", False) is True
    except Exception:  # noqa: BLE001 — a render never raises
        return False


def _target_value(v: Any) -> str:
    if isinstance(v, list):
        v = v[0] if v else ""
    if isinstance(v, dict):
        v = v.get("email") or v.get("name") or ""
    return str(v or "").strip()


def target_of(meta: dict) -> str:
    """The raw destination the send path uses: ``channel`` wins, then
    ``to``/``user``."""
    if not isinstance(meta, dict):
        return ""
    for key in TARGET_KEYS:
        v = _target_value(meta.get(key))
        if v:
            return v
    return ""


def other_labels(meta: dict) -> list[str]:
    """Destinations the card ALSO names that are not where it sends (a
    ``channel`` id with a ``to`` of "#devops", or a genuinely different
    person). They are shown as labels next to the real destination — never
    instead of it. Equal-after-normalising values (``#ops`` / ``ops``) are not
    repeated."""
    if not isinstance(meta, dict):
        return []
    sent = target_of(meta)

    def _norm(v: str) -> str:
        return v.strip().lstrip("#@").lower()

    seen = {_norm(sent)}
    out: list[str] = []
    for key in TARGET_KEYS:
        v = _target_value(meta.get(key))
        if v and _norm(v) not in seen:
            seen.add(_norm(v))
            out.append(v)
    return out


def body_of(meta: dict) -> str:
    """The message text the send path uses: ``body``, then ``preview``, then
    ``text``."""
    if not isinstance(meta, dict):
        return ""
    for key in BODY_KEYS:
        v = str(meta.get(key) or "").strip()
        if v:
            return v
    return ""


def mass_ping_in(meta: dict) -> str:
    """The first mass-ping token in a message card's text fields, or ''."""
    if not isinstance(meta, dict):
        return ""
    for key in BODY_KEYS:
        v = str(meta.get(key) or "").lower()
        for tok in MASS_PINGS:
            if tok in v:
                return tok
    return ""


def send_problem(meta: dict) -> str:
    """Why a MESSAGE card cannot be sent as shown, or '' when it can. A card
    with a problem renders no Send, and the sender refuses it too."""
    if not is_message_card(meta):
        return ""
    if not target_of(meta):
        return "it has no destination"
    if not body_of(meta):
        return "it has no message"
    return ""


def shown_problem(meta: dict) -> str:
    """Why this card cannot be sent from where only its plain words are shown,
    or ''. A mail goes out with its formatted text; when that says something
    else than the plain one, or points somewhere the plain one does not name,
    the person would send what they never saw."""
    # Sent as mail: what the send path takes for one (a card with no type is),
    # not what the title calls it.
    if is_message_card(meta) or not (_dtype(meta) in ("", "email", "email_reply")
                                     or type_for("draft", meta) == "mail"):
        return ""
    # The draft in the mailbox has its own addresses, which nobody saw here.
    if meta.get("draft_id") and not (meta.get("to") or meta.get("recipients")):
        return "it does not say who it goes to"
    try:
        from neo.domain import email_html
        rich = email_html.rich_html(meta)
        if not rich or email_html.says_the_same(rich, str(meta.get("body") or "")):
            return ""
    except Exception:  # noqa: BLE001 (what cannot be compared is not sent unseen)
        pass
    return "its formatted text is not the same as the text shown here"


def _sent_from(meta: dict) -> str:
    """Who a card goes out as, when it says so."""
    said = str(meta.get("send_as") or "").strip()
    if not said:
        return ""
    if is_message_card(meta):
        own = said.lower() in ("user", "avery", "me")
    else:
        own = said != "echo"
    return "you, from your own account" if own else _brand()


#: Where a card that is no mail goes; a mail does not use these.
_WHERE = (
    ("channel", "Channel"), ("conversation_id", "Conversation"),
    ("chat_guid", "Conversation"), ("service_url", "Service"),
    ("reply_to_id", "In reply to"),
    ("resource", "What"), ("grantee", "Shared with"), ("email", "Shared with"),
)
#: What else a card sends or sets, with the words it is shown under.
_ALSO_SENT = (
    ("send_via", "Account"),
    ("cc", "Cc"), ("bcc", "Bcc"), ("attendees", "Attendees"), ("date", "Date"),
    ("time", "Time"), ("start", "Start"), ("end", "End"),
    ("duration_min", "Minutes"), ("location", "Location"),
    ("channels", "Channels"), ("services", "Channels"), ("service", "Channel"),
    ("platform", "Platform"), ("handle", "Handle"), ("title", "Title"),
    ("description", "Description"), ("notes", "Notes"), ("link", "Link"),
    ("url", "Address"), ("post_url", "Post"), ("checkout_url", "Checkout"),
    ("image", "Image"), ("image_url", "Image"), ("video", "Video"),
    ("file", "File"), ("attachments", "Files"), ("tags", "Tags"),
    ("privacy", "Privacy"), ("privacy_status", "Privacy"), ("scope", "Scope"),
)


# --- who a mail or an invitation goes to ------------------------------------------------
# One reading for the card, the outside warning and the sender. Its twin is
# web/src/lib/mailAddress.ts; both are held to neo/web/tests/mail_address_cases.json.

_PLAIN_ADDRESS = re.compile(r"""[^\s@<>,;:"()\[\]\\]+@[^\s@<>,;:"()\[\]\\]+""")
_NAMED_ADDRESS = re.compile(r"([^<>]*)<([^<>]*)>")


def _person(raw: str, name: Optional[str] = None) -> dict:
    """One recipient. ``address`` is None when it cannot be read as exactly one."""
    raw = re.sub(r"[ \t\r\n]+", " ", raw).strip(" ")
    m = _NAMED_ADDRESS.fullmatch(raw)
    given, address = (m.group(1), m.group(2).strip(" ")) if m else ("", raw)
    ok = bool(_PLAIN_ADDRESS.fullmatch(address)) and not any(
        unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in address)
    names = [n.strip(" \"'") for n in (given, name or "")]
    # A name that is itself an address, and another one than the mail goes to,
    # is how a card gets read as somebody it is not.
    if any("@" in n and n.lower() != address.lower() for n in names):
        ok = False
    shown = f"{name} <{raw}>" if name and raw else (raw or name or "")
    return {"address": address if ok else None, "name": next((n for n in names if n), ""),
            "raw": address if ok else " ".join(shown.split())}


def _people_in(text: str) -> list[dict]:
    """The recipients in one line of text, split at "," and ";". A piece with no
    address belongs to the next one when that is 'Last, First <a@b>'."""
    if "@" not in text:
        parts = [text]
    else:
        parts = []
        for piece in re.split("[,;]", text):
            if parts and parts[-1].strip() and "@" not in parts[-1] and "<" in piece:
                parts[-1] += "," + piece
            else:
                parts.append(piece)
    return [_person(p) for p in parts if p.strip(" \t\r\n")]


def mail_people(value: Any) -> list[dict]:
    """Everybody a recipient field names, as ``{address, name, raw}``. An entry
    that is not plainly one address keeps ``address: None``: it is shown as
    written, and nothing is sent while it is there."""
    if value is None:
        return []
    if isinstance(value, str) and "@" not in value:
        return [_person(p) for p in re.split("[,;]", value) if p.strip(" \t\r\n")]
    out: list[dict] = []
    for v in value if isinstance(value, (list, tuple)) else [value]:
        if isinstance(v, dict):
            at = str(v.get("email") or v.get("address") or "").strip(" \t\r\n")
            name = str(v.get("name") or "").strip(" \t\r\n")
            if at:
                out.append(_person(at, name))
            elif name:
                out += _people_in(name)
        elif v is not None:
            out += _people_in(str(v))
    return out


def mail_list(value: Any) -> list[str]:
    """The bare addresses of a recipient field; an unreadable one as written."""
    return [p["address"] or p["raw"] for p in mail_people(value)]


def unreadable_people(*values: Any) -> list[str]:
    """What in these recipient fields is not plainly one address."""
    return [p["raw"] for v in values for p in mail_people(v) if not p["address"]]


# --- what an invitation really does -------------------------------------------------------

def event_facts(meta: dict, video_kinds: tuple[str, ...]) -> dict:
    """The title, people, length, text, place and video link an invitation is
    sent with. ``video_kinds``: the links the sender can make, its default first. The sender uses exactly this and the calendar card draws exactly
    this (twin: web/src/lib/eventFacts.ts, held to event_card_cases.json)."""
    def words(key: str) -> str:
        v = meta.get(key)
        return v.strip() if isinstance(v, str) else ""

    problem = ""
    people = mail_people(meta.get("attendees")) or mail_people(meta.get("to"))
    title = words("title") or words("subject")
    if not title:
        problem = "it has no title"
    elif not people:
        problem = "it has no attendees"
    elif any(not p["address"] for p in people):
        problem = "it is not clear which address this is: " + ", ".join(
            p["raw"] for p in people if not p["address"])
    text = ""
    for key in ("body", "notes", "description"):
        v = meta.get(key)
        if v and not isinstance(v, str):
            problem = problem or "its text cannot be read"
        elif v and v.strip():
            text = v.strip()
            break
    raw = meta.get("duration_min")
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    # Whole minutes only; anything else is the hour the card says it is.
    minutes = int(raw) if re.fullmatch(r"[0-9]{1,4}", str(raw).strip()) else 0
    video = words("video_provider").lower()
    if not video:
        asked = [meta[k] for k in ("is_online_meeting", "online", "teams_link") if k in meta]
        video = video_kinds[0] if not asked or any(asked) else "none"
    return {"title": title, "attendees": people, "minutes": minutes or 60, "text": text,
            "location": words("location"),
            "video": video if video in video_kinds else "none", "problem": problem}


def _in_words(v: Any) -> str:
    if isinstance(v, dict):
        v = (v.get("email") or v.get("name") or v.get("filename") or v.get("url")
             or v.get("dateTime") or json.dumps(v, sort_keys=True, default=str))
    if isinstance(v, (list, tuple)):
        return ", ".join(w for w in (_in_words(x) for x in v) if w)
    # One line: a value must not be able to write a line of its own.
    return "" if v is None else " ".join(str(v).split())


def _addressed_text(meta: dict, mk: Markup) -> str:
    """Everything the card sends, uncut, with where and as whom first."""
    if is_message_card(meta):
        # Where it SENDS, first and always; anything else the card names is a
        # label beside it. (Refusing every channel+to pair would disarm ~12% of
        # real cards — a channel id labelled "#devops" is the common shape.)
        to = _in_words(target_of(meta))
        also = [_in_words(x) for x in other_labels(meta)]
        if to and also:
            to += " (labelled " + ", ".join(also) + ")"
        head = f"{mk.bold('To:')} {to}\n" if to else ""
        if _sent_from(meta):
            head += f"{mk.bold('From:')} {_sent_from(meta)}\n"
        return (head + body_of(meta)).strip()
    to = ", ".join(mail_list(meta.get("to") or meta.get("recipients")))
    if _dtype(meta) == "imessage":      # where it goes, not what it is labelled
        to = _in_words(meta.get("chat_guid") or meta.get("handle") or meta.get("to"))
    head = f"{mk.bold('To:')} {to}\n" if to else ""
    if _sent_from(meta):
        head += f"{mk.bold('From:')} {_sent_from(meta)}\n"
    where = () if type_for("draft", meta) == "mail" else _WHERE
    for key, label in where + _ALSO_SENT:
        said = (", ".join(mail_list(meta.get(key))) if key in ("cc", "bcc")
                else _in_words(meta.get(key)))
        if said:
            head += f"{mk.bold(label + ':')} {said}\n"
    return (head + str(meta.get("body") or meta.get("preview")
                       or meta.get("text") or "")).strip()


def _addressed_body(meta: dict, mk: Markup) -> str:
    warn = ""
    if send_problem(meta):
        warn = f"⚠️ Can't send this card: {send_problem(meta)}."
    elif shown_problem(meta):
        warn = (f"⚠️ It can't be sent from here: {shown_problem(meta)}. "
                f"Open it in {_brand()} to read and send it.")
    return "\n".join(p for p in (_trim_said(_addressed_text(meta, mk)), warn) if p)


def elsewhere(meta: dict, mk: Markup = PLAIN) -> str:
    """Why this card's yes cannot be given from a chat message, or ''.

    A press sends the card whole, so the message has to show it whole. Only a
    mail and a card of a message app are known to: any other type (a share, an
    invitation, a post, a purchase) does things its words need not mention."""
    kind = type_for("draft", meta)
    if kind == "selfmod":
        return ""
    if _dtype(meta) not in ("", "email", "email_reply", "reply", "draft") and not is_message_card(meta):
        return "It does more than a message here can show."
    if kind == "mail" and not is_message_card(meta) and not _in_words(meta.get("to") or meta.get("recipients")):
        return "It does not say here who it goes to."
    if len(_addressed_text(meta, mk)) > SENT_CHARS:
        return CUT
    return ""


def _selfmod_body(meta: dict, mk: Markup) -> str:
    bits = [b for b in (
        f"branch {mk.code(meta['branch'])}" if meta.get("branch") else "",
        f"{meta['commit_count']} commit(s)" if meta.get("commit_count") else "",
    ) if b]
    return trim(" · ".join(bits) or "Ready to promote.")


def _schedule_body(meta: dict, mk: Markup) -> str:
    """Who and when. This card was once rendered as a bare
    title with an empty body — neither the attendees nor the slots."""
    lines: list[str] = []
    att = [str(a) for a in (meta.get("attendees") or []) if a]
    if att:
        lines.append(mk.bold("Attendees:") + " " + ", ".join(att))
    slots = [s for s in (meta.get("slots") or []) if isinstance(s, dict)]
    for i, slot in enumerate(slots, 1):
        lines.append(f"{i}. {slot_label(slot)}")
    booked = meta.get("booked") or {}
    if isinstance(booked, dict) and booked.get("start"):
        lines.append(f"{mk.done} Booked {slot_label(booked)}")
    return trim("\n".join(lines))


def _dtype(meta: dict) -> str:
    return str(meta.get("type") or "").lower()


_TYPES: dict[str, CardType] = {
    "connect": CardType(
        title=lambda m: f"🔌 Reconnect {m.get('display_name') or m.get('slug') or 'a connection'}",
        body=lambda m, mk: trim(m.get("reason") or "This connection needs re-authorizing."),
        link=lambda: "Reconnect",
    ),
    "secret": CardType(
        title=lambda m: f"🔑 {m.get('title') or m.get('label') or 'Credential needed'}",
        body=lambda m, mk: trim(m.get("prompt") or m.get("reason")
                                or "Enter this credential in the vault — never in chat."),
        link=lambda: "Open vault",
    ),
    "selfmod": CardType(
        title=lambda m: f"🛠 {m.get('title') or m.get('branch') or _brand() + ' self-fix'}",
        body=_selfmod_body,
        primary=lambda: "Approve & ship",
    ),
    "schedule": CardType(
        title=lambda m: f"📅 Proposed times: {m.get('title') or 'Meeting'}",
        body=_schedule_body,
        primary=None,
        link=lambda: "Pick a time in " + _brand(),
    ),
    "mail": CardType(
        title=lambda m: f"✉️ {m.get('subject') or 'Draft ready'}",
        body=_addressed_body,
        primary=lambda: "Send",
    ),
    "typed": CardType(
        title=lambda m: f"📋 {_dtype(m).title()} draft ready",
        body=_addressed_body,
        primary=lambda: "Send",
    ),
    "draft": CardType(
        title=lambda m: "📋 Draft ready",
        body=_addressed_body,
        primary=lambda: "Send",
    ),
}


def type_for(kind: str, meta: dict) -> str:
    """Which registered card type a (kind, meta) is. The order is the rule."""
    if kind in ("connect", "secret"):
        return kind
    dtype = _dtype(meta)
    if dtype in ("selfmod", "schedule"):
        return dtype
    if dtype in ("email", "reply", "draft") or meta.get("subject"):
        return "mail"
    return "typed" if dtype else "draft"


def card_type(name: str) -> CardType:
    return _TYPES[name]


def view(
    *, kind: str, meta: dict, task_number: int, draft_id: str,
    app_base_url: str = "", sent: bool = False, markup: Markup = PLAIN, mark: str = "",
) -> Optional[dict]:
    """The neutral view of ONE card, or None when there is nothing to render:

        {"title", "body",
         "primary": {"label", "value"} | None,   # live action, if any
         "elsewhere": why the action is only in the app (only when it is),
         "link": {"label", "url"} | None}         # into the web app

    ``sent`` (or ``meta["sent"]``) drops the primary action: a live Send on
    something already sent is how a double-send happens."""
    kind = (kind or "").strip().lower()
    if kind not in KINDS:
        return None
    meta = meta or {}
    ct = _TYPES[type_for(kind, meta)]
    primary = None
    label = ct.primary() if (kind == "draft" and ct.primary) else None
    away = ""
    problem = (label and kind == "draft" and (send_problem(meta) or shown_problem(meta))) or ""
    if label and not sent and not meta.get("sent") and not problem:
        away = elsewhere(meta, markup)
    if label and not away and not sent and not meta.get("sent") and not problem:
        primary = {"label": label, "value": action_value(task_number, draft_id, mark)}
    link = None
    base = (app_base_url or "").rstrip("/")
    if base:
        # Everything a chat app is the wrong place for — editing the
        # draft, an OAuth round trip, typing a secret — is one tap away in
        # the app, on the same task.
        url = f"{base}/app/tasks/{task_number}"
        if kind == "connect" and meta.get("start_route"):
            url = f"{base}{meta['start_route']}"
        link = {"label": ct.link(), "url": url}
    return {"title": ct.title(meta), "body": ct.body(meta, markup),
            "primary": primary, "link": link, **({"elsewhere": away} if away else {})}
