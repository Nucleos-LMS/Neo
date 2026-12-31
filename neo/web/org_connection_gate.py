"""Who may connect, replace, pause or disconnect the ORGANIZATION's connection.

Some connections are one credential the whole deployment uses (a row whose
``identity_mode`` is "org"), and some fall back to one (``split``: the first
administrator's own file is what everybody else borrows). Being signed in is
enough to manage your OWN connection. It is not enough to repoint or switch
off everybody's. Every route that writes a connection asks here, so the answer
cannot drift from one provider to the next.

Two rules:

* the ROLE is read from the users table each time (a demotion counts at once)
  and an unreadable role is a no;
* an administrator who acts on an organization row acts on the ORGANIZATION's
  file, not on a same-named file in their own folder that nothing reads.
"""
from __future__ import annotations

import html
import logging
from typing import Any

from fastapi import Request

from .flags import multi_user_enabled

log = logging.getLogger("neo.web.org_connection_gate")

DENIED = ("This connection belongs to the whole organization. "
          "Only an administrator can change it. Nothing was changed.")
NOT_A_TAP = ("This connection belongs to the whole organization. An administrator "
             "has to change it on the Integrations page. Nothing was changed.")
NO_IDENTITY = "Neo can't tell who is signed in. Sign in again. Nothing was changed."


class Refused(Exception):
    """The signed-in person may not make this change. ``str()`` is safe to show."""


def is_administrator(request: Request, email: str | None) -> bool:
    """True for a super admin, by the role stored now.

    With multi-user mode off the allow-list is the whole roster and most
    people have no role row; they count as administrators. Somebody who HAS a
    row that says otherwise (the mode was on before, or they signed up with a
    password) is refused there too."""
    email = (email or "").strip().lower()
    try:
        from neo.core import workspace_guard  # noqa: WPS433
        store = request.app.state.store
        if not multi_user_enabled():
            row = getattr(store, "_base", store).get_user(email) if email else None
            if not (row or {}).get("role"):
                return True
        if not email:
            return False
        return bool(workspace_guard.requester_is_super_admin(email, store))
    except Exception:  # noqa: BLE001 - cannot establish the role: deny
        log.warning("org connection: role check failed for %s", email, exc_info=True)
        return False


def _mode(integration: Any) -> str:
    return (getattr(integration, "identity_mode", "") or "").strip().lower()


def is_org_row(integration: Any) -> bool:
    return _mode(integration) == "org"


def org_principal() -> str | None:
    """Whose name the organization's own files resolve under."""
    from neo.core import connections  # noqa: WPS433
    return connections.AUTOMATION_PRINCIPAL() or None


def acting_identity(request: Request, integration: Any,
                    user: dict[str, Any] | None) -> str | None:
    """The namespace a connection change must act on, or ``Refused``."""
    user = user or {}
    email = (user.get("email") or "").strip().lower()
    if not email and multi_user_enabled():
        # A blank name resolves to the organization's files further down.
        raise Refused(NO_IDENTITY)
    shared = is_org_row(integration)
    if not shared and _mode(integration) == "split":
        from neo.core import connections  # noqa: WPS433
        shared = not email or connections.is_primary(email)
    if not shared:
        return email or None
    if not is_administrator(request, email):
        raise Refused(DENIED)
    if user.get("provider") == "turn-token":
        # An assistant's turn is not an administrator's tap.
        raise Refused(NOT_A_TAP)
    return org_principal() if is_org_row(integration) else (email or None)


def view_for(request: Request, integration: Any, email: str | None) -> tuple[str | None, bool]:
    """(namespace whose status to show, may this viewer change it)."""
    if not is_org_row(integration):
        return email, True
    if is_administrator(request, email):
        return org_principal(), True
    return email, False


def refused_page(name: str, reason: str = DENIED):
    from .oauth_finish_page import render_finish_page  # noqa: WPS433
    return render_finish_page(
        ok=False,
        title="Not allowed — Neo",
        heading=f"{name} is the organization's connection",
        body_html=f"<p>{html.escape(reason)}</p>"
                  "<p>Ask an administrator to connect it.</p>",
        back_href="/app",
        status_code=403,
    )
