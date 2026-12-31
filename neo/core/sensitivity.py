"""Sensitivity gate for Neo's outgoing replies (multi-user Slack/Teams/etc.).

Background: the Slack allowlist is OPEN — any workspace user
can talk to Neo. But Neo runs on the data owner's connections (Gmail, Drive,
Calendar, HubSpot, ...). The risk isn't Neo *reading* that data (it acts as the
owner); it's *sharing* it with a different requester. So we gate Neo's OUTGOING
reply, right before it posts to a channel, whenever requester != data owner.

Three verdicts (mirrors project sensitivity policy):
  - "share"     — fine to post in-thread.
  - "block"     — never share in a multi-party context, any user (Tier 3 +
                  the hard-blocked Tier-2 cores). Neo refuses in-thread.
  - "ask_owner" — hold the reply, get the data owner's approval via their
                  channel of choice, notify the super admin always, then post or refuse.

Decision flow (cheap → expensive):
  1. requester IS the owner  -> "share" (owner sees their own data).
  2. hard-block pattern hit  -> "block".
  3. no sensitive signal at all in request+reply -> "share" (fast path, no LLM).
  4. otherwise -> AI intent check (Haiku); default "ask_owner" on uncertainty
     or any classifier failure ("better one ping too many than one leak").

This module is pure/decision-only: it does NOT post, DM, or hold state — the
bot.py gate hookup (Phase 2) and approval flow (Phase 3) consume its verdict.
"""
from __future__ import annotations

import logging
import re
from typing import Literal, Optional

from neo.core import intelligence

log = logging.getLogger("neo.sensitivity")

Verdict = Literal["share", "block", "ask_owner"]


# --- Tier 3: hard-block, any user, always (credentials/secrets/infra). --------
_HARD_BLOCK_TERMS = (
    "api key", "api token", "access token", "oauth token", "bearer token",
    "private key", "secret key", "client secret", "password", "passphrase",
    ".env", "credentials.json", "authorized_keys", "id_rsa", "service account",
)

# --- Tier 2: DM-the-owner-to-confirm. Keyword prefilter (the AI check makes ---
# the real call; these just decide whether to spend an LLM call at all).
_TIER2_TERMS = (
    # identifiers / PII
    "ssn", "social security", "itin", "passport number", "passport #",
    "driver's license", "drivers license", "date of birth", "dob",
    "home address", "personal cell", "personal phone",
    # financial
    "bank account", "routing number", "account number", "wire", "iban",
    "credit card", "card number", "salary", "compensation", "comp band",
    "equity", "stock option", "bonus", "payroll", "tax return", "w-2", "w2",
    "1099", "bank statement", "financial statement",
    # HR / personnel
    "performance review", "pip", "performance improvement", "disciplinary",
    "termination", "fired", "offer letter", "grievance", "complaint against",
    "investigation", "fmla", "leave of absence", "accommodation", "benefits",
    # health
    "medical", "diagnosis", "diagnosed", "prescription", "health insurance",
    "doctor", "therapist", "disability",
    # legal
    "nda", "under negotiation", "litigation", "lawsuit", "settlement",
    "attorney-client", "cap table", "term sheet",
    # account-adjacent
    "2fa", "verification code", "one-time code", "password reset", "login link",
    "magic link",
)

# --- Backstop: raw PII patterns to redact even on a "share" verdict. ----------
_PII_PATTERNS = (
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[redacted-SSN]"),                  # SSN
    (re.compile(r"\b(?:\d[ -]?){13,16}\b"), "[redacted-card/acct]"),          # card/acct
    (re.compile(r"\b\d{9,12}\b"), "[redacted-number]"),                       # long acct/routing
)


def _has_term(text: str, terms: tuple[str, ...]) -> bool:
    low = text.lower()
    for t in terms:
        # Short single-word terms (pip, dob, ssn, sb, w2, iban, fmla, ...) must
        # match on a word boundary, else they false-positive inside longer words
        # ("pip" in "pipeline", "dob" in "doable"). Multi-word phrases stay as
        # cheap substring checks.
        if " " not in t and len(t) <= 4 and t.isalnum():
            if re.search(rf"\b{re.escape(t)}\b", low):
                return True
        elif t in low:
            return True
    return False


def redact_pii(text: str) -> str:
    """Scrub raw SSN/card/account-looking numbers from outbound text.

    Backstop only — applied even when the verdict is "share", so a benign
    search that happens to surface a raw number doesn't leak into a channel.
    """
    if not text:
        return text
    out = text
    for pat, repl in _PII_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _ai_classify(request: str, draft_reply: str, *,
                 requester: Optional[str], store=None) -> Verdict:
    """Intent-aware classification via the fast model. Falls back to 'ask_owner'.

    Returns one of the three verdicts. Any error (no key, SDK missing, API
    failure, unparseable output) -> 'ask_owner' so uncertainty never leaks.
    """
    system = (
        "You are a privacy gate for an AI assistant that is about to post a "
        "reply in a SHARED channel, where the person who asked is NOT the owner "
        "of the underlying accounts/data. Decide if the drafted reply is safe "
        "to share. Reply with exactly one word:\n"
        "  share     - ordinary work context (a marketing email, client "
        "correspondence, a doc, a calendar event, CRM notes). Safe.\n"
        "  block     - credentials/secrets, or core personal data that should "
        "never be shared in a multi-party context (SSN, raw bank/card numbers, "
        "medical details, an individual's salary/comp).\n"
        "  ask_owner - sensitive-but-discretionary: HR/personnel matters, "
        "legal-in-negotiation, financial specifics, account-recovery info, or a "
        "request to dump one named person's private records. Needs the data "
        "owner's OK.\n"
        "When unsure between share and ask_owner, choose ask_owner. Output only "
        "the single word."
    )
    user = f"REQUEST:\n{request}\n\nDRAFTED REPLY:\n{draft_reply}\n\nVerdict:"
    out = intelligence.complete(
        user, purpose="sensitivity", max_tokens=8, system=system,
        # FOR the person whose turn drafted the reply being screened.
        requester=requester, store=store,
    )
    if out is None:
        log.warning("sensitivity: AI classify failed, defaulting ask_owner")
        return "ask_owner"
    word = out.strip().lower()
    if "block" in word:
        return "block"
    if "share" in word:
        return "share"
    return "ask_owner"


def classify(
    request: str,
    draft_reply: str,
    *,
    requester_is_owner: bool,
    requester: Optional[str] = None,
    store=None,
) -> Verdict:
    """Decide whether Neo may post `draft_reply` in answer to `request`.

    `requester_is_owner` short-circuits to "share": a user asking about their
    own data needs no gate. For everyone else, run the cheap→expensive flow.
    """
    if requester_is_owner:
        return "share"

    combined = f"{request}\n{draft_reply}"
    if _has_term(combined, _HARD_BLOCK_TERMS):
        return "block"
    if not _has_term(combined, _TIER2_TERMS):
        return "share"  # no sensitive signal -> fast path, skip the LLM
    return _ai_classify(request, draft_reply, requester=requester, store=store)
