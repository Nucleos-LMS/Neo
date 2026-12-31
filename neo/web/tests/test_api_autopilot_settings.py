"""The autopilot settings panel over HTTP (POST /api/tasks/N/self-driving).

The steering wheel opens a per-THREAD settings panel —
cadence, how many messages before it pauses for a human, posture, and the
on-seat rules — and pressing the wheel again reopens it rather than disarming.

What matters here, in the order getting it wrong would hurt:

 1. "Only while I'm at my desk" is REFUSED when there is no paired device to
    read presence from. A gate that can never open would park the thread
    forever, and a silently parked thread is indistinguishable from Neo
    being dead.
 2. The settings round-trip, so the panel reopens showing what this thread is
    actually set to instead of defaults it would then save over.
 3. The generated posture prompt is a SUGGESTION: the endpoint writes nothing.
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

from fastapi.testclient import TestClient  # noqa: E402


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
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "autopilot.db"))
    # Pinned, not inherited: the promotion gate runs this suite WITHOUT
    # VULCAN_MULTI_USER while prod runs WITH it, and the role gates under
    # test behave differently per mode (single-user login never creates a
    # users row, so role flips silently no-op). Pin the prod mode so the
    # file tests one deterministic world — and seed users explicitly.
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS",
                       "alex@example.com,mallory@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": "alex@example.com", "name": "Alex"})
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return c


@pytest.fixture
def task(app):
    store = app.state.store
    base = store._base if hasattr(store, "_base") else store
    n, _ = base.get_or_create_task(
        thread_ts=f"t-{time.time_ns()}", session_uuid="s", conversation_id=None,
        local_task_id=None, user_message="do the thing", now=int(time.time()),
        task_kind="dm_claude", owner_email="alex@example.com",
    )
    return n


@pytest.fixture
def no_seat(monkeypatch):
    """Nobody's turns are billing a Claude seat — the gate can never open."""
    from neo.core import spawn_options as spawn_mod
    monkeypatch.setattr(spawn_mod, "seat_gate_state",
                        lambda _who, _store, **_kw: ("unavailable", 0))


@pytest.fixture
def on_seat(monkeypatch):
    """A connected seat, opted in, inside its allowance."""
    from neo.core import spawn_options as spawn_mod
    monkeypatch.setattr(spawn_mod, "seat_gate_state",
                        lambda _who, _store, **_kw: ("ready", 0))


@pytest.fixture
def parked_seat(monkeypatch):
    """A real seat that is merely rate-limited right now. Arming is ALLOWED:
    the cooldown ends by itself, so this gate is satisfiable — unlike a seat
    that is not connected at all."""
    from neo.core import spawn_options as spawn_mod
    monkeypatch.setattr(spawn_mod, "seat_gate_state",
                        lambda _who, _store, **_kw: ("parked", 0))


def test_settings_round_trip(client, app, task, on_seat):
    r = client.post(
        f"/api/tasks/{task}/self-driving",
        json={"enabled": True, "minutes": 7, "max_streak": 4, "on_seat": True,
              "resume": False, "persona": "assertive", "prompt": "Push.",
              "prompt_edited": True},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["minutes"] == 7 and body["max_streak"] == 4
    assert body["on_seat"] is True and body["resume"] is False
    assert body["persona"] == "assertive" and body["prompt"] == "Push."
    # Reopening the panel reads the SAME values back off the task payload.
    detail = client.get(f"/api/tasks/{task}").json()["task"]
    assert detail["self_driving_mins"] == 7
    assert detail["self_driving_max_streak"] == 4
    assert detail["self_driving_persona"] == "assertive"
    assert detail["self_driving_prompt_edited"] is True


def test_on_seat_without_a_seat_billing_anything_is_refused(
        client, task, no_seat):
    """The gate that can never open is refused at the door, with the fix in
    the message — not accepted and then silently stalled."""
    r = client.post(f"/api/tasks/{task}/self-driving",
                    json={"enabled": True, "on_seat": True})
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "no_seat_connected"
    assert "Settings → Claude seat" in r.json()["detail"]


def test_on_seat_is_allowed_while_the_seat_is_merely_parked(
        client, task, parked_seat):
    """A rate-limited seat is the state this setting EXISTS for. Refusing to
    arm it mid-cooldown would mean the one moment you most want the gate is
    the one moment you cannot set it."""
    r = client.post(f"/api/tasks/{task}/self-driving",
                    json={"enabled": True, "on_seat": True})
    assert r.status_code == 200, r.text
    assert r.json()["on_seat"] is True


def test_plain_arming_still_works_with_no_seat(client, task, no_seat):
    """The refusal is scoped to the on-seat field. Arming autopilot for
    someone who never connected a seat is unaffected."""
    r = client.post(f"/api/tasks/{task}/self-driving", json={"enabled": True})
    assert r.status_code == 200, r.text
    assert r.json()["self_driving"] is True


def test_generated_prompt_is_a_suggestion_not_a_write(client, app, task,
                                                      monkeypatch):
    from neo.web.routes import tasks as tasks_mod
    monkeypatch.setattr(tasks_mod, "self_drive_tailor_prompt",
                        lambda task, rows, persona: "Be decisive here.")
    r = client.post(f"/api/tasks/{task}/self-driving/prompt",
                    json={"persona": "assertive"})
    assert r.status_code == 200, r.text
    assert r.json()["prompt"] == "Be decisive here."
    # Nothing was saved: the person edits it first, then the panel saves.
    store = app.state.store
    base = store._base if hasattr(store, "_base") else store
    assert base.get_self_driving(task)["prompt"] == ""


def test_an_unknown_persona_is_refused(client, task):
    r = client.post(f"/api/tasks/{task}/self-driving/prompt",
                    json={"persona": "feral"})
    assert r.status_code == 400
    assert r.json()["error"] == "bad_persona"


def test_the_panel_is_auth_gated(app, task):
    anon = TestClient(app, base_url="https://testserver")
    r = anon.post(f"/api/tasks/{task}/self-driving",
                  json={"enabled": True, "persona": "bold"})
    assert r.status_code == 401


def test_an_auto_arm_persists_as_auto(client, task, on_seat):
    """G1 (message auto-send) is still gone for good, but "auto" (Full
    Autopilot) is a real, persisted mode again — it is the only mode
    self_driving_auto_commit is honoured in. Arming it must not be silently
    rewritten to drafts."""
    r = client.post(f"/api/tasks/{task}/self-driving",
                    json={"enabled": True, "mode": "auto"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "auto"
    assert "mode_coerced" not in body
    assert body["auto_commit"] is False  # off by default


def test_auto_commit_requires_super_admin(client, app, task, on_seat):
    """Auto-approving commits ships code — it is refused for the thread's
    own owner until they hold the super-admin role. The row is SEEDED, not
    assumed: ``set_user_role`` is UPDATE-only, so without an explicit
    ``upsert_user`` both role flips silently no-op and the deny half passes
    for the wrong reason (unknown user fails closed) while the allow half
    can never pass — exactly how this test used to behave wherever
    VULCAN_MULTI_USER was unset (the promotion gate's env)."""
    store = app.state.store
    base = store._base if hasattr(store, "_base") else store
    base.upsert_user("alex@example.com", name="Alex")
    base.set_user_role("alex@example.com", "member")
    assert (base.get_user("alex@example.com") or {}).get("role") == "member"
    r = client.post(f"/api/tasks/{task}/self-driving",
                    json={"enabled": True, "mode": "auto", "auto_commit": True})
    assert r.status_code == 403, r.text
    assert r.json()["error"] == "auto_commit_super_admin_only"

    base.set_user_role("alex@example.com", "super_admin")
    # A fresh install has allow_neo_mods OFF, which refuses arming on its own
    # (test_auto_commit_refused_while_neo_mods_are_off); switch it on so this
    # half measures the role gate alone.
    from neo.core import org_config as _oc
    _oc.set("allow_neo_mods", True, db=base)
    r = client.post(f"/api/tasks/{task}/self-driving",
                    json={"enabled": True, "mode": "auto", "auto_commit": True})
    assert r.status_code == 200, r.text
    assert r.json()["auto_commit"] is True


def test_auto_commit_refused_while_neo_mods_are_off(client, app, task, on_seat):
    """A super admin on their own thread still cannot arm auto-commit while
    the org has allow_neo_mods off: the tick would never fire, so a toggle
    reading ON would be a lie. Switching mods back on lets the same call in."""
    from neo.core import org_config as _oc
    store = app.state.store
    base = store._base if hasattr(store, "_base") else store
    base.upsert_user("alex@example.com", name="Alex")
    base.set_user_role("alex@example.com", "super_admin")
    _oc.set("allow_neo_mods", False, db=base)
    assert _oc.neo_mods_allowed(db=base) is False
    r = client.post(f"/api/tasks/{task}/self-driving",
                    json={"enabled": True, "mode": "auto", "auto_commit": True})
    assert r.status_code == 403, r.text
    assert r.json()["error"] == "neo_mods_off"
    _oc.set("allow_neo_mods", True, db=base)
    r = client.post(f"/api/tasks/{task}/self-driving",
                    json={"enabled": True, "mode": "auto", "auto_commit": True})
    assert r.status_code == 200, r.text
    assert r.json()["auto_commit"] is True


def test_auto_commit_judges_the_caller_not_the_owner(client, app, task, on_seat):
    """A shared-thread participant must not be able to arm auto-commit on the
    owner's authority. The old gate checked the OWNER's role, and the
    caller==owner check above it only applies when the effective mode is
    "auto" — so a drafts-mode POST from a member on a super admin's thread
    sailed through. Two refusals prove the fix:
      1. a MEMBER caller on the super-admin owner's thread → 403, and
      2. even a SUPER ADMIN caller on someone ELSE's thread → 403
         (the policy is "a super admin, on their own thread")."""
    store = app.state.store
    base = store._base if hasattr(store, "_base") else store
    base.upsert_user("alex@example.com", name="Alex")
    base.set_user_role("alex@example.com", "super_admin")
    base.upsert_user("mallory@example.com", name="Mallory")  # role: member
    assert base.share_task(task, "mallory@example.com",
                           shared_by="alex@example.com")

    mallory = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": "mallory@example.com",
                                  "name": "Mallory"})
    r = mallory.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text

    # Drafts mode on purpose: it skips the auto_owner_only check, which is
    # the exact path the owner-role bug was reachable through.
    r = mallory.post(f"/api/tasks/{task}/self-driving",
                     json={"enabled": True, "mode": "drafts",
                           "auto_commit": True})
    assert r.status_code == 403, r.text
    assert r.json()["error"] == "auto_commit_super_admin_only"

    # Holding the role is not enough either — it must be their own thread.
    base.set_user_role("mallory@example.com", "super_admin")
    r = mallory.post(f"/api/tasks/{task}/self-driving",
                     json={"enabled": True, "mode": "drafts",
                           "auto_commit": True})
    assert r.status_code == 403, r.text
    assert r.json()["error"] == "auto_commit_super_admin_only"
