"""A dashboard card rendered from an app's DATA, not from its HTML.

Why this surface exists: a card whose whole content is a number was being
served as a cross-origin iframe of the app's own page. That costs a frame-src
in the parent's CSP, an app host, and a browser willing to frame it — and
when any of those is missing the card is a white box with no explanation.
``dashboard.mode = "stat"`` renders it in Neo's own page instead.

What these tests pin:

* The payload is somebody's SCRIPT OUTPUT, so it is normalised into a closed
  shape at the boundary. A record is attacker-controlled input; a stored
  value never becomes a field the page didn't ask for.
* A feed that has not reported is PENDING, never zero. A card that shows $0
  for an unread source is stating a fact nobody established.
* Access is re-asked against the live record, like every other app surface:
  not visible to you, not readable by you, and the answer is 404 rather than
  a 403 that confirms the app exists.
"""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from starlette.testclient import TestClient  # noqa: E402

from neo.web.app import create_app  # noqa: E402
from neo.web.routes.app_ui import normalise_stat  # noqa: E402

OWNER = "blair@example.com"
STRANGER = "mallory@example.com"
ECHO_HOST = "echo.test"
APP = "spend_card"

SPEC = {"slug": APP, "display_name": "Spend", "kind": "app",
        "identity_mode": "org", "category": "Finance",
        "dashboard": {"mode": "stat", "subtitle": "Month to date"}}

# The real shape a scheduled puller writes: one entry per contributing feed,
# so a 15-minute API pull and a monthly one can share a card.
PAYLOAD = {
    "period": {"label": "October 2026"},
    "currency": "USD",
    "sources": {
        "org_api": {"label": "Org API", "detail": "47 line items",
                    "amount": 4575.25, "as_of": "2026-10-13T19:57:54Z"},
        "seats": {"label": "Claude seats", "amount": None},
    },
}


def _seed_user(org_apps, email: str) -> None:
    conn = sqlite3.connect(org_apps._db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO users (id, email, name, provider, role,"
        " is_primary, created_at) VALUES (?,?,?,?,?,?,?)",
        (email, email, email, "test", "member", 0, int(time.time())))
    conn.commit()
    conn.close()


@pytest.fixture()
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "statcard.db"))
    monkeypatch.setenv("VULCAN_PUBLIC_URL", f"https://{ECHO_HOST}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-for-stat-card")

    from neo.domain import org_apps
    importlib.reload(org_apps)
    from neo.domain import app_ui as app_ui_mod
    importlib.reload(app_ui_mod)
    import neo.web.routes.app_ui as ui_routes
    importlib.reload(ui_routes)

    for email in (OWNER, STRANGER):
        _seed_user(org_apps, email)
    org_apps.add_app(dict(SPEC), created_by=OWNER)
    app_ui_mod.data_put(APP, "card", json.dumps(PAYLOAD),
                        scope="user", viewer=OWNER)

    who = {"email": OWNER}
    monkeypatch.setattr(ui_routes, "_user_from_session",
                        lambda req: dict(who) if who.get("email") else None)
    client = TestClient(create_app(), base_url=f"https://{ECHO_HOST}")

    def as_user(email):
        who["email"] = email
        return client

    return type("Api", (), {"as_user": staticmethod(as_user), "client": client,
                            "apps": org_apps, "ui": app_ui_mod})


# --- the route -------------------------------------------------------------


def test_the_card_reads_the_viewers_own_data(api):
    r = api.as_user(OWNER).get(f"https://{ECHO_HOST}/api/apps/{APP}/card")
    assert r.status_code == 200
    body = r.json()
    assert body["value"] == "$4,575.25"
    assert body["label"] == "October 2026"
    assert body["empty"] is False
    assert [row["label"] for row in body["rows"]] == ["Org API", "Claude seats"]


def test_a_stranger_is_told_nothing_about_a_private_card(api):
    r = api.as_user(STRANGER).get(f"https://{ECHO_HOST}/api/apps/{APP}/card")
    # 404, not 403: whether an app you may not see EXISTS is not disclosed.
    assert r.status_code == 404
    assert "4,575" not in r.text


def test_signed_out_gets_nothing(api):
    r = api.as_user("").get(f"https://{ECHO_HOST}/api/apps/{APP}/card")
    assert r.status_code == 401


def test_a_card_with_no_data_yet_renders_as_empty_not_as_an_error(api):
    api.apps.add_app({**SPEC, "slug": "fresh_card", "display_name": "Fresh"},
                     created_by=OWNER)
    r = api.as_user(OWNER).get(f"https://{ECHO_HOST}/api/apps/fresh_card/card")
    assert r.status_code == 200
    assert r.json()["empty"] is True


def test_one_viewers_figure_is_not_served_to_another(api):
    """scope=user data is per person; sharing the APP doesn't share the row."""
    api.apps.share_app(APP, STRANGER, actor=OWNER)
    r = api.as_user(STRANGER).get(f"https://{ECHO_HOST}/api/apps/{APP}/card")
    assert r.status_code == 200
    assert r.json()["empty"] is True
    assert "4,575" not in r.text


# --- the normaliser: a stored payload is input, not code --------------------


@pytest.mark.parametrize("raw", ["not json", "", None, [1, 2, 3], 7, {"x": 1}])
def test_junk_renders_as_an_empty_card_rather_than_breaking_home(raw):
    card = normalise_stat(raw)
    assert set(card) == {"value", "label", "rows", "as_of", "note", "chart",
                         "empty"}
    assert card["rows"] == []


def test_only_known_fields_survive():
    card = normalise_stat({"value": 1, "evil": "<script>", "onclick": "x",
                           "sources": {"a": {"amount": 1, "evil": "y"}}})
    assert "evil" not in card and "onclick" not in card
    assert set(card["rows"][0]) == {"id", "label", "detail", "value",
                                    "as_of", "pending"}


def test_a_source_that_has_not_reported_is_pending_not_zero():
    card = normalise_stat({"currency": "USD",
                           "sources": {"seats": {"label": "Seats",
                                                 "amount": None}}})
    row = card["rows"][0]
    assert row["pending"] is True and row["value"] is None
    # and it contributes nothing to the headline rather than dragging it to 0
    assert card["value"] is None


def test_the_headline_is_the_sum_of_the_sources_when_not_stated():
    card = normalise_stat({"currency": "USD",
                           "sources": {"a": {"amount": 1.5},
                                       "b": {"amount": 2.25}}})
    assert card["value"] == "$3.75"


def test_an_explicit_total_wins_over_the_sum():
    card = normalise_stat({"value": 10, "currency": "USD",
                           "sources": {"a": {"amount": 1}}})
    assert card["value"] == "$10.00"


def test_a_countable_card_is_not_dressed_up_as_money():
    assert normalise_stat({"value": 18})["value"] == "18"
    assert normalise_stat({"value": 18, "currency": "EUR"})["value"] == "18.00 EUR"


def test_rows_and_text_are_capped_so_one_record_cannot_own_the_grid():
    card = normalise_stat({"label": "y" * 500,
                           "sources": {str(i): {"amount": i} for i in range(50)}})
    assert len(card["rows"]) == 8
    assert len(card["label"]) == 120


def test_as_of_accepts_both_clocks_a_script_might_use():
    """ISO from a Python script, epoch seconds from a JS one — and a bare
    year string is not quietly read as 2026 seconds past 1970."""
    assert normalise_stat({"value": 1, "as_of": 1760385474})["as_of"] == 1760385474
    iso = normalise_stat({"value": 1, "as_of": "2026-10-13T19:57:54Z"})["as_of"]
    assert iso == pytest.approx(1791921474, abs=1)
    assert normalise_stat({"value": 1, "as_of": "nonsense"})["as_of"] is None


def test_the_card_stamp_is_the_freshest_source(api):
    card = normalise_stat({"currency": "USD", "sources": {
        "a": {"amount": 1, "as_of": 1000}, "b": {"amount": 2, "as_of": 2000}}})
    assert card["as_of"] == 2000


# --- the record field itself ------------------------------------------------


def test_stat_is_a_real_mode_and_data_key_is_validated(api):
    assert api.apps.validate_spec({**SPEC, "slug": "ok_card"}) == []
    bad = api.apps.validate_spec({**SPEC, "slug": "bad_card",
                                  "dashboard": {"mode": "stat",
                                                "data_key": "a/b"}})
    assert any("data_key" in e for e in bad)
    assert any("mode" in e for e in api.apps.validate_spec(
        {**SPEC, "slug": "bad2", "dashboard": {"mode": "hologram"}}))


# --- the chart: a stacked daily series is script output too ------------------


def _chart_payload(**over):
    base = {
        "value": 1, "currency": "USD",
        "chart": {"kind": "stacked_area", "unit": "USD",
                  "days": ["2026-10-01", "2026-10-02", "2026-10-03"],
                  "series": [{"name": "Fable 5", "values": [1.5, 2.0, 0.5]},
                             {"name": "Opus 5", "values": [0.5, 1.0, 1.0]}]},
    }
    base["chart"].update(over)
    return base


def test_a_wellformed_chart_survives_in_the_closed_shape():
    ch = normalise_stat(_chart_payload())["chart"]
    assert set(ch) == {"unit", "days", "series"}
    assert ch["days"] == ["2026-10-01", "2026-10-02", "2026-10-03"]
    assert [s["name"] for s in ch["series"]] == ["Fable 5", "Opus 5"]
    assert all(set(s) == {"name", "values"} for s in ch["series"])


def test_chart_values_are_clamped_and_padded_to_the_day_count():
    """A negative band would invert the stack and a short series would skew
    it, so junk values clamp to zero and short series pad with zeros."""
    ch = normalise_stat(_chart_payload(series=[
        {"name": "a", "values": [1, -5, "junk"]},
        {"name": "b", "values": [2]},
        {"name": "c", "values": [0, 0, 9]},
    ]))["chart"]
    assert ch["series"][0]["values"] == [1.0, 0.0, 0.0]
    assert ch["series"][1]["values"] == [2.0, 0.0, 0.0]


def test_chart_is_capped_so_one_record_cannot_own_the_card():
    ch = normalise_stat(_chart_payload(
        days=[f"2026-{m:02d}-{d:02d}" for m in (1, 2, 3) for d in range(1, 29)],
        series=[{"name": f"s{i}" * 40, "values": [1] * 84} for i in range(12)],
    ))["chart"]
    assert len(ch["days"]) == 62
    # one band per categorical slot the UI defines, never a shared ink
    assert len(ch["series"]) == 5
    assert all(len(s["values"]) == 62 for s in ch["series"])
    assert all(len(s["name"]) <= 40 for s in ch["series"])


@pytest.mark.parametrize("chart", [
    "not a dict", {"days": "x", "series": []}, {"days": ["2026-10-01"] * 2},
    {"days": ["2026-10-01"], "series": [{"name": "a", "values": [1]}]},  # 1 pt
    {"days": ["2026-10-01", "2026-10-02"],
     "series": [{"name": "a", "values": [0, 0]}]},  # all-zero: nothing to draw
])
def test_a_chart_that_cannot_draw_is_dropped_not_rendered(chart):
    assert normalise_stat({"value": 1, "chart": chart})["chart"] is None


def test_a_card_without_a_chart_still_says_so_explicitly():
    assert normalise_stat({"value": 1})["chart"] is None


def test_chart_trims_trailing_unreported_days():
    """The day in progress has no bucket yet; padding it to 0 would draw a
    cliff to the floor. Trailing empties are dropped, interior ones kept."""
    out = normalise_stat({
        "chart": {
            "unit": "USD",
            "days": ["10-10", "10-11", "10-12", "10-13", "10-14"],
            "series": [{"name": "Opus", "values": [4.0, 0.0, 7.0]}],
        }
    })
    chart = out["chart"]
    assert chart["days"] == ["10-10", "10-11", "10-12"]
    assert chart["series"][0]["values"] == [4.0, 0.0, 7.0]


def test_chart_dropped_when_trimming_leaves_one_point():
    assert normalise_stat({
        "chart": {
            "days": ["10-13", "10-14", "10-15"],
            "series": [{"name": "Opus", "values": [4.0, 0.0, 0.0]}],
        }
    })["chart"] is None


# --- a card over a number the ORG shares -------------------------------------
#
# The card record and the thing that fills it are two records: the producer
# carries the script and the schedule.writes that says where its result lands.
# The read used to hardcode scope="user", so a card over an org-wide figure
# (the Anthropic bill) was empty for everyone except the one viewer the
# producer was pinned to — and sharing the record could not fix it.


PRODUCER = {"slug": "spend_puller", "display_name": "Spend puller",
            "kind": "app", "identity_mode": "org", "category": "Finance",
            "schedule": {"every": "15m",
                         "writes": {"app": APP, "key": "card",
                                    "scope": "shared"}}}


def _with_shared_producer(api):
    api.apps.add_app(dict(PRODUCER), created_by=OWNER)
    api.ui.data_put(APP, "card", json.dumps(PAYLOAD), scope="shared",
                    viewer=OWNER)
    api.apps.share_app(APP, STRANGER, actor=OWNER)


def test_a_shared_scope_card_shows_everyone_who_may_see_it_the_same_figure(api):
    _with_shared_producer(api)
    body = api.as_user(STRANGER).get(
        f"https://{ECHO_HOST}/api/apps/{APP}/card").json()
    assert body["empty"] is False
    assert body["value"] == "$4,575.25"
    assert body["scope"] == "shared"


def test_sharing_still_gates_a_shared_scope_card(api):
    """'shared' is the storage scope, not an access grant: the record's own
    visibility is still what decides who may read it."""
    api.apps.add_app(dict(PRODUCER), created_by=OWNER)
    api.ui.data_put(APP, "card", json.dumps(PAYLOAD), scope="shared",
                    viewer=OWNER)
    r = api.as_user(STRANGER).get(f"https://{ECHO_HOST}/api/apps/{APP}/card")
    assert r.status_code == 404
    assert "4,575" not in r.text


def test_a_user_scope_card_stays_per_person_even_with_a_pinned_producer(api):
    """The producer may name the viewer it writes AS; the card must still read
    as the person LOOKING, or one teammate's row would be served to another."""
    api.apps.add_app({**PRODUCER, "schedule": {
        "every": "15m",
        "writes": {"app": APP, "key": "card", "scope": "user",
                   "viewer": OWNER}}}, created_by=OWNER)
    api.apps.share_app(APP, STRANGER, actor=OWNER)
    body = api.as_user(STRANGER).get(
        f"https://{ECHO_HOST}/api/apps/{APP}/card").json()
    assert body["empty"] is True and body["scope"] == "user"
    assert api.as_user(OWNER).get(
        f"https://{ECHO_HOST}/api/apps/{APP}/card").json()["value"] == "$4,575.25"


def test_a_card_with_no_producer_reads_the_viewers_own_scope(api):
    body = api.as_user(OWNER).get(
        f"https://{ECHO_HOST}/api/apps/{APP}/card").json()
    assert body["scope"] == "user" and body["value"] == "$4,575.25"


def test_card_feed_names_the_record_that_fills_the_card(api):
    _with_shared_producer(api)
    feed = api.apps.card_feed(APP)
    assert feed == {"slug": "spend_puller", "key": "card", "scope": "shared",
                    "viewer": None}
    assert api.apps.card_feed("spend_puller") is None


def test_refresh_runs_the_producer_not_the_scriptless_card(api):
    """Refresh used to run the card's own slug, which has no script, so the
    button under the number could never move it."""
    import neo.web.routes.apps_run as apps_run
    importlib.reload(apps_run)
    _with_shared_producer(api)
    assert apps_run._producer_for(APP) == "spend_puller"
    # a record that runs itself is untouched, and so is an unknown slug
    assert apps_run._producer_for("spend_puller") == "spend_puller"
    assert apps_run._producer_for("no_such_app") == "no_such_app"


# --- anyone can name any card in `schedule.writes`; only its managers fill it ---


def _tick(monkeypatch, result):
    from types import SimpleNamespace

    from neo.domain import app_runner
    from neo.web import automations
    monkeypatch.setattr(automations, "_setup_env", lambda: None)
    monkeypatch.setattr(app_runner, "run", lambda *a, **k: SimpleNamespace(
        ok=True, result=result, error=None))
    assert automations._run_app_automations() == 0


def _filler(api, by, **writes):
    api.apps.add_app({**PRODUCER, "slug": "a_first", "schedule": {
        "every": "hourly", "writes": {"app": APP, "key": "card", **writes}}}, created_by=by)


@pytest.mark.parametrize("viewer", [OWNER, " Blair@Example.com "])
@pytest.mark.parametrize("scope", [{}, {"scope": "user"}])
def test_a_member_cannot_change_what_a_card_shows_someone_else(api, monkeypatch, viewer, scope):
    before = json.dumps(PAYLOAD)
    api.ui.data_put(APP, "card", before, viewer=OWNER)
    api.apps.share_app(APP, STRANGER, actor=OWNER)
    _filler(api, STRANGER, viewer=viewer, **scope)
    _tick(monkeypatch, {"currency": "XXX"})
    assert api.ui.data_get(APP, "card", viewer=OWNER) == before


def test_a_member_still_fills_their_own_row_and_a_manager_anyones(api, monkeypatch):
    api.apps.share_app(APP, STRANGER, actor=OWNER)
    _filler(api, STRANGER, viewer=STRANGER.upper())
    _tick(monkeypatch, {"currency": "EUR"})
    assert json.loads(api.ui.data_get(APP, "card", viewer=STRANGER))["currency"] == "EUR"
    api.apps.remove_app("a_first", actor=STRANGER)
    _filler(api, OWNER, viewer=STRANGER)
    _tick(monkeypatch, {"currency": "GBP"})
    assert json.loads(api.ui.data_get(APP, "card", viewer=STRANGER))["currency"] == "GBP"


def test_a_strangers_record_does_not_become_the_cards_producer(api):
    _with_shared_producer(api)
    _filler(api, STRANGER, scope="user")         # sorts before spend_puller
    assert api.apps.card_feed(APP)["slug"] == "spend_puller"
    from neo.web.routes import apps_run
    assert apps_run._producer_for(APP) == "spend_puller"
    api.apps.remove_app("spend_puller", actor=OWNER)
    assert api.apps.card_feed(APP) is None
    assert apps_run._producer_for(APP) == APP
