"""Create bot (POST /api/bots) and the chat wizard (POST /api/bots/draft).

Reuses the hermetic fixtures from test_bots_api: throwaway SQLite, fake
OAuth, stubbed evals and turn poster. The wizard's model call is replaced,
so no model ever runs.
"""
from __future__ import annotations

import pytest

from neo.domain import bots as B
from neo.domain import bots_wizard as W
from neo.web.tests.test_bots_api import (  # noqa: F401 — fixtures
    ALEX, JSON, OTHER, _flag, _login, _store, app, client, evals, posted)

NEW = {
    "name": "Competitor Watch",
    "job": "Track what our three main competitors ship and summarize it weekly.",
    "persona": "A sharp analyst.",
    "rules": ["Cite a source link for every claim."],
    "weekly_cap_usd": 10,
    "autonomy": "ask",
    "rhythms": [
        {"kind": "weekly_plan", "every": "week:MON", "at": "08:00", "model": "sonnet", "signoff": True},
        {"kind": "morning_scan", "every": "day", "at": "07:30", "model": "haiku", "signoff": False},
    ],
}


def _ready(client, app, email=ALEX):
    _login(client, app, email)
    _flag(app, email)
    client.get("/api/bots", headers=JSON)  # seeds Marketing, as the SPA does


def test_create_is_gated_like_every_bots_route(client, app):
    _login(client, app)
    assert client.post("/api/bots", json=NEW, headers=JSON).status_code == 404
    assert client.post("/api/bots/draft", json={"messages": []}, headers=JSON).status_code == 404
    assert B.list_bots(_store(app), ALEX) == []


def test_create_bot_end_to_end(client, app):
    _ready(client, app)
    r = client.post("/api/bots", json=NEW, headers=JSON)
    assert r.status_code == 201, r.text
    bot = r.json()["bot"]
    assert bot["slug"] == "competitor_watch" and bot["name"] == "Competitor Watch"
    assert bot["weekly_cap_usd"] == 10.0 and bot["state"] == "active"
    assert bot["autonomy"] == "ask" and bot["next_round_at"]
    task = _store(app).get_task(bot["home_task"])
    assert task["owner_email"] == ALEX and task["ai_title"] == "Bot: Competitor Watch"

    d = client.get("/api/bots/competitor_watch", headers=JSON).json()
    assert {x["kind"] for x in d["rhythms"]} == {"weekly_plan", "morning_scan"}
    assert all(x["next_fire_at"] for x in d["rhythms"])
    # every bot is told the dash rule the grader enforces
    assert B.NO_DASH_RULE in d["charter"]["rules"]
    assert d["charter"]["rules"][0] == "Cite a source link for every claim."
    slugs = [b["slug"] for b in client.get("/api/bots", headers=JSON).json()["bots"]]
    assert slugs == ["marketing", "competitor_watch"]


def test_create_defaults_rhythms_and_is_per_owner(client, app):
    _ready(client, app)
    r = client.post("/api/bots", json={"name": "Inbox Helper", "job": "Keep my inbox at zero."},
                    headers=JSON)
    assert r.status_code == 201, r.text
    d = client.get("/api/bots/inbox_helper", headers=JSON).json()
    assert {x["kind"] for x in d["rhythms"]} == {"weekly_plan", "daily_work"}
    assert d["bot"]["autonomy"] == "ask"
    # another owner cannot see it
    _ready(client, app, OTHER)
    assert client.get("/api/bots/inbox_helper", headers=JSON).status_code == 404


@pytest.mark.parametrize("body,needle", [
    ({"job": "x"}, "name and a job"),
    ({"name": "", "job": "x"}, "Name must be"),
    ({"name": "A", "job": "x", "rhythms": []}, "at least one rhythm"),
    ({"name": "A", "job": "x", "rhythms": [{"kind": "decision", "every": "day"}]}, "reserved"),
    ({"name": "A", "job": "x", "rhythms": [{"kind": "scan", "every": "hourly"}]}, "Every must be"),
    ({"name": "A", "job": "x", "weekly_cap_usd": 0}, "at least"),
    ({"name": "A", "job": "x", "autonomy": "yolo"}, "Autonomy"),
    ({"name": "A", "job": "x", "slug": "marketing"}, "Unknown field: slug"),
])
def test_create_refuses_bad_input_with_a_sentence(client, app, body, needle):
    _ready(client, app)
    r = client.post("/api/bots", json=body, headers=JSON)
    assert r.status_code == 422 and needle in r.json()["error"], r.text


def test_same_name_refused_and_reserved_slug_avoided(client, app):
    _ready(client, app)
    r = client.post("/api/bots", json={"name": "marketing", "job": "x"}, headers=JSON)
    assert r.status_code == 422 and "already have a bot called" in r.json()["error"]
    # "New" would collide with the SPA's /bots/new route
    r = client.post("/api/bots", json={"name": "New", "job": "x"}, headers=JSON)
    assert r.status_code == 201 and r.json()["bot"]["slug"] == "new_bot"
    # a name that slugifies onto a taken slug gets a number, never an overwrite
    r = client.post("/api/bots", json={"name": "Marketing!", "job": "y"}, headers=JSON)
    assert r.status_code == 201 and r.json()["bot"]["slug"] == "marketing_2"
    assert B.get_bot(_store(app), ALEX, "marketing")["job"] != "y"


# ---------------------------------------------------------------- wizard
def test_wizard_turn_uses_model_and_repairs_its_draft(app):
    seen = {}

    def fake(prompt, **kw):
        seen.update(kw, prompt=prompt)
        return {"reply": "Got it — which competitors?", "ready": False, "draft": {
            "name": "Competitor Watch", "job": "Track competitors.", "persona": "",
            "rules": ["No posting."], "weekly_cap_usd": 0, "autonomy": "auto",
            "rhythms": [{"kind": "Morning Scan", "every": "day", "at": "07:00",
                         "model": "haiku", "signoff": False},
                        {"kind": "bad", "every": "hourly", "at": "07:00",
                         "model": "haiku", "signoff": False}]}}

    out = W.turn(_store(app), ALEX, {"messages": [{"role": "user", "text": "watch competitors"}]},
                 complete_json=fake)
    assert out["ai"] is True and out["ready"] is False
    assert "—" not in out["reply"]
    d = out["draft"]
    assert d["weekly_cap_usd"] == 25.0          # below-floor cap repaired
    assert [r["kind"] for r in d["rhythms"]] == ["morning_scan"]  # bad rhythm dropped
    assert seen["schema"] is W.REPLY_SCHEMA and "watch competitors" in seen["prompt"]
    # the repaired draft is always creatable
    B.validate_new_charter(d)


def test_wizard_falls_back_without_a_model(app):
    out = W.turn(_store(app), ALEX,
                 {"messages": [{"role": "user", "text": "Summarize my sales pipeline every Friday"}]},
                 complete_json=lambda *a, **k: None)
    assert out["ai"] is False and out["ready"] is True
    assert out["draft"]["job"] == "Summarize my sales pipeline every Friday"
    assert out["draft"]["name"] == "Summarize Sales"
    B.validate_new_charter(out["draft"])


def test_wizard_route(client, app, monkeypatch):
    _ready(client, app)
    real = W.turn
    monkeypatch.setattr(W, "turn", lambda store, owner, body: real(
        store, owner, body, complete_json=lambda *a, **k: None))
    r = client.post("/api/bots/draft", json={"messages": [{"role": "user", "text": "hi"}]},
                    headers=JSON)
    assert r.status_code == 200 and r.json()["ai"] is False and r.json()["draft"]["job"] == "hi"
    r = client.post("/api/bots/draft", json={"messages": []}, headers=JSON)
    assert r.status_code == 422 and "what the bot should do" in r.json()["error"]


# ---- weekdays cadence (live wizard run drafted week:MON for "every weekday")

def test_weekdays_is_a_valid_cadence():
    assert B.valid_every("weekdays") == "weekdays"


def test_weekdays_next_fire_skips_the_weekend():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    tz = "America/Los_Angeles"
    z = ZoneInfo(tz)
    # Fri 2026-11-27 09:00 local, after the 08:00 fire -> Mon 2026-11-30 08:00
    fri = datetime(2026, 11, 27, 9, 0, tzinfo=z)
    nxt = B.next_fire("weekdays", "08:00", fri, tz)
    assert (nxt.year, nxt.month, nxt.day, nxt.hour) == (2026, 11, 30, 8)
    # Sat -> Mon; Tue before the hour -> same Tue
    sat = datetime(2026, 11, 28, 12, 0, tzinfo=z)
    assert B.next_fire("weekdays", "08:00", sat, tz).day == 30
    tue = datetime(2026, 12, 1, 7, 0, tzinfo=z)
    assert B.next_fire("weekdays", "08:00", tue, tz).day == 1
    # Mon after the hour -> Tue
    mon = datetime(2026, 11, 30, 9, 0, tzinfo=z)
    assert B.next_fire("weekdays", "08:00", mon, tz).day == 1


def test_wizard_repair_keeps_weekdays_and_prompt_names_it():
    d = W.repair({"job": "Sweep boards", "rhythms": [
        {"kind": "morning_scan", "every": "weekdays", "at": "08:00", "model": "sonnet", "signoff": False}]})
    assert d["rhythms"][0]["every"] == "weekdays"
    assert "weekdays (Monday to Friday)" in W.SYSTEM
