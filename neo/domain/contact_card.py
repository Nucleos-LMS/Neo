"""The answers a contact source gives the contact card
(``neo/web/routes/contacts.py``), shared by every app that is one."""
from __future__ import annotations

from typing import Any


def found(profile: dict[str, Any], url: str | None = None) -> dict[str, Any]:
    return {"status": "found", "profile": {k: v for k, v in profile.items() if v}, "url": url}


def none() -> dict[str, Any]:
    return {"status": "none"}


def disconnected() -> dict[str, Any]:
    return {"status": "disconnected"}


def deferred(result: dict[str, Any] | None = None) -> dict[str, Any]:
    """A fast answer for a source whose real answer needs a headless browser:
    what we can say without one, flagged ``deferred`` so the card asks again
    with ``deep=1`` after it has painted. Never cached."""
    out = dict(result or {"status": "pending"})
    out["deferred"] = True
    return out
