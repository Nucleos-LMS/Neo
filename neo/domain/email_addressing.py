"""Email addressing judge — should Neo reply to this email?

When the assistant's mailbox is cc'd / to'd on a thread, Neo must decide whether the
latest message is actually FOR it. Per the super admin: use judgment, not a
tag. If addressed by name ("Neo", "Neo") it's obvious → respond. If only
cc'd for awareness, or you're not highly confident it's addressed to Neo or
wants Neo to act → DO NOT respond. Default to silence when unsure.

This is the email analogue of Slack's "@EchoBot in group channels" rule, but
looser: email has no @mention, so it's a confidence call. We bias hard toward
NOT responding (a missed reply is recoverable; an unprompted reply to a human
thread is noise).
"""
from __future__ import annotations

import logging
import os
from neo.core.config import setting
import re
from dataclasses import dataclass

from neo.core import intelligence

log = logging.getLogger("neo.domain.email_addressing")



def echo_addresses() -> set[str]:
    """Every address that IS the assistant: the env list (or the configured
    mailbox) PLUS the org's ``assistant_mailbox_aliases``. The aliases matter
    during a rename: the mailbox's primary became neo@ while people still
    write to echo@ (an alias of the same mailbox) — without them
    mail To: echo@ read as "not addressed to us", and echo@ as a third party."""
    from neo.core import org_config
    raw = (os.environ.get("NEO_EMAIL_ADDRESSES")
           or setting("EMAIL_ADDRESSES") or "")
    if not raw:
        raw = org_config.assistant_mailbox()
    try:
        raw = f"{raw},{org_config.get('assistant_mailbox_aliases') or ''}"
    except Exception:  # noqa: BLE001 — an unreadable setting never drops the primary
        pass
    return {a.strip().lower() for a in raw.split(",") if a.strip() and "@" in a}


def cc_echo_enabled(user_email: str | None, *, store=None) -> bool:
    """Does this user want echo@ kept on the Cc of emails Neo drafts for them?

    DEFAULT IS NO (Avery — "make it so Neo's drafted emails don't
    CC Neo by default"). Every draft path used to append echo@ unconditionally
    so its inbound monitoring would catch replies; that put a bot address on
    human threads nobody asked to widen. The preference lives in the per-user
    ``email_cc_echo`` setting (Settings -> "Email Cc"), so a user who wants the
    follow-up monitoring can opt back in for themselves.

    Reads the store when one is handed in (the web and Slack callers all
    have one); otherwise does a read-only sqlite peek so prompt assembly can
    consult it without importing storage. Any failure -> False: the safe answer
    is the one that does NOT add a recipient.
    """
    email = _norm(user_email)
    if not email:
        return False
    if store is not None:
        base = getattr(store, "_base", store)
        try:
            return bool((base.get_user_settings(email) or {}).get("email_cc_echo"))
        except Exception:  # noqa: BLE001 — never block a draft on a settings read
            return False
    import json
    import sqlite3
    from neo.core.paths import state_db_path
    db = state_db_path()
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        row = conn.execute(
            "SELECT settings_json FROM user_settings WHERE user_email = ?", (email,)
        ).fetchone()
        conn.close()
    except Exception:  # noqa: BLE001 — table/db may not exist yet
        return False
    if not row or not row[0]:
        return False
    try:
        return bool((json.loads(row[0]) or {}).get("email_cc_echo"))
    except (ValueError, TypeError):
        return False


# Direct name-addressing: "Neo, ..." / "Hey Neo" / "@Neo", plus the legacy
# names "Echo" / "EchoBot" that people still type (kept until phase 2).
# Word-boundary, case-insensitive; requires Neo to be ADDRESSED, not merely
# mentioned in passing ("the echo of...") — so we look for vocative/imperative
# shapes: leading address, or followed by a comma / request verb.
_NAME = r"(?:echo\s*bot|echobot|echo|neo)"
_ADDRESSED_RE = re.compile(
    rf"(?:^|\n|\bhey\s+|\bhi\s+|\bhello\s+|@){_NAME}\b\s*[:,]?\s",
    re.IGNORECASE,
)

# Directed-at-Neo phrasings the salutation regex misses (e.g. a colleague's
# "Let's have Neo do it - How do we execute on that Neo?"). Two shapes:
#   - directives: "have/ask/let/get Neo …", "Neo can/could/should/will/
#     please …", "Neo to <verb>"
#   - trailing vocative: "…, Neo?" / "… Neo?" at a sentence end
# Senders are already bounded upstream (corporate-requester gate), so the
# false-positive cost of a mere-mention match is a draft nobody asked for,
# not an outbound send.
_DIRECTED_RE = re.compile(
    rf"(?:\b(?:have|ask|let|get)\s+{_NAME}\b"
    rf"|\b{_NAME}\s+(?:can|could|should|will|please|to)\b"
    rf"|[,\s]{_NAME}\s*[?!.])",
    re.IGNORECASE,
)


@dataclass
class AddressDecision:
    respond: bool
    confidence: float
    reason: str


def _norm(a: str | None) -> str:
    return (a or "").strip().lower()


def should_respond(
    *,
    subject: str,
    body: str,
    from_addr: str,
    to_addrs: list[str] | None = None,
    cc_addrs: list[str] | None = None,
    echo_addrs: set[str] | None = None,
    requester: str | None = None,
    store=None,
) -> AddressDecision:
    """Decide whether Neo should reply. Conservative: silent unless confident."""
    echo_set = echo_addrs or echo_addresses()
    to_l = {_norm(a) for a in (to_addrs or [])}
    cc_l = {_norm(a) for a in (cc_addrs or [])}
    text = f"{subject}\n\n{body}"

    # Never reply to our own mail (loop guard).
    if _norm(from_addr) in echo_set:
        return AddressDecision(False, 1.0, "from Neo itself")

    in_to = bool(echo_set & to_l)
    in_cc = bool(echo_set & cc_l)
    if not (in_to or in_cc):
        return AddressDecision(False, 1.0, "Echo not on the recipients")

    named = bool(_ADDRESSED_RE.search(text)) or bool(_DIRECTED_RE.search(text))

    # Obvious: addressed by name → respond (Avery: "if addressed by name … obvious").
    if named:
        return AddressDecision(True, 0.95, "addressed by name (Echo/EchoBot)")

    # In the To line (not merely Cc) → a direct hand-off: someone forwarded or
    # addressed the mail TO echo@ (e.g. "can you help draft a response?") even
    # without naming Neo. Per the model, Neo responds to whoever included it.
    # The upstream corporate-requester gate bounds who ever reaches here.
    if in_to:
        return AddressDecision(True, 0.9, "Echo is a direct To recipient (hand-off)")

    # Cc-only, no name → awareness. Judgment call, default NO; let the model
    # catch only a clear request explicitly aimed at Neo, else stay silent.
    verdict = _ai_should_respond(subject, body, in_to=in_to, in_cc=in_cc,
                                 requester=requester, store=store)
    return verdict


def _ai_should_respond(subject: str, body: str, *, in_to: bool, in_cc: bool,
                       requester: str | None = None, store=None) -> AddressDecision:
    """LLM judgment for the not-named case. Fails CLOSED (no response) on any
    error or low confidence — silence is the safe default."""
    system = (
        "You decide whether an AI assistant named Neo should REPLY to an email. "
        "Neo is a recipient (To or Cc) but was NOT addressed by name in the text. "
        "Reply ONLY if you are HIGHLY confident the latest message is asking Neo "
        "specifically to do something (a clear request/question directed at Neo, "
        "e.g. it's the primary To recipient and the body asks for an action Neo "
        "would do). If Neo was merely cc'd for awareness, if the request is aimed "
        "at a human, or if you're at all unsure — DO NOT reply. Silence is the "
        "correct default. Output exactly: 'YES <0-1 confidence> <reason>' or "
        "'NO <0-1 confidence> <reason>'. Only YES with confidence >= 0.8 should "
        "ever respond."
    )
    user = f"Neo is in {'To' if in_to else 'Cc'}.\nSubject: {subject}\n\nBody:\n{body[:2000]}"
    raw = intelligence.complete(
        user, purpose="email_addressing", max_tokens=60, system=system,
        # FOR the sender whose mail is being judged.
        requester=requester, store=store,
    )
    if raw is None:
        log.warning("email_addressing: classifier unavailable → silent")
        return AddressDecision(False, 0.0, "classifier error → silent")
    out = raw.strip()

    # Tolerate template artifacts the model sometimes emits — angle brackets
    # ("NO <0.15> <reason>…") and leading whitespace — which otherwise broke the
    # anchored match and silently dropped valid verdicts to "unparseable".
    out_clean = out.replace("<", " ").replace(">", " ").strip()
    m = re.search(r"\b(YES|NO)\b\s+([0-9]*\.?[0-9]+)\s*(.*)", out_clean,
                  re.IGNORECASE | re.DOTALL)
    if not m:
        return AddressDecision(False, 0.0, f"unparseable verdict → silent ({out[:40]})")
    yes = m.group(1).upper() == "YES"
    try:
        conf = float(m.group(2))
    except ValueError:
        conf = 0.0
    reason = (m.group(3) or "").strip()[:120]
    # Respond only on a confident YES.
    if yes and conf >= 0.8:
        return AddressDecision(True, conf, reason or "confident it's a request for Echo")
    return AddressDecision(False, conf, reason or "not confident it's for Echo → silent")
