"""Org "Models" area + the personal seat connection.

Alex: *"We could have a new area models in org settings where different models
are allowed, and in personal setting where you could optionally connect
personal seated anthropic account to use first."*

Two surfaces, tested over HTTP because that is where both rules live:

ALLOWED MODELS is a closed set the org picks from. The thing that would make
it worse than nothing is an allowlist that only *some* surfaces honour — so
the picker, the per-thread pin and the personal default are all tested against
it. And an allowlist that excludes the org's own default is refused, because
it would silently birth every new thread on a forbidden model.

THE SEAT is write-only. The token goes in and never comes back out of any
endpoint, and the flag cannot be turned on without one — a switch that
silently does nothing is how someone comes to believe their seat is paying
when the org key still is.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

EMAIL = "alex@example.com"
TOKEN = "sk-ant-oat01-fake-token-for-tests-only"


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "seat-test.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", EMAIL)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    app = vulcan_app_mod.create_app()
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": EMAIL, "name": "Test User"})
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    # The first signed-in user owns the org, which is what admin routes need.
    base = app.state.store
    base = getattr(base, "_base", base)
    try:
        base.set_user_role(EMAIL, "super_admin")
    except Exception:
        pass
    return c, app


def _base(app):
    s = app.state.store
    return getattr(s, "_base", s)


# --- allowed models --------------------------------------------------------

def test_no_allowlist_offers_everything(client):
    c, _app = client
    r = c.get("/api/models")
    assert r.status_code == 200, r.text
    ids = {m["id"] for m in r.json()["models"]}
    assert {"claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2"} <= ids


def test_allowlist_filters_the_picker(client):
    c, app = client
    _base(app).set_org_defaults(allowed_models=["", "claude-sonnet-5-6"])
    ids = {m["id"] for m in c.get("/api/models").json()["models"]}
    assert ids == {"", "claude-sonnet-5-6"}
    # ...and the Settings round-trip sees the same filtered list, so the
    # personal default picker cannot offer what the org forbids.
    ids2 = {m["id"] for m in c.get("/api/settings").json()["model_options"]}
    assert ids2 == {"", "claude-sonnet-5-6"}


def test_a_forbidden_model_cannot_be_pinned_on_a_thread(client):
    c, app = client
    base = _base(app)
    base.set_org_defaults(allowed_models=["", "claude-sonnet-5"])
    n, _ = base.get_or_create_task(
        thread_ts=f"web-{time.time_ns()}", session_uuid="s",
        conversation_id=None, local_task_id=None, user_message="hi",
        now=int(time.time()), task_kind="dm_claude", owner_email=EMAIL,
    )
    r = c.patch(f"/api/tasks/{n}/model", json={"model": "claude-fable-5"})
    assert r.status_code == 400
    assert r.json()["error"] == "model_not_allowed"
    ok = c.patch(f"/api/tasks/{n}/model", json={"model": "claude-sonnet-5"})
    assert ok.status_code == 200, ok.text


def test_a_forbidden_model_cannot_be_a_personal_default(client):
    c, app = client
    _base(app).set_org_defaults(allowed_models=["", "claude-sonnet-5"])
    r = c.patch("/api/settings", json={"default_model": "claude-fable-5"})
    assert r.status_code == 400
    assert r.json()["error"] == "model_not_allowed"


def test_an_allowlist_excluding_the_org_default_is_refused(client):
    """Otherwise every new thread is born on a model the org forbids."""
    c, app = client
    _base(app).set_org_defaults(default_model="claude-sonnet-5")
    r = c.patch("/api/org/settings",
                json={"allowed_models": ["", "claude-fable-5"]})
    assert r.status_code == 400
    assert r.json()["error"] == "default_excluded"


def test_an_unknown_model_id_is_refused(client):
    c, _app = client
    r = c.patch("/api/org/settings", json={"allowed_models": ["gpt-9"]})
    assert r.status_code == 400


def test_an_empty_allowlist_means_no_restriction(client):
    c, app = client
    _base(app).set_org_defaults(allowed_models=["", "claude-sonnet-5"])
    r = c.patch("/api/org/settings", json={"allowed_models": []})
    assert r.status_code == 200, r.text
    assert r.json()["allowed_models"] == []
    ids = {m["id"] for m in c.get("/api/models").json()["models"]}
    assert "claude-fable-5-2" in ids


def test_an_allowlist_matching_nothing_we_offer_does_not_empty_the_picker(client):
    """Fail open: a stale id must not leave a person with no model at all."""
    c, app = client
    # An id with no successor (claude-opus-4-8 now migrates to Opus 5.6).
    _base(app).set_org_defaults(allowed_models=["claude-opus-4-1"])
    ids = {m["id"] for m in c.get("/api/models").json()["models"]}
    assert len(ids) >= 3


def test_an_allowlist_of_retired_ids_allows_their_successors(client):
    """An allowlist saved before the 5.6 refresh keeps its models' successors
    — the picker must not silently lose Opus/Sonnet."""
    c, app = client
    _base(app).set_org_defaults(allowed_models=["", "claude-opus-5-5", "claude-sonnet-5-5"])
    models = c.get("/api/models").json()["models"]
    assert {m["id"] for m in models if not m.get("legacy")} == {
        "", "claude-opus-5-6", "claude-sonnet-5-6"}
    # The ids it names are still allowed, under "More models".
    assert {m["id"] for m in models if m.get("legacy")} == {
        "claude-opus-5-5", "claude-sonnet-5-5"}


def test_older_models_are_offered_as_legacy_rows(client):
    """The current models first, every older one marked legacy so
    the picker can fold it; a pin the allowlist dropped still has a label."""
    c, app = client
    r = c.get("/api/models").json()
    top = [m["id"] for m in r["models"] if m.get("provider") == "anthropic" and not m.get("legacy")]
    assert top == ["", "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2"]
    old = {m["id"] for m in r["models"] if m.get("legacy")}
    assert {"claude-opus-4-6", "claude-opus-5-5", "claude-sonnet-4-6", "claude-haiku-4-5",
            "claude-fable-5-1", "claude-mythos-5"} <= old
    opts = c.get("/api/model-routes").json()["options"]
    assert {o["id"] for o in opts if o.get("legacy")} == old
    _base(app).set_org_defaults(allowed_models=["", "claude-sonnet-5-6"])
    r = c.get("/api/models").json()
    assert not any(m.get("legacy") for m in r["models"])
    assert r["labels"]["claude-opus-5-5"] == "Opus 5.5"


def _thread(base):
    n, _ = base.get_or_create_task(
        thread_ts=f"web-{time.time_ns()}", session_uuid="s",
        conversation_id=None, local_task_id=None, user_message="hi",
        now=int(time.time()), task_kind="dm_claude", owner_email=EMAIL,
    )
    return n


def test_the_default_row_names_its_model_and_both_ids_stay_pickable(client, monkeypatch):
    """The picker folds the two rows; the server still takes both."""
    from neo.core import spawn_options as so
    monkeypatch.setattr(so, "resolve_model", lambda _m=None: "claude-opus-5-6")
    c, app = client
    rows = {m["id"]: m for m in c.get("/api/models").json()["models"]}
    assert rows[""]["resolves_to"] == "claude-opus-5-6" in rows
    n = _thread(_base(app))
    for mid in ("claude-opus-5-6", ""):
        r = c.patch(f"/api/tasks/{n}/model", json={"model": mid})
        assert r.status_code == 200, r.text
        assert (_base(app).get_task(n)["model"] or "") == mid


def test_an_allowlist_without_the_default_row_keeps_the_explicit_one(client):
    c, app = client
    _base(app).set_org_defaults(allowed_models=["claude-opus-5-6", "claude-sonnet-5-6"])
    rows = c.get("/api/models").json()["models"]
    assert [m["id"] for m in rows] == ["claude-opus-5-6", "claude-sonnet-5-6"]
    assert not any("resolves_to" in m for m in rows)


def test_settings_default_row_names_the_org_default(client, monkeypatch):
    """In Settings "" means "no preference", which a new thread fills from the
    org default. Naming the server default there would fold the wrong row."""
    from neo.core import spawn_options as so
    monkeypatch.setattr(so, "resolve_model", lambda _m=None: "claude-opus-5-6")
    c, app = client

    def default_row(url, key):
        return next(m for m in c.get(url).json()[key] if m["id"] == "")
    assert default_row("/api/settings", "model_options")["resolves_to"] == "claude-opus-5-6"
    _base(app).set_org_defaults(default_model="claude-sonnet-5-6")
    row = default_row("/api/settings", "model_options")
    assert (row["resolves_to"], row["label"]) == ("claude-sonnet-5-6", "Sonnet 5.6")
    # An existing thread with no pin still runs the server default.
    assert default_row("/api/models", "models")["resolves_to"] == "claude-opus-5-6"


# --- the personal seat -----------------------------------------------------

def test_seat_starts_disconnected(client):
    c, _app = client
    body = c.get("/api/settings").json()
    assert body["seat"]["connected"] is False
    assert body["settings"]["seat_first"] is False


def test_seat_first_is_refused_without_a_seat(client):
    c, _app = client
    r = c.patch("/api/settings", json={"seat_first": True})
    assert r.status_code == 400
    assert r.json()["error"] == "no_seat"


def test_connect_then_opt_in(client):
    c, _app = client
    r = c.post("/api/settings/seat", json={"token": TOKEN, "label": "Alex's seat"})
    assert r.status_code == 200, r.text
    assert r.json()["seat"]["connected"] is True
    r2 = c.patch("/api/settings", json={"seat_first": True})
    assert r2.status_code == 200, r2.text
    assert r2.json()["settings"]["seat_first"] is True


def test_no_endpoint_ever_returns_the_token(client):
    """The token is write-only across this boundary — same discipline as the
    vault and the SECRET_CARD flow."""
    c, _app = client
    c.post("/api/settings/seat", json={"token": TOKEN})
    for path in ("/api/settings", "/api/settings/seat/usage"):
        assert TOKEN not in c.get(path).text, f"{path} leaked the seat token"


def test_a_too_short_token_is_refused(client):
    c, _app = client
    r = c.post("/api/settings/seat", json={"token": "nope"})
    assert r.status_code == 400


def test_disconnecting_also_turns_the_flag_off(client):
    """Leaving seat_first on with no token would be a setting that lies."""
    c, _app = client
    c.post("/api/settings/seat", json={"token": TOKEN})
    c.patch("/api/settings", json={"seat_first": True})
    r = c.delete("/api/settings/seat")
    assert r.status_code == 200, r.text
    assert r.json()["seat"]["connected"] is False
    assert c.get("/api/settings").json()["settings"]["seat_first"] is False


def test_usage_readout_reports_by_meter(client):
    c, app = client
    now = int(time.time())
    _base(app).log_seat_turn(user_email=EMAIL, task_number=1, source="session",
                             meter="seat", input_tokens=2_000_000, now=now)
    _base(app).log_seat_turn(user_email=EMAIL, task_number=2, source="session",
                             meter="api", input_tokens=10, cost_usd=1.5, now=now)
    body = c.get("/api/settings/seat/usage?days=1").json()
    assert body["by_meter"]["seat"]["input_tokens"] == 2_000_000
    assert body["by_meter"]["api"]["cost_usd"] == pytest.approx(1.5)


# --------------------------------------------------------------------------- #
# Token hygiene over HTTP (first outside install): the route goes  #
# through the storage choke point, so its refusals reach the person.           #
# --------------------------------------------------------------------------- #

GOOD = "sk-ant-oat01-" + "Ab3_-" * 19


class _Post:
    def __init__(self, status=None, exc=None):
        self.status, self.exc, self.calls = status, exc, 0

    def __call__(self, url, headers, body, timeout):
        self.calls += 1
        if self.exc:
            raise self.exc
        return self.status


def test_a_token_anthropic_rejects_is_refused_with_the_fix(client, monkeypatch):
    from neo.core import seat_token as st
    monkeypatch.setenv("NEO_SEAT_VALIDATE", "on")
    monkeypatch.setattr(st, "_http_post", _Post(401))
    c, _app = client
    r = c.post("/api/settings/seat", json={"token": GOOD})
    assert r.status_code == 400
    assert r.json()["error"] == "bad_token"
    assert r.json()["detail"] == st.REJECTED_MSG
    assert GOOD[13:] not in r.text
    assert _base(_app).seat_status(EMAIL)["connected"] is False


def test_a_wrapped_paste_is_stored_clean(client):
    c, app = client
    r = c.post("/api/settings/seat", json={"token": GOOD[:80] + "\n " + GOOD[80:]})
    assert r.status_code == 200, r.text
    assert _base(app).get_seat_token(EMAIL) == GOOD


def test_an_unreachable_anthropic_saves_and_says_so(client, monkeypatch):
    from neo.core import seat_token as st
    monkeypatch.setenv("NEO_SEAT_VALIDATE", "on")
    monkeypatch.setattr(st, "_http_post", _Post(exc=TimeoutError()))
    c, _app = client
    r = c.post("/api/settings/seat", json={"token": GOOD})
    assert r.status_code == 200, r.text
    assert r.json()["seat"]["connected"] is True
    assert r.json()["seat"]["verify_note"] == st.UNVERIFIED_MSG


def test_an_api_key_in_the_seat_field_is_named(client):
    c, _app = client
    r = c.post("/api/settings/seat", json={"token": "sk-ant-api03-" + "k" * 80})
    assert r.status_code == 400 and "API key" in r.json()["detail"]
