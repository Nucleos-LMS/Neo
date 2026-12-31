"""App catalog — the GENERIC layer over ``integrations_registry``.

The registry conflates two concepts this module separates (
"we need a proper framework for app catalog"):

  * an APP        — a product Neo can talk to. Generic, user-agnostic:
                    name, description, icon, whether multiple accounts are
                    supported. What a NEW user browses and adds from.
  * a CONNECTION  — one authorized account instance of an app (identity,
                    status, per-account notes). The registry's rows.

``SLUG_TO_APP`` maps each registry connection slug onto its catalog app —
e.g. the owner's four hand-rolled Google rows are all accounts of the ONE
"google" app. Registry slugs without a mapping become single-connection
apps derived from their own row, so a new registry entry is never invisible.

The personalized copy problem: the registry's ``note`` fields carry
the owner-specific operational notes. Those stay
PER-CONNECTION (shown inside the account row's expanded panel); the
catalog's ``description`` is the generic what-is-this copy every user sees.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from . import org_settings as _org_settings


@dataclass(frozen=True)
class App:
    id: str
    name: str
    description: str
    # Registry icon slug (matches the bundled /app/logos/*.svg names the UI
    # already resolves); falls back to a monogram client-side.
    icon: str
    multi_account: bool = False


APPS: dict[str, App] = {
    "google": App(
        id="google", name="Google",
        description="Drive files, Gmail, and Google Calendar.",
        icon="google", multi_account=True,
    ),
    # DELIBERATELY its own app, not an account under "google". The
    # /api/integrations generalization pass for non-primary viewers drops any
    # UNCONNECTED row whose app id it has already seen, so that the primary's
    # extra Google slots don't clutter a teammate's page. Folding the
    # per-user row into "google" would make it the deduped one — invisible to
    # exactly the people it exists for, and unconnectable. A separate id also
    # reads truer: "the owner's Google slots" and "your Google" are different things.
    "google_personal": App(
        id="google_personal", name="Google (your account)",
        description="Connect your own Google account so Neo works your "
                    "Gmail, Calendar, Drive and contacts as you.",
        icon="google",
    ),
    "youtube": App(
        id="youtube", name="YouTube",
        description="Channel uploads and community posts.",
        icon="youtube",
    ),
    "microsoft365": App(
        id="microsoft365", name="Microsoft 365",
        description="Outlook mail + calendar, Teams, SharePoint, and OneDrive.",
        icon="microsoft", multi_account=True,
    ),
    "clickup": App(
        id="clickup", name="ClickUp",
        description="Tasks, docs, and project tracking.",
        icon="clickup",
    ),
    # TWO WAYS IN, same as facebook/airbnb below: an org Connected App (oauth)
    # that needs admin setup nobody has done yet, and a browser-session
    # fallback that needs none. multi_account=True is what keeps BOTH rows
    # visible as accounts inside one card instead of one silently winning —
    # without it, teammates with no admin access saw only the dead-end oauth
    # row and no way to connect at all.
    "salesforce": App(
        id="salesforce", name="Salesforce",
        description="CRM records, opportunities, and reports.",
        icon="salesforce", multi_account=True,
    ),
    "notion": App(
        id="notion", name="Notion",
        description="Pages, databases, and team wikis.",
        icon="notion",
    ),
    "slack": App(
        id="slack", name="Slack",
        description="Channels, DMs, and workspace search.",
        icon="slack",
    ),
    "github": App(
        id="github", name="GitHub",
        description="Repositories, pull requests, and issues.",
        icon="github",
    ),
    # One card per SERVICE, with each way in as an account row inside it.
    # multi_account=True is what makes the card render its connections as rows
    # rather than collapsing to a single status — without it a two-method app
    # looks like one connection and the other method is unreachable.
    "facebook": App(
        id="facebook", name="Facebook",
        description="Pages, posts and Marketplace listings via a logged-in "
                    "browser session.",
        icon="facebook", multi_account=True,
    ),
    "airbnb": App(
        id="airbnb", name="Airbnb",
        description="Trips and reservations via a logged-in browser session. "
                    "Each person connects their own account.",
        icon="airbnb", multi_account=True,
    ),
}

# Account-pinned secondary Google identities are org settings, so they are
# resolved at lookup time (org_settings.SlugMap) rather than listed here.
_STATIC_SLUG_TO_APP: dict[str, str] = {
    "google_primary": "google",
    "google_gmail_compose": "google",
    "google_drive_sa": "google",
    "google_personal": "google_personal",
    "google_youtube": "youtube",
    "ms_graph": "microsoft365",
    "clickup": "clickup",
    "salesforce": "salesforce",
    "notion": "notion",
    "slack": "slack",
    "github": "github",
    # ONE APP, TWO WAYS IN. the owner: "I see duplicated org apps."
    # These pairs are the same service reached two ways — an API/OAuth
    # connection and a logged-in browser session — and rendered as two cards
    # they read as duplicates. Folding them makes the app the unit and the
    # method an account row inside it, which is what the catalog view is for.
    #
    # NOT folded, deliberately: booking_browser / hotels_browser are genuinely
    # DIFFERENT services (their *modules* are byte-identical clones, which is a
    # code problem, not a card problem), and google_youtube / google_admin are
    # distinct products with their own consent screens.
    "salesforce_browser": "salesforce",
    "facebook_browser": "facebook",
    "airbnb_browser": "airbnb",
}


def _add_record_apps(apps: dict[str, App], slug_map: dict[str, str]) -> None:
    """Add the cards that shipped app RECORDS describe.

    A record file (``neo/domain/app_records/<slug>.json``) may carry a
    ``catalog`` block: ``name``, ``description``, ``icon``, ``multi_account``,
    plus ``id`` when the card is not named after the slug, ``connections`` when
    it folds more slugs than its own, and ``after``: the card it follows in the
    browse list (last when absent). With an ``id`` and no ``name`` the app is
    one more way into a card that already exists. ``open_url`` and ``domain``
    (its own page, whose logo it shows) are read by the integrations route.
    The apps above are the ones not moved to a record yet; a record never
    replaces one of them."""
    from neo.domain import app_seed

    waiting: list[tuple[str, App]] = []
    for slug, entry in app_seed.seeds().items():
        cat = entry.get("catalog") or {}
        app_id = str(cat.get("id") or slug)
        if cat.get("name") or cat.get("id"):
            for conn in cat.get("connections") or [slug]:
                slug_map.setdefault(str(conn), app_id)
        if cat.get("name") and app_id not in apps:
            waiting.append((str(cat.get("after") or ""), App(
                id=app_id, name=str(cat["name"]),
                description=str(cat.get("description") or ""),
                icon=str(cat.get("icon") or slug),
                multi_account=bool(cat.get("multi_account")))))
    # A card may follow another record's card, whatever order the files load
    # in: place the ones whose neighbour is there, until none is left.
    order = dict(apps)
    while waiting:
        ready = next((w for w in waiting if w[0] in order), waiting[0])
        waiting.remove(ready)
        after, app = ready
        items = [kv for kv in order.items() if kv[0] != app.id]
        ids = [i for i, _ in items]
        at = ids.index(after) + 1 if after in ids else len(items)
        items.insert(at, (app.id, app))
        order = dict(items)
    apps.clear()
    apps.update(order)


_add_record_apps(APPS, _STATIC_SLUG_TO_APP)

# Person-specific browser rows (``airbnb_<who>_browser``, seeded as org rows)
# exist only because per-user credentials didn't work before R3; they fold
# under their app by shape (SlugMap browser_apps), never by name.
SLUG_TO_APP: dict[str, str] = _org_settings.SlugMap(
    _STATIC_SLUG_TO_APP, "google",
    browser_apps=("airbnb", "facebook", "salesforce"))


# The built-in apps used with real accounts before the first release. Every other
# built-in app says "Not yet tested" where a person adds it. Add an id only after
# somebody signed in with a real account and saw it work.
TRIED_WITH_REAL_ACCOUNTS = frozenset({
    "google", "google_personal", "microsoft365", "clickup", "notion", "slack", "github"})


def not_yet_tested(app_id: str) -> bool:
    """Whether this is an app that comes with Neo and that nobody has tried with
    a real account. A connection somebody added here is theirs to judge."""
    from neo.core import app_plugins, integrations_registry
    slugs = {i.slug for i in integrations_registry.REGISTRY} | set(app_plugins.shipped_slugs())
    built_in = set(APPS) | {SLUG_TO_APP.get(slug, slug) for slug in slugs}
    return app_id in built_in and app_id not in TRIED_WITH_REAL_ACCOUNTS


def catalog_payload(groups_payload: dict[str, Any]) -> dict[str, Any]:
    """Fold the registry's flat connection rows into apps-with-accounts.

    Returns {"apps": [...connected/known apps with their connection rows...],
             "available": [...catalog apps with zero connections...]}.
    Each app dict: {id, name, description, icon, multi_account,
                    connections: [registry rows], connected: int}.
    """
    rows: list[dict[str, Any]] = list(groups_payload.get("rows") or [])
    by_app: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for row in rows:
        slug = str(row.get("slug") or "")
        app_id = SLUG_TO_APP.get(slug, slug)
        app = APPS.get(app_id)
        if app_id not in by_app:
            by_app[app_id] = {
                "id": app_id,
                "name": app.name if app else str(row.get("display_name") or slug),
                "description": app.description if app else "",
                "icon": app.icon if app else str(row.get("icon") or ""),
                "multi_account": bool(app.multi_account) if app else False,
                "not_yet_tested": not_yet_tested(app_id),
                "connections": [],
                "connected": 0,
            }
            order.append(app_id)
        by_app[app_id]["connections"].append(row)
        if row.get("status") == "connected":
            by_app[app_id]["connected"] += 1

    available = [
        {
            "id": a.id, "name": a.name, "description": a.description,
            "icon": a.icon, "multi_account": a.multi_account,
            "not_yet_tested": not_yet_tested(a.id),
        }
        for a in APPS.values()
        if a.id not in by_app
    ]
    return {"apps": [by_app[i] for i in order], "available": available}
