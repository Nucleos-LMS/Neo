"""Share cards: access to an app or a device is granted by its OWNER's tap.

An agent in one thread may ask an agent in another to share an app or a device.
The right answer is that the person who owns the thing approves it, on a card.

A share card is ``{"type": "share", "resource": "app"|"device", "id": <slug or
device_id>, "grantee": <email>, "reason": "...", "draft_id": "share--..."}``.
Three rules, all enforced on the server, none taken from the card's own fields:

1. The SHARER is whoever owns the resource right now: the app's record owner
   or a co-owner the owner appointed, or the device's owner. ``sharer_of``
   reads that from the store, never from the card's text, so an agent cannot
   name a different approver.
2. Only that person's tap executes. A super admin is NOT a sharer here
   (``org_apps.can_manage`` lets one in for cleanup; this does not), and
   neither is the thread's owner, nor the grantee asking for access.
3. The tap does exactly one grant: a per-person app share, or a per-person
   device share. Device shares give browser use only (terminal and commands
   stay owner-only in ``device_control``), and nothing here changes ownership.

Turns cannot go around the card: the share endpoints refuse a turn-token
request (see ``refuse_turn_share``), so the only way an agent grants access is
by emitting this card.
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("neo.share_cards")

RESOURCES = ("app", "device")


class ShareCardError(Exception):
    """A share card that cannot execute. The message is shown to the clicker."""


def _norm(email: Any) -> str:
    return str(email or "").strip().lower()


def _org_apps():
    from neo.domain import org_apps  # noqa: WPS433 — keeps import cost off idle paths
    return org_apps


def _devices():
    from neo.core import devices  # noqa: WPS433
    return devices


def resource_of(card: dict) -> tuple[str, str]:
    kind = _norm(card.get("resource") or card.get("kind"))
    rid = str(card.get("id") or card.get("slug") or card.get("device_id") or "").strip()
    if kind not in RESOURCES:
        raise ShareCardError(f"A share card names an app or a device, not {kind or 'nothing'!r}.")
    if not rid:
        raise ShareCardError("This share card doesn't say which app or device to share.")
    return kind, rid


def sharers_of(kind: str, rid: str) -> list[str]:
    """Everyone whose tap can approve sharing this resource. [] = unknown."""
    if kind == "app":
        oa = _org_apps()
        owner = _norm(oa._owner_of(rid))  # noqa: SLF001
        if not owner:
            return []
        return oa.who_may_share(rid, [owner] + [o for o in (oa.list_owners(rid) or []) if _norm(o) != owner])
    dv = _devices()
    row = dv.get_device(rid) or {}
    owner = _norm(row.get("owner_email"))
    return [owner] if owner else []


def sharer_of(card: dict) -> str:
    """The primary sharer (record / device owner): who gets the bell."""
    try:
        kind, rid = resource_of(card)
        found = sharers_of(kind, rid)
    except Exception:  # noqa: BLE001 — a bad card rings nobody
        return ""
    return found[0] if found else ""


def name_of(kind: str, rid: str) -> str:
    """The stored name of what would be shared, or its id. Never the card's own
    words: the owner says yes to this name, and the yes shares ``rid``."""
    try:
        if kind == "app":
            return str((_org_apps().get_spec(rid) or {}).get("display_name") or rid)
        return str((_devices().get_device(rid) or {}).get("label") or rid)
    except Exception:  # noqa: BLE001
        return rid


def label_of(card: dict) -> str:
    who = _norm(card.get("grantee") or card.get("email")) or "someone"
    try:
        kind, rid = resource_of(card)
    except ShareCardError:
        return f"Share something with {who}"
    name = name_of(kind, rid)
    return f"Share {kind} {name}{'' if name == rid else f' ({rid})'} with {who}"


def _already(kind: str, rid: str, grantee: str) -> bool:
    try:
        if kind == "app":
            return grantee in [_norm(e) for e in _org_apps().list_shares(rid)]
        return grantee in [_norm(s.get("email")) for s in _devices().list_shares(rid)]
    except Exception:  # noqa: BLE001
        return False


#: What a share card asks for; everything else on it is what became of the question.
ASK = ("type", "resource", "kind", "id", "slug", "device_id", "grantee", "email", "label", "title")


def marked(card: dict) -> dict:
    """The card as its owner will read it: what is shared, under its stored name,
    and with whom, in the fields an approval acts on. Also which registration of
    its app it asks about (``app_mark``): the name alone could come to mean
    another app. All of it written by the service."""
    try:
        if str(card.get("type") or "").lower() == "share":
            kind, rid = resource_of(card)
            card = {**{k: v for k, v in card.items() if k not in ASK}, "type": "share", "resource": kind,
                    "id": rid, "label": name_of(kind, rid),
                    "grantee": _norm(card.get("grantee") or card.get("email"))}
            if kind == "app":
                return {**card, "app_mark": _org_apps()._stamp_mark(rid)}  # noqa: SLF001
    except Exception:  # noqa: BLE001 - without a mark an approval refuses
        log.info("share card: not marked", exc_info=True)
    return card


def replaced(was: dict, now: dict, made_at: int | None) -> bool:
    """Whether a share card (``was``, from ``made_at``) that is shown again
    asked about another app than there is now: a new question."""
    card = {**was, **now}
    if str(card.get("type") or "").lower() != "share":
        return False
    try:
        kind, rid = resource_of(card)
        return kind == "app" and not _org_apps().same_registration(rid, was.get("app_mark"), made_at)
    except Exception:  # noqa: BLE001 - an approval checks for itself
        return False


def execute(card: dict, clicker: str | None, *, asked_at: int | None = None) -> dict:
    """Run the grant the card proposes, as ``clicker``. Raises ShareCardError.
    ``asked_at`` is when the card was made, for one without an ``app_mark``."""
    me = _norm(clicker)
    if not me:
        raise ShareCardError(
            "A share card has to be approved in the Neo app by the person who "
            "owns what is being shared.")
    kind, rid = resource_of(card)
    grantee = _norm(card.get("grantee") or card.get("email"))
    if "@" not in grantee:
        raise ShareCardError("This share card doesn't name a valid person to share with.")
    sharers = sharers_of(kind, rid)
    if not sharers:
        raise ShareCardError(f"No {kind} {rid!r} exists to share.")
    if me not in sharers:
        raise ShareCardError(
            f"Only {sharers[0]} can approve sharing this {kind} - it's theirs to share.")
    mark = card.get("app_mark")
    if kind == "app" and not _org_apps().same_registration(rid, mark, asked_at):
        raise ShareCardError(
            f"This card was for an earlier app called {rid!r}, which was deleted, or "
            "it is from before cards kept which app they are for. "
            "Ask for a new card to share the one there is now.")
    if grantee in sharers and (kind != "app" or grantee in map(_norm, (
            _org_apps()._owner_of(rid), *(_org_apps().list_owners(rid) or [])))):  # noqa: SLF001
        raise ShareCardError(f"{grantee} already owns this {kind}.")
    if _already(kind, rid, grantee):
        return {"ok": True, "already": True, "resource": kind, "id": rid, "grantee": grantee}
    if kind == "app":
        try:
            _org_apps().share_app(rid, grantee, actor=me, mark=mark)
        except ValueError as e:     # deleted between the question and the save
            raise ShareCardError(str(e)) from e
    elif not _devices().share_device(rid, grantee, shared_by=me):
        raise ShareCardError("The device share didn't save. Try again in a moment.")
    log.warning("share card: %s %s shared with %s by %s", kind, rid, grantee, me)
    return {"ok": True, "resource": kind, "id": rid, "grantee": grantee, "shared_by": me}


TURN_SHARE_REFUSAL = (
    "Sharing access is the owner's call: emit a share card "
    "(neo/core/cards/share.md) and the owner taps Approve. A turn never "
    "calls the share endpoint itself.")


def is_turn_request(user: dict | None) -> bool:
    """True when the signed-in identity was injected from a turn token."""
    return bool(user) and (user.get("provider") == "turn-token")
