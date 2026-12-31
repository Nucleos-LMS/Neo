"""Voice rules for mail sent FROM the assistant's own mailbox, enforced in code.

The rules already existed as prompt text and kept regressing. The failure
that moved them here: a reply transmitted from the assistant's mailbox was
signed with the owner's name and made a first-person promise in that name. A mail from the assistant's
mailbox speaks as the assistant; it never signs as a person.

Two guards, both pure functions so every send path can call them:

* :func:`repair_signoff` — if the mail ENDS with a sign-off naming an org
  person ("Best,\\nOwen" / "Thanks, Owen Ownerly" / "— Owen"), the name is
  replaced with the assistant's name. Conservative on purpose: only the final
  non-empty line is ever rewritten, and only when it is a recognised person's
  name sitting in a sign-off (after a closing phrase, or dash-prefixed). Body
  prose is never touched; an unknown name is left alone.
* :func:`commitment_flags` — first-person promises of real-world action
  ("I'll call…", "I will send…") in an assistant-voiced mail. The assistant
  can't keep them and a reader takes them as the requester's promise. This is
  a FLAG, never a block: callers log it and post a note into the task thread.

:func:`guard_outbound_html` is the choke-point wrapper the app-only Graph
client calls on every send from the assistant mailbox.
"""
from __future__ import annotations

import html as _html
import logging
import re
import threading
from typing import Iterable

log = logging.getLogger("email_voice")

# Counters (process-lifetime), surfaced in the log line on every hit so a
# grep of the journal shows how often the model still gets this wrong.
_LOCK = threading.Lock()
COUNTERS: dict[str, int] = {"signoff_repaired": 0, "commitments_flagged": 0}


def _bump(key: str) -> int:
    with _LOCK:
        COUNTERS[key] = COUNTERS.get(key, 0) + 1
        return COUNTERS[key]


# A closing phrase on its own line ("Best," / "Thanks!" / "Kind regards").
_CLOSING = (
    r"(?:best(?:\s+regards|\s+wishes)?|kind\s+regards|warm(?:est)?\s+regards|regards|"
    r"many\s+thanks|thanks(?:\s+again|\s+so\s+much)?|thank\s+you(?:\s+again)?|cheers|"
    r"sincerely|yours(?:\s+truly)?|warmly|all\s+the\s+best|talk\s+soon|take\s+care)"
)
_CLOSING_LINE_RE = re.compile(rf"^\s*{_CLOSING}\s*[,.!]*\s*$", re.I)
# Closing + name on ONE line: "Best, Owen" / "Best regards — Owen Ownerly".
# Thanks/cheers are left out of the one-line form: "Thanks, Owen!" closing a
# note TO Owen is thanking him, not signing as him.
_INLINE_CLOSING = (
    r"(?:best(?:\s+regards|\s+wishes)?|kind\s+regards|warm(?:est)?\s+regards|regards|"
    r"sincerely|yours(?:\s+truly)?|warmly|all\s+the\s+best)"
)
_INLINE_RE = re.compile(rf"^(\s*{_INLINE_CLOSING}\s*[,.!]*\s*(?:[-–—]\s*)?)(.+?)\s*$", re.I)
# Dash signature: "-Owen" / "— Owen".
_DASH_RE = re.compile(r"^(\s*[-–—~]+\s*)(.+?)\s*$")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip().strip(".,!").strip().lower()


def _name_keys(names: Iterable[str]) -> set[str]:
    """Full names plus first names ("Owen Ownerly" -> also the legacy author label)."""
    keys: set[str] = set()
    for n in names or ():
        k = _norm(n)
        if not k:
            continue
        keys.add(k)
        first = k.split(" ")[0]
        if len(first) >= 2:
            keys.add(first)
    return keys


def _match_signoff_name(lines: list[str], keys: set[str]) -> str | None:
    """The person-name text in the FINAL sign-off of ``lines``, or None."""
    nonempty = [ln for ln in lines if ln.strip()]
    if not nonempty or not keys:
        return None
    # A short trailing footer behind a delimiter line ("—" / "--") is not the
    # sign-off — e.g. the "Follow this thread with Neo: <link>" footer that
    # draft_send appends to every as-assistant reply. Look above it.
    for i in range(len(nonempty) - 1, max(len(nonempty) - 5, 0) - 1, -1):
        if re.fullmatch(r"\s*(?:--|[—–]|-)\s*", nonempty[i]):
            nonempty = nonempty[:i]
            break
    if not nonempty:
        return None
    last = nonempty[-1].strip()
    # "Best, Owen"
    m = _INLINE_RE.match(last)
    if m and _norm(m.group(2)) in keys:
        return m.group(2).strip().rstrip(".,!")
    # "— Owen"
    m = _DASH_RE.match(last)
    if m and _norm(m.group(2)) in keys:
        return m.group(2).strip().rstrip(".,!")
    # "Best,\n\nOwen"
    if _norm(last) in keys and len(nonempty) >= 2 and _CLOSING_LINE_RE.match(nonempty[-2]):
        return last.rstrip(".,!")
    return None


def _replace_last(text: str, old: str, new: str) -> str:
    i = text.rfind(old)
    return text if i < 0 else text[:i] + new + text[i + len(old):]


def repair_signoff(body: str, *, names: Iterable[str], assistant: str) -> tuple[str, str | None]:
    """Plain text: rewrite a trailing person sign-off to ``assistant``.
    Returns ``(body, replaced_name_or_None)``."""
    if not body or not assistant:
        return body, None
    name = _match_signoff_name(body.splitlines(), _name_keys(names))
    if not name or _norm(name) == _norm(assistant):
        return body, None
    return _replace_last(body, name, assistant), name


_BLOCK_BREAK_RE = re.compile(r"(?i)<br\s*/?>|</p\s*>|</div\s*>|</li\s*>|</tr\s*>|</h\d\s*>")
_TAG_RE = re.compile(r"<[^>]+>")


def html_to_lines(body_html: str) -> list[str]:
    text = _BLOCK_BREAK_RE.sub("\n", body_html or "")
    text = _TAG_RE.sub("", text)
    return _html.unescape(text).replace("\xa0", " ").splitlines()


def repair_signoff_html(body_html: str, *, names: Iterable[str],
                        assistant: str) -> tuple[str, str | None]:
    """HTML: same rule as :func:`repair_signoff`, decided on the rendered
    text; the edit replaces the LAST text-node occurrence of the name (never
    inside a tag), which is the sign-off line the rule just matched."""
    if not body_html or not assistant:
        return body_html, None
    name = _match_signoff_name(html_to_lines(body_html), _name_keys(names))
    if not name or _norm(name) == _norm(assistant):
        return body_html, None
    parts = re.split(r"(<[^>]+>)", body_html)
    for variant in (_html.escape(name, quote=False), name):
        for i in range(len(parts) - 1, -1, -1):
            seg = parts[i]
            if seg.startswith("<") or variant not in seg:
                continue
            parts[i] = _replace_last(seg, variant, _html.escape(assistant, quote=False))
            return "".join(parts), name
    return body_html, None


# First-person promise of a real-world action the assistant can't perform.
_COMMIT_RE = re.compile(
    r"\bI(?:'ll|’ll|\s+will|\s+shall|(?:'m|’m|\s+am)\s+going\s+to)\s+"
    r"(?:also\s+|personally\s+|then\s+|be\s+sure\s+to\s+|make\s+sure\s+to\s+|go\s+ahead\s+and\s+)?"
    r"(call|phone|ring|text|pay|wire|transfer|sign|mail|ship|drop\s+off|deliver|"
    r"meet|stop\s+by|swing\s+by|reach\s+out|follow\s+up|get\s+back|circle\s+back|"
    r"send|email|confirm|verify|schedule|book|approve)\b",
    re.I,
)


def commitment_flags(text: str) -> list[str]:
    """The sentences in ``text`` that promise a first-person action."""
    if not text:
        return []
    out: list[str] = []
    for sent in re.split(r"(?<=[.!?])\s+|\n+", text):
        s = sent.strip()
        if s and _COMMIT_RE.search(s) and s not in out:
            out.append(s[:240])
    return out


def _is_assistant_mailbox(mailbox: str) -> bool:
    mb = (mailbox or "").strip().lower()
    if not mb:
        return False
    try:
        from neo.domain.email_addressing import echo_addresses
        return mb in {a.strip().lower() for a in echo_addresses()}
    except Exception:  # noqa: BLE001 — unknown → treat the shared mailbox as ours
        return True


def _assistant() -> str:
    try:
        from neo.domain import org_people
        return org_people.assistant_name()
    except Exception:  # noqa: BLE001
        return "Neo"


def _names(extra: Iterable[str] = ()) -> list[str]:
    try:
        from neo.domain import org_people
        return org_people.person_names() + [n for n in extra if n]
    except Exception:  # noqa: BLE001
        return [n for n in extra if n]


def guard_outbound_text(body: str, *, names: Iterable[str] | None = None,
                        assistant: str | None = None) -> str:
    """Plain-text form of the choke point, for callers that still hold the
    text (so their task-thread mirror matches what is actually sent)."""
    fixed, who = repair_signoff(body, names=_names() if names is None else names,
                                assistant=assistant or _assistant())
    if who:
        n = _bump("signoff_repaired")
        log.warning("email_voice: SIGNOFF_REPAIRED %r -> %r (count=%d)",
                    who, assistant or _assistant(), n)
    return fixed


def guard_outbound_html(body_html: str, *, mailbox: str, context: str = "",
                        names: Iterable[str] | None = None,
                        assistant: str | None = None) -> str:
    """The send choke point: called by the app-only Graph client on every
    reply / reply-all / send-mail. Only mail transmitted FROM the assistant's
    mailbox is touched (a send-via-user mailbox legitimately signs as them).
    Never raises — a guard failure must not eat a send."""
    try:
        if not _is_assistant_mailbox(mailbox):
            return body_html
        asst = assistant or _assistant()
        fixed, who = repair_signoff_html(
            body_html, names=_names() if names is None else names, assistant=asst)
        if who:
            n = _bump("signoff_repaired")
            log.warning("email_voice: SIGNOFF_REPAIRED %r -> %r on %s from %s "
                        "(count=%d)", who, asst, context or "send", mailbox, n)
        flags = commitment_flags("\n".join(html_to_lines(fixed)))
        if flags:
            n = _bump("commitments_flagged")
            log.warning("email_voice: COMMITMENT in %s from %s: %s (count=%d)",
                        context or "send", mailbox, " | ".join(flags), n)
        return fixed
    except Exception:  # noqa: BLE001
        log.exception("email_voice: guard failed; sending unmodified")
        return body_html
