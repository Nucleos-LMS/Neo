"""Method ladder — the app knows SEVERAL ways in, ranked, each with a status.

WHY THIS MODULE EXISTS (after a non-admin hit a dead
Salesforce ``Connect`` button): ``Integration.kind`` is a SCALAR, so one
registry row can only ever describe ONE way into a service. A second way in
therefore had to be a second ROW — which read as duplicate cards, which got
papered over by folding pairs onto one catalog app, which then had to hide
one of them. The method that got hidden was the one that needed no admin.

So method stops being a row and becomes a PROPERTY of the app:

    app  ->  methods: [Method, Method, ...]   ranked, each with its own status

and a method gets a FOURTH status the row never had — ``unavailable``,
carrying *why* and *who can fix it*. That single state is what turns a dead
button into a visible fork: "the API needs your admin; meanwhile Neo will
sign you in through the browser, and it will switch over by itself when the
admin gets there."

Nothing here reads or writes a credential. It consumes the status rows
``integrations_registry.list_groups`` already computed for this viewer and
returns plain dicts, so it is pure and testable without a creds dir.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Iterable

# Strongest first. The ladder is walked in this order and the first method
# that is connected-or-available is the one Neo uses; the rest stay visible
# with their reason so the user learns there is a better way in later.
METHOD_RANK: dict[str, int] = {
    "oauth": 0,
    "service_account": 1,
    "api_key": 2,
    "browser": 3,
}

_KIND_TO_METHOD: dict[str, str] = {
    "oauth": "oauth",
    "api_key": "api_key",
    "browser_session": "browser",
    "service_account": "service_account",
}

# Plain-language method names. The user never sees "browser_session".
_METHOD_LABEL: dict[str, str] = {
    "oauth": "{app} API",
    "service_account": "{app} service account",
    "api_key": "API key",
    "browser": "Browser sign-in",
}

_METHOD_DETAIL: dict[str, str] = {
    "oauth": "The official connection. Neo signs in with {app} and keeps a "
             "refreshable token.",
    "service_account": "A workspace-level account Neo uses on the org's behalf.",
    "api_key": "You paste a key from {app}. No sign-in window.",
    "browser": "You sign in to {app} the normal way. Neo keeps the session.",
}

# Statuses a METHOD can be in. "available" means a user could start it right
# now; "unavailable" means something outside this user's reach is missing.
METHOD_STATUSES = ("connected", "expired", "available", "unavailable")

# Statuses an APP can be in, derived from its ladder.
APP_STATUSES = ("connected", "expired", "ready", "needs_setup", "unavailable")


@dataclass(frozen=True)
class Method:
    """One way into an app, for one viewer."""

    type: str                 # oauth | service_account | api_key | browser
    slug: str                 # connection slug that implements it
    label: str                # "Salesforce API"
    detail: str               # one plain sentence
    status: str               # connected | expired | available | unavailable
    rank: int
    reason: str | None = None        # why it is unavailable, in the user's words
    who_can_fix: str | None = None   # you | super_admin | nobody
    start_route: str | None = None   # where the flow begins
    account: str | None = None       # identity on a connected method
    runtime: str | None = None       # browser methods: where it can run
    # api_key methods only: where the user goes to GET the key. Without
    # these the key screen is a bare box that assumes the person already
    # knows where the vendor hides it — the paste-a-key equivalent of a
    # dead button.
    key_help: str | None = None
    key_url: str | None = None
    # The app runs at the person's own address: ask for it beside the key.
    needs_address: bool = False
    address: str | None = None
    key_for: str | None = None      # sent back with the key (integrations_registry._key_for)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Browser floor — every app with a drivable sign-in page has a browser method
# ---------------------------------------------------------------------------


def browser_platforms() -> dict[str, str]:
    """``app_id -> platform key`` for every drivable sign-in Neo knows.

    The platform table (static rows + runtime app records) already carries
    ``login_url``/``warm_url``, which is everything a streamed sign-in needs.
    Deriving the browser method from THAT table rather than from a shipped
    registry row is what makes the floor free: declaring a login_url is data,
    and the method exists the moment the data does — no second row, no deploy.
    """
    out: dict[str, str] = {}
    try:
        from neo.domain import social_browser  # noqa: WPS433
        from . import app_catalog  # noqa: WPS433
    except Exception:  # noqa: BLE001 — no platforms visible = no floor
        return out
    for platform in list(social_browser.PLATFORMS):
        # A platform's app is whichever catalog app its browser slug folds
        # onto; unmapped platforms stand alone under their own key.
        app_id = app_catalog.SLUG_TO_APP.get(
            f"{platform}_browser",
            app_catalog.SLUG_TO_APP.get(platform, platform),
        )
        out.setdefault(app_id, platform)
    return out


# ---------------------------------------------------------------------------
# Ladder
# ---------------------------------------------------------------------------


def _app_name(app_id: str, rows: Iterable[dict[str, Any]]) -> str:
    try:
        from . import app_catalog  # noqa: WPS433
        app = app_catalog.APPS.get(app_id)
        if app:
            return app.name
    except Exception:  # noqa: BLE001
        pass
    for row in rows:
        name = (row.get("display_name") or "").strip()
        if name:
            return name
    return app_id


def _method_from_row(row: dict[str, Any], app_name: str) -> Method | None:
    kind = str(row.get("kind") or "")
    mtype = _KIND_TO_METHOD.get(kind)
    if mtype is None:
        return None
    row_status = str(row.get("status") or "disconnected")
    reason: str | None = None
    who: str | None = None

    if row_status == "connected":
        status = "connected"
    elif row_status == "expired":
        status = "expired"
    elif mtype in ("oauth", "service_account") and not row.get("oauth_client_configured", True):
        # THE DEAD BUTTON, named. An OAuth row whose org client config was
        # never provisioned cannot start a flow — the route 503s into an
        # admin-only page. Before this state existed the row said
        # "disconnected" and rendered a live Connect, which only led people
        # into a dead end.
        status = "unavailable"
        reason = row.get("blocked_reason") or (
            f"Needs a connected app set up for {app_name} in your "
            "workspace. That hasn't been done yet."
        )
        who = row.get("who_can_fix") or "super_admin"
    elif mtype != "api_key" and not row.get("start_route"):
        # STARTABLE, or it isn't a method this person has. A row with no start
        # route has nothing for a Connect button to do — a workspace service
        # account is provisioned by an admin, not signed into from here — and
        # offering it anyway recreates the dead button in a new costume.
        # (api_key is the exception: its "route" is the key field itself.)
        status = "unavailable"
        reason = (f"{app_name} is set up at the workspace level, not from "
                  "here.")
        who = "super_admin"
    else:
        status = "available"

    label = _METHOD_LABEL[mtype].format(app=app_name)
    detail = _METHOD_DETAIL[mtype].format(app=app_name)
    return Method(
        type=mtype,
        slug=str(row.get("slug") or ""),
        label=label,
        detail=detail,
        status=status,
        rank=METHOD_RANK[mtype],
        reason=reason,
        who_can_fix=who,
        start_route=row.get("start_route") or None,
        account=row.get("identity") or None,
        key_help=(row.get("key_help") or None) if mtype == "api_key" else None,
        key_url=(row.get("key_url") or None) if mtype == "api_key" else None,
        needs_address=bool(row.get("needs_address")) and mtype == "api_key",
        address=(row.get("address") or None) if mtype == "api_key" else None,
        key_for=(row.get("key_for") or None) if mtype == "api_key" else None,
    )


def methods_for(
    app_id: str,
    rows: Iterable[dict[str, Any]],
    *,
    floor: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Build the ranked ladder for one app from its connection rows.

    ``rows`` are ``integrations_registry.status_for`` payloads already scoped
    to the viewer. ``floor`` overrides the browser-platform map (tests).
    """
    rows = list(rows)
    app_name = _app_name(app_id, rows)
    methods: list[Method] = []
    for row in rows:
        m = _method_from_row(row, app_name)
        if m is not None:
            methods.append(m)

    # Browser floor: a drivable sign-in page is the whole requirement, so
    # wherever one exists the browser method exists too.
    platform = (browser_platforms() if floor is None else floor).get(app_id)
    existing = next((m for m in methods if m.type == "browser"), None)
    if existing is not None and not existing.start_route and platform:
        # A browser ROW that never declared where it starts would have been
        # marked unavailable above and then blocked the floor from supplying
        # a working one — the dead button again. Backfill the route instead
        # of adding a second browser method next to the broken one.
        methods[methods.index(existing)] = Method(
            **{**existing.as_dict(),
               "start_route": f"/browser-session/{platform}",
               "status": ("available" if existing.status == "unavailable"
                          else existing.status),
               "reason": (None if existing.status == "unavailable"
                          else existing.reason),
               "who_can_fix": (None if existing.status == "unavailable"
                               else existing.who_can_fix)},
        )
    elif existing is None:
        if platform:
            methods.append(Method(
                type="browser",
                slug=f"{platform}_browser",
                label=_METHOD_LABEL["browser"].format(app=app_name),
                detail=_METHOD_DETAIL["browser"].format(app=app_name),
                status="available",
                rank=METHOD_RANK["browser"],
                start_route=f"/browser-session/{platform}",
            ))

    # RANK order, not status order. The ladder is a narrative — "the best way
    # in is blocked by your admin, so Neo is using this one instead" — and
    # that only reads right if the strongest method stays at the top even
    # when it is the blocked one. A live connection is the one exception: it
    # floats, because what you already have is the first thing to say.
    def _key(m: Method) -> tuple[int, int]:
        live = 0 if m.status in ("connected", "expired") else 1
        return (live, m.rank)

    methods.sort(key=_key)
    return [m.as_dict() for m in methods]


def choose(methods: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    """The method Neo will actually use: strongest live one, else strongest
    startable one. ``None`` when every way in is blocked."""
    ms = list(methods)
    for want in ("connected", "expired", "available"):
        band = [m for m in ms if m.get("status") == want]
        if band:
            return sorted(band, key=lambda m: m.get("rank", 99))[0]
    return None


def app_status(methods: Iterable[dict[str, Any]]) -> str:
    """One plain word for the whole app, derived from its best method."""
    ms = list(methods)
    if not ms:
        return "unavailable"
    states = {m.get("status") for m in ms}
    if "connected" in states:
        return "connected"
    if "expired" in states:
        return "expired"
    if "available" in states:
        return "ready"
    # Everything blocked. "needs_setup" when a human could unblock it.
    if any(m.get("who_can_fix") for m in ms):
        return "needs_setup"
    return "unavailable"


STATUS_LABEL: dict[str, str] = {
    "connected": "Connected",
    "expired": "Needs auth",
    "ready": "Ready to connect",
    "needs_setup": "Needs admin",
    "unavailable": "Not available",
}


def ladder_for(app_id: str, rows: Iterable[dict[str, Any]],
               *, floor: dict[str, str] | None = None) -> dict[str, Any]:
    """Everything the Connect wizard needs for one app, in one dict."""
    methods = methods_for(app_id, rows, floor=floor)
    chosen = choose(methods)
    status = app_status(methods)
    return {
        "app_id": app_id,
        "methods": methods,
        "chosen": chosen,
        "status": status,
        "status_label": STATUS_LABEL.get(status, status),
        # Who the user should go to when nothing is startable. Named here so
        # the "no way in" screen can offer a real request instead of a
        # shrug — see screen 10 of the prototype.
        "blocked_by": (
            None if status not in ("needs_setup", "unavailable")
            else next((m.get("who_can_fix") for m in methods
                       if m.get("who_can_fix")), None)
        ),
    }


def attach(catalog: dict[str, Any]) -> dict[str, Any]:
    """Fold a ladder onto every app in a ``app_catalog.catalog_payload``.

    Mutates and returns the same dict: ``apps[].methods / chosen / status``
    and the same for ``available[]`` (which has no rows, so its ladder is
    whatever floor exists plus nothing).
    """
    floor = browser_platforms()
    for app in catalog.get("apps") or []:
        app.update(ladder_for(str(app.get("id") or ""),
                              app.get("connections") or [], floor=floor))
    for app in catalog.get("available") or []:
        app.update(ladder_for(str(app.get("id") or ""), [], floor=floor))
    return catalog
