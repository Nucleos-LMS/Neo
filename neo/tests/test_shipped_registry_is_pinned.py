"""The shipped registry is PINNED — a new app must go to the runtime layer.

CLAUDE.md has said this in prose for a while:

    If you find yourself writing `Integration(slug=...)` inside
    `integrations_registry.py` for something only this org uses, stop and use
    the runtime layer.

Prose alone is easy to miss in review, so the rule gets teeth. This test pins the exact set of apps every deployment
of Neo ships with. Adding a row fails it, and the failure message is the
review conversation: *is this genuinely something every Neo ships, or is it
this org's app?* Almost always the answer is the latter, and the answer is a
runtime app record — no commit, no restart, no deploy.

Removing a row also fails, deliberately: deleting a shipped integration is a
breaking change for every deployment and should be a conscious edit here.

Legitimate reasons to change the list below:
  * a genuinely universal provider gains first-class support (a new auth
    MECHANISM, not a new app)
  * a provider is retired everywhere

Not a legitimate reason: "this org needs tool X". That is `org_apps.add_app`.
"""
from __future__ import annotations

import sys
from pathlib import Path


from neo.core import integrations_registry as registry  # noqa: E402

# The apps EVERY deployment of Neo ships with. Sorted, one per line, so a diff
# on this list is readable in review.
SHIPPED = {
    "airbnb_browser",
    "booking_browser",
    "clickup",
    "facebook_browser",
    "github",
    "google_admin",
    "google_drive_sa",
    "google_gmail_compose",
    # Universal MECHANISM, not an app: the row through which ANY user of ANY
    # deployment connects their OWN Google account (per-user namespace), as
    # opposed to the org-level Google slots around it. Deliberately not
    # named after any person or org — every deployment has people who are not the primary user.
    "google_personal",
    "google_primary",
    "google_youtube",
    "hotels_browser",
    "linkedin_browser",
    "ms_graph",
    "notion",
    "salesforce",
    "salesforce_browser",
    # "slack" and "readai" left on purpose: they are shipped app RECORDS now
    # (neo/domain/app_records/<slug>.json, seeded by neo.domain.app_seed).
    "x_browser",
}


def test_shipped_registry_matches_the_pin():
    # RETIRING rows are tolerated while they still exist and are not part of
    # the pin: once their credential has moved they are deleted outright.
    actual = {i.slug for i in registry.REGISTRY} - RETIRING

    added = sorted(actual - SHIPPED)
    removed = sorted(SHIPPED - actual)

    assert not added, (
        f"New row(s) in the shipped registry: {added}\n\n"
        "Is this genuinely an app EVERY deployment of Neo ships with, or is it "
        "one org's app? If it's one org's app it belongs in the runtime layer, "
        "which needs no commit, no restart and no deploy:\n\n"
        "    import org_apps\n"
        "    org_apps.add_app({...}, created_by='<requester email>')\n\n"
        "A row for one org's tool has slipped through review here before. "
        "If it really is universal, add the "
        "slug to SHIPPED in this file and say why in the commit message."
    )
    assert not removed, (
        f"Row(s) removed from the shipped registry: {removed}\n\n"
        "Deleting a shipped integration is a breaking change for every "
        "deployment. If that is intended, drop the slug from SHIPPED here."
    )


# Rows that name one human and are ON THE WAY OUT. They are still in SHIPPED because a
# LIVE credential points at each one and deleting a slug out from under a
# live token breaks every deployment holding one. What has changed
# is that they are no longer merely grandfathered: the account dimension
# removed the reason they existed, each row now declares where its credential
# goes (`superseded_by`), and tools/migrate_account.py moves it. Retiring one
# is now: migrate -> update its send_via / call-site references -> delete the
# row and its line here.
RETIRING = {
    "airbnb_devon_browser",
    "google_altpersonal",
}


def test_no_row_carries_an_org_specific_marker():
    """Cheap smell test on top of the pin: a shipped row should never name a
    single person or one org's account. The two in RETIRING predate this —
    they are exactly what the runtime layer exists to stop being added."""
    smells = ("_devon", "altpersonal", "exampleco", "alex")

    offenders = [
        i.slug for i in registry.REGISTRY
        if i.slug not in RETIRING
        and any(s in i.slug.lower() for s in smells)
    ]
    assert not offenders, (
        f"Shipped row(s) named after a person or one org: {offenders}. "
        "Per-person and per-org apps are runtime records, not shipped code."
    )


def test_retiring_rows_declare_their_way_out():
    """A per-person row is allowed to still exist ONLY while it carries the
    route off itself. Without this, "we'll delete it later" is a comment; with
    it, the row cannot sit here inert — the migration target is checked at
    import (registry._validate_deprecations) and named right here."""
    for slug in sorted(RETIRING):
        integ = registry.get_integration(slug)
        if integ is None:
            continue  # already retired: the row is gone, which is the goal
        assert integ.deprecated, (
            f"{slug} names one person and must carry a `deprecated` note "
            "saying what replaced it."
        )
        assert integ.superseded_by, (
            f"{slug} must declare superseded_by=(slug, account) so "
            "tools/migrate_account.py can move its credential."
        )


def test_no_new_row_names_a_person():
    """The forward-looking half: RETIRING may SHRINK, never grow. A new
    per-person row added to it would be the bill_spend mistake with extra
    steps."""
    assert RETIRING <= {"airbnb_devon_browser", "google_altpersonal"}, (
        "RETIRING grew. A new per-person integration is a runtime app "
        "record (org_apps.add_app), never a shipped row."
    )
