"""A card that refreshes itself is a RECORD, not a commit.

the super admin, on being handed a selfmod approval card for a dashboard
tile: *"that just means that the dashboard feature isnt working correctly to
contain code, which should live as a type of app in db and runtime env and
not effect git working tree for platform, these need to be heavily
separated."*

The first cut of the Anthropic spend card put that one org's credential path,
API and JSON shape — 157 lines — into the web app's automations module. The record
already held the script and the sandbox already ran it; only the cadence and
somewhere for the result to land were missing, and neither is a property of
any particular app. These tests pin the generic halves so the next card needs
no commit at all.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.domain import org_apps  # noqa: E402
from neo.web import automations  # noqa: E402


# --- the cadence is a closed vocabulary ------------------------------------

def test_a_known_cadence_is_accepted():
    assert org_apps._schedule_problem({"every": "15m"}) is None
    assert org_apps._schedule_problem({"every": "monthly"}) is None


def test_a_typo_in_the_cadence_is_refused_at_write_time():
    # Free text here would store fine and then never be due — a card that
    # silently stops refreshing is worse than one that refuses to be saved.
    problem = org_apps._schedule_problem({"every": "fortnightly"})
    assert problem and "every" in problem


@pytest.mark.parametrize("bad", [
    "hourly",                                   # not an object
    {"every": "hourly", "writes": "card"},      # writes must be an object
    {"every": "hourly", "writes": {"app": "x"}},            # no key
    {"every": "hourly", "writes": {"key": "mtd"}},          # no app
    {"every": "hourly", "writes": {"app": "x", "key": "k", "scope": "world"}},
])
def test_a_malformed_schedule_is_refused(bad):
    assert org_apps._schedule_problem(bad) is not None


def test_schedule_is_storable_on_every_kind():
    # A cadence says when the record's own script runs; it is not a property
    # of how the record authenticates, so it must not be kind-gated.
    assert "schedule" in org_apps.ALLOWED_FIELDS
    for kind, fields in org_apps._FIELDS_BY_KIND.items():
        assert "schedule" not in fields, kind


# --- due-ness reads real run history ---------------------------------------

def _spec(slug, every="hourly"):
    return {"slug": slug, "schedule": {"every": every}}


def test_an_app_that_never_ran_is_due_now():
    with mock.patch.object(org_apps, "list_specs", return_value=[_spec("a")]), \
         mock.patch("neo.domain.app_automations.recent_runs", return_value=[]):
        assert [s["slug"] for s, _ in automations._due_apps(1_000_000)] == ["a"]


def test_an_app_that_just_ran_is_not_due():
    with mock.patch.object(org_apps, "list_specs", return_value=[_spec("a")]), \
         mock.patch("neo.domain.app_automations.recent_runs",
                    return_value=[{"started_at": 1_000_000 - 60}]):
        assert automations._due_apps(1_000_000) == []


def test_due_again_once_the_period_has_elapsed():
    with mock.patch.object(org_apps, "list_specs", return_value=[_spec("a")]), \
         mock.patch("neo.domain.app_automations.recent_runs",
                    return_value=[{"started_at": 1_000_000 - 3601}]):
        assert len(automations._due_apps(1_000_000)) == 1


def test_a_record_without_a_schedule_is_never_picked_up():
    with mock.patch.object(org_apps, "list_specs",
                           return_value=[{"slug": "plain"},
                                         {"slug": "junk", "schedule": "hourly"}]), \
         mock.patch("neo.domain.app_automations.recent_runs", return_value=[]):
        assert automations._due_apps(1_000_000) == []


# --- the result lands in the card, without clobbering the other clock ------

class _Store:
    """Stands in for app_ui's data store."""

    def __init__(self, initial=None):
        self.value = initial

    def data_get(self, slug, key, *, scope, viewer):
        return self.value

    def data_put(self, slug, key, body, *, scope, viewer):
        self.value = body
        return {"ok": True}


WRITES = {"app": "card", "key": "mtd", "scope": "user", "viewer": "alex@example.com"}


def _merge(store, result):
    import neo.domain as domain_pkg
    with mock.patch.dict(sys.modules, {"neo.domain.app_ui": store}), \
            mock.patch.object(domain_pkg, "app_ui", store, create=True):
        return automations.merge_result_into_card(WRITES, "alex@example.com", result)


def test_a_fast_source_does_not_wipe_a_slow_one():
    # The whole reason this merges instead of replacing: a 15-minute API pull
    # and a monthly seat figure share one card, and a replacing write would
    # make each refresh silently delete the other's number.
    store = _Store(json.dumps({"sources": {"seats": {"amount": 120.0}}}))
    _merge(store, {"sources": {"api": {"amount": 4575.25}}})
    got = json.loads(store.value)
    assert sorted(got["sources"]) == ["api", "seats"]
    assert got["sources"]["seats"]["amount"] == 120.0


def test_a_source_refreshing_replaces_its_own_figure():
    store = _Store(json.dumps({"sources": {"api": {"amount": 1.0}}}))
    _merge(store, {"sources": {"api": {"amount": 2.0}}})
    assert json.loads(store.value)["sources"]["api"]["amount"] == 2.0


def test_non_source_fields_are_overwritten_wholesale():
    store = _Store(json.dumps({"period": {"label": "September 2026"}}))
    _merge(store, {"period": {"label": "October 2026"}})
    assert json.loads(store.value)["period"] == {"label": "October 2026"}


def test_a_script_returning_junk_leaves_the_card_alone():
    # A script is someone's data, not reviewed code. A bad return must not be
    # able to blank a dashboard tile.
    before = json.dumps({"sources": {"api": {"amount": 4575.25}}})
    store = _Store(before)
    note = _merge(store, "oops")
    assert store.value == before
    assert "not an object" in note


def test_an_unreadable_existing_value_is_not_fatal():
    store = _Store("{{{not json")
    _merge(store, {"sources": {"api": {"amount": 1.0}}})
    assert json.loads(store.value)["sources"]["api"]["amount"] == 1.0
