"""Capability discovery shared by the provider-neutral interfaces (mail, calendar).

WHY: "Google is a connector/app." A member who
connected Google could not have Neo read their mail or calendar, because the
platform's mail and calendar surfaces only knew Microsoft. The fix is not a
Google branch. Apps DECLARE what they provide (``provides=("mail:gmail",
"calendar:google_calendar")``), and the platform asks "which of this person's
OWN connections provide <capability>?". Any app that declares one works,
whether it ships in the registry or is a runtime ``org_apps`` record.

This module holds the two halves every capability interface needs, so mail
and calendar cannot drift apart on the rule that matters:

  * ``declared(capability, protocols)``: (slug, protocol) for every app that
    declares the capability over a protocol this platform can speak.
  * ``own_accounts(email, capability, protocols)``: those of them that
    resolve to the person's OWN grant. A borrowed or org grant is skipped,
    never downgraded to. Mailbox and calendar reads are personal, and reading
    someone else's because yours was missing is the failure.

No vendor names here: a test reads this file's code tokens and fails on one.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

log = logging.getLogger("neo.capabilities")


def protocol_of(provides: Iterable[Any] | None, capability: str,
                protocols: Iterable[str]) -> str | None:
    """The protocol a declaration speaks ``capability`` over, if any.

    A token is ``"<capability>:<protocol>"``. A token without a protocol, or
    with one this platform has no adapter for, is ignored rather than trusted."""
    allowed = tuple(protocols)
    for token in provides or ():
        cap, _, proto = str(token).partition(":")
        if cap == capability and proto in allowed:
            return proto
    return None


def _work_first(mode: str | None) -> int:
    """Default ordering. When a person has more than one account for a
    capability, a ``personal``-mode app sorts after work/org-capable ones, so
    adding a personal connector never silently changes which mailbox or
    calendar an existing user's default resolves to. The choice comes from
    the app's declared ``identity_mode``, not from which vendor it is. Callers
    choose explicitly with an account selector."""
    return 1 if str(mode or "").strip().lower() == "personal" else 0


def declared(capability: str, protocols: Iterable[str]) -> list[tuple[str, str]]:
    """(slug, protocol) for every app declaring ``capability``.

    Reads BOTH surfaces: committed registry rows and runtime org_apps records,
    so a provider moving from the tree to a record needs no edit here."""
    protocols = tuple(protocols)
    rows: list[tuple[int, int, str, str]] = []
    seen: set[str] = set()

    from neo.core import integrations_registry as reg
    for integ in getattr(reg, "REGISTRY", ()):
        proto = protocol_of(getattr(integ, "provides", ()) or (), capability,
                            protocols)
        if proto and integ.slug not in seen:
            seen.add(integ.slug)
            rows.append((_work_first(getattr(integ, "identity_mode", None)),
                         len(rows), integ.slug, proto))

    try:
        from neo.domain import org_apps
    except ImportError:  # pragma: no cover
        org_apps = None  # type: ignore[assignment]
    if org_apps is not None:
        try:
            specs = org_apps.list_specs()
        except Exception:  # noqa: BLE001 — a record-store blip must not kill reads
            log.warning("%s: could not read app records", capability,
                        exc_info=True)
            specs = []
        for spec in specs:
            proto = protocol_of(spec.get("provides") or (), capability,
                                protocols)
            slug = spec.get("slug")
            if proto and slug and slug not in seen:
                seen.add(slug)
                rows.append((_work_first(spec.get("identity_mode")),
                             len(rows), slug, proto))
    rows.sort()
    return [(slug, proto) for _rank, _i, slug, proto in rows]


def is_own(grant: Any) -> bool:
    """THE guard: a grant is usable for a personal read only if it is
    available AND it is the requester's own. Everything else (an org grant,
    a borrowed one, one that needs approval) counts as not connected."""
    return bool(grant is not None and grant.available
                and getattr(grant, "source", None) == "own")


@dataclass
class OwnAccount:
    """One of the person's own connections that provides a capability."""
    slug: str
    protocol: str
    token_path: Path
    account: str | None = None   # named account under a multi-account app
    label: str = ""              # provider-reported address, if recorded

    @property
    def key(self) -> str:
        """Stable selector: ``slug`` for the default slot, ``slug:account``
        for a named one (a person's second Google, say)."""
        return f"{self.slug}:{self.account}" if self.account else self.slug


def _connections():
    from neo.core import connections
    return connections


def held_accounts(capability: str, person: str | None) -> list[OwnAccount]:
    """In a turn: the turn's own person's accounts, by name. The keys stay with
    the service, so ``token_path`` only says which account is meant."""
    from neo.domain import turn_http
    out = []
    for row in turn_http.accounts(capability, person) if person else ():
        a = OwnAccount(slug=row["slug"], protocol=row["protocol"], token_path=turn_http.HELD,
                       account=row.get("account"), label=row.get("label") or "")
        a.token_path = turn_http.HELD / a.key
        out.append(a)
    return out


def own_accounts(email: str | None, capability: str,
                 providers: list[tuple[str, str]]) -> list[OwnAccount]:
    """Every OWN connection of ``email`` among ``providers``, in order.

    Named accounts of a multi-account app are included, each checked through
    the same choke point (``credentials_for(..., account=name)``) and the same
    own-only guard."""
    from neo.domain import turn_http
    if turn_http.in_turn():
        return [a for a in held_accounts(capability, email) if (a.slug, a.protocol) in providers]
    conns = _connections()
    out: list[OwnAccount] = []
    for slug, protocol in providers:
        try:
            grant = conns.credentials_for(email, slug)
        except Exception:  # noqa: BLE001 — one bad app must not hide the rest
            log.warning("%s: resolving %s for %s failed", capability, slug,
                        email, exc_info=True)
            grant = None
        labels: dict[str | None, str] = {}
        named: list[str] = []
        lister = getattr(conns, "list_accounts", None)
        if lister is not None and is_own(grant):
            try:
                for a in lister(email, slug) or ():
                    labels[a.get("account")] = a.get("label") or ""
                    if a.get("account"):
                        named.append(a["account"])
            except Exception:  # noqa: BLE001 — labels are garnish
                log.debug("%s: list_accounts(%s) failed", capability, slug,
                          exc_info=True)
        if is_own(grant):
            out.append(OwnAccount(slug=slug, protocol=protocol,
                                  token_path=grant.token_path,
                                  label=labels.get(None, "")))
        for name in named:
            try:
                g = conns.credentials_for(email, slug, account=name)
            except Exception:  # noqa: BLE001
                continue
            if is_own(g):
                out.append(OwnAccount(slug=slug, protocol=protocol,
                                      token_path=g.token_path, account=name,
                                      label=labels.get(name, "")))
    return out


def select(accounts: list[OwnAccount], selector: str | None) -> OwnAccount | None:
    """Pick one account by selector: its key (``slug`` / ``slug:account``),
    its slug, or its recorded address. No selector means the first (default)."""
    if not accounts:
        return None
    if not selector:
        return accounts[0]
    want = selector.strip().lower()
    for a in accounts:
        if a.key.lower() == want:
            return a
    for a in accounts:
        if a.slug.lower() == want or (a.label and a.label.lower() == want):
            return a
    return None
