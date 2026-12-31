"""New-thread defaults: the model and the steering wheel, as a personal setting.

The default model and whether self-driving mode starts on or off are personal
settings.

Both controls already existed per-thread — a model picker and a steering wheel
in the thread header — and both started every thread at the server default, so
a preference had to be re-stated on every single thread. These tests pin the
three things that would make the preference worse than not having it:

 1. AN UNKNOWN MODEL IS REFUSED, not stored. A typo persisted here would pin
    EVERY future thread to a model the spawner rejects — a setting that
    quietly breaks every thread you start is worse than no setting.
 2. THE REFUSAL IS LOUD. The vocabulary check lives at the route, against the
    same list the per-thread picker offers, and answers 400 — a silent "kept
    your old value" would look like a saved preference that isn't.
 3. OFF MEANS UNTOUCHED. With no defaults set, a new thread is born exactly as
    it was before this feature existed (no pin, wheel off).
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

from neo.web.routes import tasks as tasks_mod  # noqa: E402

EMAIL = "alex@example.com"
JSON = {"accept": "application/json"}


@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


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
def settings_client(monkeypatch, tmp_path):
    """A signed-in TestClient over a throwaway store (matches
    test_api_reminders) — the settings route is where the model vocabulary is
    enforced, so it has to be exercised over HTTP."""
    from fastapi.testclient import TestClient
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "ntd-test.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", EMAIL)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    app = vulcan_app_mod.create_app()
    client = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": EMAIL, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return client, app


def _task(store, *, owner: str | None = EMAIL) -> int:
    n, _ = store.get_or_create_task(
        thread_ts=f"web-{time.time_ns()}", session_uuid="s", conversation_id=None,
        local_task_id=None, user_message="New conversation", now=int(time.time()),
        task_kind="dm_claude", owner_email=owner,
    )
    return n


# --- 1. the settings themselves -------------------------------------------

def test_defaults_are_off_out_of_the_box(store):
    s = store.get_user_settings(EMAIL)
    assert s["default_model"] == ""
    assert s["default_self_driving"] is False


def test_a_listed_model_is_stored(store):
    s = store.set_user_settings(
        EMAIL, {"default_model": "claude-sonnet-5"}, now=int(time.time()))
    assert s["default_model"] == "claude-sonnet-5"
    assert store.get_user_settings(EMAIL)["default_model"] == "claude-sonnet-5"


@pytest.mark.parametrize("junk", ["gpt-9", "../../etc/passwd", "claude", "x" * 80])
def test_a_malformed_model_leaves_the_prior_value(store, junk):
    """Storage shape-checks so a direct store write can't poison every future
    thread; the route below is what refuses an id we simply don't offer."""
    now = int(time.time())
    store.set_user_settings(EMAIL, {"default_model": "claude-sonnet-5"}, now=now)
    s = store.set_user_settings(EMAIL, {"default_model": junk}, now=now)
    assert s["default_model"] == "claude-sonnet-5", (
        "a model the spawner would refuse must never be persisted")
    assert store.get_user_settings(EMAIL)["default_model"] == "claude-sonnet-5"


def test_empty_model_clears_back_to_the_server_default(store):
    now = int(time.time())
    store.set_user_settings(EMAIL, {"default_model": "claude-fable-5"}, now=now)
    s = store.set_user_settings(EMAIL, {"default_model": ""}, now=now)
    assert s["default_model"] == ""


def test_self_driving_default_is_a_clean_bool(store):
    s = store.set_user_settings(
        EMAIL, {"default_self_driving": "yes"}, now=int(time.time()))
    assert s["default_self_driving"] is True, "truthy string stored as a real bool"


# --- 2. the route is the vocabulary ---------------------------------------

def test_every_offered_model_is_accepted_by_storage():
    """Whatever the picker offers must survive the store's shape check, or
    Settings would show a choice that silently refuses to stick."""
    import re
    from neo.core import storage
    from neo.web.routes.api import SELECTABLE_MODELS
    for m in SELECTABLE_MODELS:
        if not m["id"]:
            continue  # the "" default row
        assert re.match(storage._MODEL_ID_RE_SRC, m["id"]), m["id"]


def test_the_route_refuses_a_model_it_does_not_offer(settings_client):
    client, _ = settings_client
    r = client.patch("/api/settings", headers=JSON, json={"default_model": "gpt-9"})
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "unsupported_model"
    assert client.get("/api/settings", headers=JSON).json()["settings"][
        "default_model"] == ""


def test_the_route_saves_an_offered_model_and_the_wheel(settings_client):
    client, _ = settings_client
    r = client.patch("/api/settings", headers=JSON, json={
        "default_model": "claude-sonnet-5", "default_self_driving": True})
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["default_model"] == "claude-sonnet-5"
    assert r.json()["settings"]["default_self_driving"] is True


def test_settings_ships_the_model_vocabulary_for_the_picker(settings_client):
    """Settings renders the model choices from this payload, so a missing or
    empty list is a screen with no models on it."""
    client, _ = settings_client
    opts = client.get("/api/settings", headers=JSON).json()["model_options"]
    assert opts and opts[0]["id"] == "", "the default row leads the list"
    assert all({"id", "label"} <= set(o) for o in opts)


# --- 3. what a new thread is actually born with ----------------------------

def test_defaults_are_stamped_on_a_new_thread(store):
    store.set_user_settings(EMAIL, {
        "default_model": "claude-sonnet-5", "default_self_driving": True,
    }, now=int(time.time()))
    n = _task(store)
    tasks_mod.apply_new_thread_defaults(store, n, EMAIL)
    assert store.get_task(n)["model"] == "claude-sonnet-5"
    assert store.get_self_driving(n)["enabled"] is True


def test_no_preference_leaves_the_thread_exactly_as_before(store):
    n = _task(store)
    tasks_mod.apply_new_thread_defaults(store, n, EMAIL)
    assert not store.get_task(n)["model"]
    assert store.get_self_driving(n)["enabled"] is False


def test_each_default_is_independent(store):
    store.set_user_settings(
        EMAIL, {"default_self_driving": True}, now=int(time.time()))
    n = _task(store)
    tasks_mod.apply_new_thread_defaults(store, n, EMAIL)
    assert not store.get_task(n)["model"], "wheel on must not pin a model"
    assert store.get_self_driving(n)["enabled"] is True


def test_an_armed_empty_thread_parks_nothing(store, monkeypatch):
    """Arming at birth is only safe because the poller needs Neo to have the
    last word. A thread nobody has spoken in has no words at all — if this
    ever regresses, every +New would immediately draft at the user."""
    store.set_user_settings(
        EMAIL, {"default_self_driving": True}, now=int(time.time()))
    n = _task(store)
    tasks_mod.apply_new_thread_defaults(store, n, EMAIL)
    monkeypatch.setattr(tasks_mod, "_live_worker_ages", lambda _n: [])
    monkeypatch.setattr(tasks_mod, "_self_drive_compose", lambda *a, **k: (
        pytest.fail("composed a suggestion for a thread with no conversation")))

    class _App:
        class state:  # noqa: N801
            pass
    app = _App()
    app.state.store = store
    assert tasks_mod.poll_self_driving(app, now=int(time.time()) + 3600) == 0


def test_no_owner_is_a_no_op(store):
    n = _task(store, owner=None)
    tasks_mod.apply_new_thread_defaults(store, n, "")
    assert not store.get_task(n)["model"]


# --- 4. the org layer fills the blanks -------------------------
# Alex: the model default is org policy, and autopilot starts OFF for the org.
# The org layer must only ever FILL A BLANK — a person's own choice wins.

def test_org_settings_grow_the_default_fields(store):
    org = store.get_org_settings()
    assert org["default_model"] == ""
    assert org["default_self_driving"] is False


def test_org_defaults_round_trip(store):
    org = store.set_org_defaults(
        default_model="claude-sonnet-5", default_self_driving=True)
    assert org["default_model"] == "claude-sonnet-5"
    assert org["default_self_driving"] is True
    # None leaves a field untouched
    org = store.set_org_defaults(default_self_driving=False)
    assert org["default_model"] == "claude-sonnet-5"
    assert org["default_self_driving"] is False


def test_org_default_model_fills_a_user_blank(store):
    store.set_org_defaults(default_model="claude-sonnet-5")
    n = _task(store)
    tasks_mod.apply_new_thread_defaults(store, n, EMAIL)
    assert store.get_task(n)["model"] == "claude-sonnet-5"


def test_a_personal_model_beats_the_org_default(store):
    store.set_org_defaults(default_model="claude-sonnet-5")
    store.set_user_settings(
        EMAIL, {"default_model": "claude-fable-5"}, now=int(time.time()))
    n = _task(store)
    tasks_mod.apply_new_thread_defaults(store, n, EMAIL)
    assert store.get_task(n)["model"] == "claude-fable-5"


def test_org_self_driving_default_arms_the_wheel(store):
    store.set_org_defaults(default_self_driving=True)
    n = _task(store)
    tasks_mod.apply_new_thread_defaults(store, n, EMAIL)
    assert store.get_self_driving(n)["enabled"] is True


def test_org_defaults_off_leave_the_thread_untouched(store):
    """The org row existing at its defaults must change nothing — this is the
    'autopilot off by default for this org' state."""
    store.set_org_defaults(default_model="", default_self_driving=False)
    n = _task(store)
    tasks_mod.apply_new_thread_defaults(store, n, EMAIL)
    assert not store.get_task(n)["model"]
    assert store.get_self_driving(n)["enabled"] is False


# --- 4. Opus for everyone without a preference ---------

def test_default_row_label_names_what_the_route_resolves_to(monkeypatch):
    """The "" row is labelled by what an unpinned thread actually runs, not a
    hardcoded "Opus 5" that the agent_turn route had already moved past."""
    from neo.core import spawn_options as so
    from neo.web.routes import api
    monkeypatch.setattr(so, "_routed_agent_turn", lambda: "claude-opus-5-5")
    rows = api.selectable_models_labelled()
    assert rows[0]["id"] == "" and rows[0]["label"] == "Opus 5.5"
    assert api.SELECTABLE_MODELS[0]["label"] == "Opus 5.6", "the constant is not mutated"
    monkeypatch.setattr(so, "_routed_agent_turn", lambda: None)
    monkeypatch.setenv("NEO_MODEL", "claude-opus-5")
    assert api.selectable_models_labelled()[0]["label"] == "Opus 5"


def test_default_label_falls_back_when_resolver_breaks(monkeypatch):
    from neo.core import spawn_options as so
    from neo.web.routes import api

    def boom(_m=None):
        raise RuntimeError("no db")
    monkeypatch.setattr(so, "resolve_model", boom)
    assert api.default_model_label() == "Opus 5.6"


def test_default_row_says_which_listed_model_it_is(monkeypatch):
    """``resolves_to`` lets a picker fold the row that repeats the
    default. The explicit row is still returned: its id stays pickable."""
    from neo.core import spawn_options as so
    from neo.web.routes import api
    for rid, sub in (("claude-opus-5-6", "Default — deep reasoning"),
                     ("claude-sonnet-5-6", "Default — fast, capable"),
                     ("claude-opus-5-5", "Default — previous deep")):
        monkeypatch.setattr(so, "resolve_model", lambda _m=None, r=rid: r)
        rows = api.selectable_models_labelled()
        assert (rows[0]["resolves_to"], rows[0]["sub"]) == (rid, sub)
        assert [r["id"] for r in rows].count(rid) == 1
        assert not any("resolves_to" in r for r in rows[1:])


def test_default_row_on_an_unlisted_model_matches_no_row(monkeypatch):
    from neo.core import spawn_options as so
    from neo.web.routes import api
    monkeypatch.setattr(so, "resolve_model", lambda _m=None: "claude-next-9")
    rows = api.selectable_models_labelled()
    assert rows[0]["label"] == rows[0]["resolves_to"] == "claude-next-9"
    assert "claude-next-9" not in {r["id"] for r in rows[1:]}


def test_default_row_has_no_resolves_to_when_the_resolver_breaks(monkeypatch):
    from neo.core import spawn_options as so
    from neo.web.routes import api

    def boom(_m=None):
        raise RuntimeError("no db")
    monkeypatch.setattr(so, "resolve_model", boom)
    row = api.selectable_models_labelled()[0]
    assert "resolves_to" not in row
    assert (row["label"], row["sub"]) == ("Opus 5.6", "Default — deep reasoning")


def test_no_preference_thread_is_unpinned_and_runs_opus(store, monkeypatch):
    """No personal and no org default: the thread is born UNPINNED, and an
    unpinned thread resolves to the agent_turn route (Opus)."""
    from neo.core import spawn_options as so
    monkeypatch.setattr(so, "_routed_agent_turn", lambda: "claude-opus-5-5")
    tn = tasks_mod.create_web_task(store, "nopref@example.com")
    model = store.get_task(tn)["model"]
    assert not model
    assert so.resolve_model(model) == "claude-opus-5-5"


def test_explicit_personal_default_is_still_honoured(store, monkeypatch):
    """Opus-by-default must never override a person's own choice."""
    from neo.core import spawn_options as so
    monkeypatch.setattr(so, "_routed_agent_turn", lambda: "claude-opus-5-5")
    store.set_user_settings("pref@example.com", {"default_model": "claude-sonnet-5"}, now=int(time.time()))
    tn = tasks_mod.create_web_task(store, "pref@example.com")
    assert store.get_task(tn)["model"] == "claude-sonnet-5"
