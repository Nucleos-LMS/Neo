"""The mail interface — one capability, many provider apps.

WHY: mail provider apps such as Microsoft and Google connect to one mail
interface, and a connected mail account is a requirement of mail features being
installed.

WHAT THIS REPLACES. ``ms_graph.GraphClient`` is instantiated 71 times across 39
files, and it is not a mail integration at all — it is five capabilities in one
object (mail, calendar, files/SharePoint, Teams chat, directory admin). Because
every mail feature reached for that concrete class, "Microsoft 365" could not be
an app: it WAS the mail layer. Google mail had the mirror-image problem, with no
wrapper at all — ``build("gmail", "v1", ...)`` open-coded in five places.

So the split is:

  * PLATFORM (this module) — what a mailbox can DO. Provider-neutral, no
    hostname, no vendor, no org.
  * PROTOCOL (``_ADAPTERS``) — how to speak to one KIND of mail server. A
    closed set, because each entry is real code: Microsoft Graph, Gmail API.
  * APP (a registry row today, an ``org_apps`` record tomorrow) — one account
    on one of those protocols. An OPEN set: a second Google mailbox is a
    record, not a commit. This is what lets ms_graph and google_primary stop
    being platform.

A feature that needs mail asks for ``mail.for_user(email)``. If that person
has no mail account connected, it raises ``NoMailAccount`` naming exactly what
to connect — which is the "connected mail account is a requirement" half of
the ruling, expressed as a type instead of an assumption.

WHOSE MAILBOX — the rule this interface exists to make structural. ``for_user``
resolves through ``connections.credentials_for`` and accepts ONLY a grant the
requester owns. It will never hand back a borrowed mailbox, because a borrowed
mailbox is how one person's reply gets drafted in another person's account:
a default client must not stand in for another user. An org mailbox that legitimately sends as itself
(echo@) is ``for_org``, asked for by name, never resolved by accident.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("neo.mail")

CAPABILITY = "mail"

#: Protocols this platform can actually speak. CLOSED — each is code. Apps
#: are open: any number of accounts may declare one of these.
MAIL_PROTOCOLS = ("microsoft_graph", "gmail")


class MailError(RuntimeError):
    """Base for interface-level mail failures."""


class NoMailAccount(MailError):
    """Nobody has connected a mailbox for this person.

    Not an error to paper over: mail features REQUIRE a connected mail
    account, so this is the intended, informative outcome of asking for a
    mailbox that does not exist yet. Carries ``connect_slugs`` so the caller
    can put a Connect button in front of the right person instead of
    explaining the situation in prose."""

    def __init__(self, requester: str | None, connect_slugs: list[str],
                 detail: str = ""):
        self.requester = requester
        self.connect_slugs = connect_slugs
        options = ", ".join(connect_slugs) or "a mail provider"
        super().__init__(
            f"no mail account connected for {requester or 'this user'}"
            + (f": {detail}" if detail else "")
            + f" — connect one of: {options}")


class MailNotSupported(MailError):
    """This provider cannot do that. Better than a silent no-op: a feature
    that needs threading should say so rather than quietly returning []."""


@dataclass
class Message:
    """The fields call sites actually read, normalized across providers.

    Deliberately small. ``raw`` keeps the provider's own payload for the few
    places that genuinely need a vendor field, so normalization never has to
    grow to cover everything before this is useful."""

    id: str
    thread_id: str | None = None
    subject: str = ""
    sender: str = ""
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    received_at: str = ""          # ISO 8601, provider's own stamp
    preview: str = ""
    body: str = ""
    is_draft: bool = False
    raw: dict[str, Any] = field(default_factory=dict)
    # What the inbox surfaces render, so a route can
    # serve ANY provider's message without reaching into ``raw``.
    sender_name: str = ""
    unread: bool = False
    web_link: str = ""
    body_type: str = "text"        # "text" | "html"


class MailAccount:
    """One connected mailbox. Subclassed per PROTOCOL, never per app.

    Every method raises MailNotSupported by default, so a protocol that
    genuinely lacks a capability says so instead of returning a convincing
    empty result."""

    protocol: str = ""

    def __init__(self, *, slug: str, address: str | None = None):
        self.slug = slug            # which APP this account came from
        self.address = address or ""
        self.key = slug             # selector: slug, or slug:account
        self.account: str | None = None

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<{type(self).__name__} {self.slug} {self.address}>"

    # ---- read ----------------------------------------------------------
    def list_messages(self, folder: str = "inbox", top: int = 10) -> list[Message]:
        raise MailNotSupported(f"{self.protocol}: list_messages")

    def search(self, query: str, top: int = 10) -> list[Message]:
        raise MailNotSupported(f"{self.protocol}: search")

    def sweep(self, terms: list[str], days: int = 30) -> list[Message]:
        """Union several searches, dedupe by thread, newest first.

        Present on the INTERFACE rather than in one provider because the
        reason for it is provider-independent: a single relevance-ranked
        query proves nothing, and an unverified "no such email exists" has
        gone out before."""
        seen: dict[str, Message] = {}
        for term in terms:
            for m in self.search(term, top=25):
                key = m.thread_id or m.id
                if key not in seen:
                    seen[key] = m
        return sorted(seen.values(), key=lambda m: m.received_at, reverse=True)

    def get(self, message_id: str) -> Message:
        raise MailNotSupported(f"{self.protocol}: get")

    def inbox(self, top: int = 10) -> list[Message]:
        """What needs the person: the Home widget's list. A protocol that can
        tell "already replied" apart overrides this to drop those; the default
        is simply the newest inbox messages."""
        return self.list_messages("inbox", top=top)

    # ---- triage (moves, never deletes) ----------------------------------
    def archive(self, message_id: str) -> str | None:
        """Move out of the inbox. Returns the message's id afterwards (some
        protocols re-key a moved message), for the caller's Undo."""
        raise MailNotSupported(f"{self.protocol}: archive")

    def unarchive(self, message_id: str) -> str | None:
        raise MailNotSupported(f"{self.protocol}: unarchive")

    def thread(self, message: Message | str) -> list[Message]:
        raise MailNotSupported(f"{self.protocol}: thread")

    def list_attachments(self, message_id: str) -> list[dict]:
        raise MailNotSupported(f"{self.protocol}: list_attachments")

    def get_attachment(self, message_id: str, attachment_id: str) -> bytes:
        raise MailNotSupported(f"{self.protocol}: get_attachment")

    # ---- drafts --------------------------------------------------------
    def list_drafts(self) -> list[Message]:
        raise MailNotSupported(f"{self.protocol}: list_drafts")

    def create_draft(self, *, to: list[str] | None = None, subject: str = "",
                     body: str = "", cc: list[str] | None = None,
                     in_reply_to: str | None = None,
                     reply_all: bool = True) -> Message:
        raise MailNotSupported(f"{self.protocol}: create_draft")

    def update_draft(self, draft_id: str, **fields: Any) -> Message:
        raise MailNotSupported(f"{self.protocol}: update_draft")

    def delete_message(self, message_id: str) -> None:
        raise MailNotSupported(f"{self.protocol}: delete_message")

    # ---- the ONLY transmit path ---------------------------------------
    def send_draft(self, draft_id: str) -> None:
        """Neo drafts; a human sends. Deliberately the only way out of this
        interface — there is no compose-and-send in one call, so an outbound
        message always exists as a reviewable draft first."""
        raise MailNotSupported(f"{self.protocol}: send_draft")


# --- provider discovery ---------------------------------------------------

def _declared_providers() -> list[tuple[str, str]]:
    """(slug, protocol) for every app declaring it provides mail.

    Reads BOTH surfaces (registry rows and org_apps records) through the
    shared capability discovery, so mail and calendar resolve apps the same
    way and a provider moving from the tree to a record needs no edit here."""
    from neo.domain import capabilities
    return capabilities.declared(CAPABILITY, MAIL_PROTOCOLS)


def _protocol_of(provides: Any) -> str | None:
    """A declaration provides mail over exactly one known protocol.

    ``provides`` is ``("mail:microsoft_graph",)`` — capability and protocol in
    one token, so a record cannot claim a capability without saying how it
    speaks, and an unknown protocol is ignored rather than trusted."""
    from neo.domain import capabilities
    return capabilities.protocol_of(provides, CAPABILITY, MAIL_PROTOCOLS)


def providers() -> list[str]:
    """Slugs of every app that declares it provides mail."""
    return [slug for slug, _proto in _declared_providers()]


# --- adapters -------------------------------------------------------------

def _adapter(protocol: str) -> type[MailAccount]:
    from neo.domain import mail_adapters
    return mail_adapters.for_protocol(protocol)


def _build(own: Any, email: str | None) -> MailAccount:
    acct = _adapter(own.protocol)(slug=own.slug,
                                  address=own.label or email or "",
                                  token_path=own.token_path)
    acct.key = own.key
    acct.account = own.account
    return acct


# --- resolution -----------------------------------------------------------

def accounts_for(email: str | None) -> list[MailAccount]:
    """EVERY mailbox this person has connected, default first.

    A person can have more than one (work Microsoft 365 and a personal
    Google). Only their OWN grants: a borrowed or org-level grant is skipped,
    never downgraded to. Order is declaration order with ``personal``-mode
    apps after work ones (capabilities._work_first), so connecting a personal
    account never moves an existing user's default."""
    from neo.domain import capabilities
    return [_build(o, email) for o in
            capabilities.own_accounts(email, CAPABILITY, _declared_providers())]


def for_user(email: str | None, account: str | None = None) -> MailAccount:
    """The mailbox Neo may act in when acting FOR ``email``.

    Only ever their OWN. A borrowed or org-level grant is skipped, not
    downgraded to silently — drafting one person's reply in another person's
    mailbox is the failure this refuses to make possible. ``account`` picks
    one when they have several (a key from ``accounts_for``, a slug, or an
    address); unknown selector → NoMailAccount, never a different mailbox."""
    candidates = _declared_providers()
    if not candidates:
        raise NoMailAccount(email, [], "no app declares that it provides mail")
    from neo.domain import capabilities
    owns = capabilities.own_accounts(email, CAPABILITY, candidates)
    chosen = capabilities.select(owns, account)
    if chosen is None:
        tried = [slug for slug, _p in candidates]
        if account and owns:
            raise NoMailAccount(
                email, tried,
                f"no connected mailbox matches {account!r} (have "
                f"{', '.join(o.key for o in owns)})")
        raise NoMailAccount(email, tried,
                            "none of them resolved to this person's own account")
    return _build(chosen, email)


def has_account(email: str | None) -> bool:
    """Whether mail features are installable for this person."""
    try:
        for_user(email)
        return True
    except NoMailAccount:
        return False


def for_org(slug: str) -> MailAccount:
    """An ORG mailbox, asked for BY NAME (echo@ sending as itself).

    Separate from ``for_user`` on purpose: an org mailbox is a legitimate
    sender, but it must never be what you get when you asked for a person's
    mailbox and they had none."""
    for candidate, protocol in _declared_providers():
        if candidate == slug:
            from neo.core import connections
            grant = connections.credentials_for(
                connections.AUTOMATION_PRINCIPAL(), slug)
            if not grant.available:
                raise NoMailAccount(None, [slug], "org mailbox not connected")
            return _adapter(protocol)(slug=slug, address="",
                                      token_path=grant.token_path)
    raise NoMailAccount(None, [slug], f"{slug} does not provide mail")
