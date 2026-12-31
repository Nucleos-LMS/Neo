"""Per-JOB tab ownership (after a Mac mini OOM).

14 detached jobs in one thread closed and hijacked each other's tabs and
stranded every tab of a job that died, until Chrome ate the box. Pinned here:
the persisted ledger (neo/core/tab_owners.py) knows which job owns which
target; a job drives and closes only its own (or leases a free tab); its tabs
are released at job exit (revoke), job timeout (credential expiry), pid death
and relay disconnect; a deliberately KEPT tab gets a short TTL that a human
view restarts; and the heartbeat / device endpoint lists the Neo-owned
targets per device so the desktop can reap orphans. No tab cap (Avery).
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import job_credential as jc  # noqa: E402
from neo.core import tab_owners as to  # noqa: E402

WHO = "alex@example.com"
OTHER = "harp@example.com"
SECRET = b"unit-test-secret-" + b"t" * 24
TID_A = "AAAAAAAA11111111"
TID_B = "BBBBBBBB22222222"
TID_C = "CCCCCCCC33333333"


@pytest.fixture(autouse=True)
def _ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_TAB_OWNERS_DB", str(tmp_path / "tabowners.db"))
    monkeypatch.setenv("NEO_JOB_CRED_DIR", str(tmp_path / "jobcreds"))
    monkeypatch.delenv("NEO_KEPT_TAB_TTL_SECS", raising=False)


def _job(name="j1", ttl=3600, now=None):
    c = jc.mint(4214, WHO, name, ttl_secs=ttl, now=now, secret=SECRET)
    return c["jti"], float(c["expires_at"])


def _claim(tid, owner, **kw):
    kw.setdefault("task", 4214)
    kw.setdefault("requester", WHO)
    return to.claim(tid, owner=owner, **kw)


# ------------------------------------------------------------------ ledger

def test_claim_is_idempotent_and_refuses_another_live_job():
    a, ea = _job("a")
    b, eb = _job("b")
    ok, row = _claim(TID_A, to.owner_key(job_jti=a), owner_expires_at=ea, device_id="dev1")
    assert ok and row["opened"] == 1 and row["device_id"] == "dev1"
    ok, row = _claim(TID_A, to.owner_key(job_jti=a), url="https://x.test/")
    assert ok and row["url"] == "https://x.test/" and row["device_id"] == "dev1"
    ok, why = _claim(TID_A, to.owner_key(job_jti=b), owner_expires_at=eb)
    assert (ok, why) == (False, "owned_by_other")
    # a tab id never moves between people
    ok, why = _claim(TID_A, to.owner_key(job_jti=a), requester=OTHER)
    assert (ok, why) == (False, "foreign_requester")


def test_may_drive_own_free_and_foreign():
    a, ea = _job("a")
    b, _ = _job("b")
    _claim(TID_A, f"job:{a}", owner_expires_at=ea)
    assert to.may_drive(TID_A, f"job:{a}", WHO)[0]
    assert not to.may_drive(TID_A, f"job:{b}", WHO)[0]
    assert to.may_drive(TID_B, f"job:{b}", WHO)[0]  # nobody owns it
    assert not to.may_drive(TID_A, f"job:{a}", OTHER)[0]


def test_job_exit_releases_its_tabs_and_frees_them_for_others():
    a, ea = _job("a")
    b, eb = _job("b")
    _claim(TID_A, f"job:{a}", owner_expires_at=ea, device_id="d")
    _claim(TID_B, f"job:{a}", owner_expires_at=ea, device_id="d", opened=False)
    released = to.release_owner(f"job:{a}")
    assert {r["target_id"] for r in released} == {TID_A, TID_B}
    due = to.sweep()
    # only the tab the job OPENED is closed; a leased pane tab is just freed
    assert [r["target_id"] for r in due] == [TID_A]
    assert _claim(TID_B, f"job:{b}", owner_expires_at=eb)[0]


def test_revoked_or_expired_job_is_reaped_by_the_sweep():
    a, ea = _job("a")
    b, eb = _job("b", ttl=120, now=int(time.time()) - 60)
    _claim(TID_A, f"job:{a}", owner_expires_at=ea)
    _claim(TID_B, f"job:{b}", owner_expires_at=eb)
    assert to.sweep() == []
    jc.revoke(a)                            # job exited (died path included)
    due = {r["target_id"]: r for r in to.sweep(now=time.time())}
    assert set(due) == {TID_A}
    assert to.get(TID_A)["release_why"] == "owner_gone"
    to.mark_closed(TID_A)
    due = to.sweep(now=eb + 1)              # job timed out
    assert [r["target_id"] for r in due] == [TID_B]


def test_dead_pid_owner_is_reaped_live_pid_is_not():
    _claim(TID_A, to.owner_key(pid=os.getpid()), pid=os.getpid())
    _claim(TID_B, to.owner_key(pid=2 ** 22 + 7), pid=2 ** 22 + 7)
    due = to.sweep()
    assert [r["target_id"] for r in due] == [TID_B]
    assert to.get(TID_A)["released_at"] is None


def test_turn_owner_is_bounded_but_a_human_view_extends_it():
    _claim(TID_A, to.owner_key(task=4214))
    row = to.get(TID_A)
    assert row["owner_expires_at"] is not None
    later = time.time() + to.TURN_OWNER_TTL_SECS - 10
    assert to.viewed(TID_A, at=later)
    assert to.sweep(now=time.time() + to.TURN_OWNER_TTL_SECS + 5) == []
    assert [r["target_id"] for r in to.sweep(now=later + to.TURN_OWNER_TTL_SECS + 5)] == [TID_A]


def test_kept_tab_outlives_its_job_then_closes_after_ttl():
    a, ea = _job("a")
    _claim(TID_A, f"job:{a}", owner_expires_at=ea, device_id="d")
    assert to.keep(TID_A, "job:not-the-owner", 60) is None
    row = to.keep(TID_A, f"job:{a}", 600)
    assert row and row["kept_until"] > time.time()
    jc.revoke(a)
    assert to.release_owner(f"job:{a}") == []       # kept: not released at exit
    assert to.sweep() == []
    assert [r["target_id"] for r in to.owned_targets("d")] == [TID_A]
    # a human view restarts the TTL, never shortens it
    t0 = to.get(TID_A)["kept_until"]
    to.viewed(TID_A, ttl_secs=600, at=time.time() + 300)
    assert to.get(TID_A)["kept_until"] > t0
    to.viewed(TID_A, ttl_secs=1, at=time.time())
    assert to.get(TID_A)["kept_until"] > t0
    due = to.sweep(now=to.get(TID_A)["kept_until"] + 1)
    assert [r["target_id"] for r in due] == [TID_A]
    assert to.get(TID_A)["release_why"] == "kept_ttl"


def test_kept_ttl_default_is_short_and_env_tunable(monkeypatch):
    assert to.keep_ttl_secs() == 30 * 60
    monkeypatch.setenv("NEO_KEPT_TAB_TTL_SECS", "5")
    assert to.keep_ttl_secs() == 60.0  # floor
    monkeypatch.setenv("NEO_KEPT_TAB_TTL_SECS", "900")
    assert to.keep_ttl_secs() == 900.0


def test_another_job_may_take_over_a_kept_tab_only_after_its_owner_is_gone():
    a, ea = _job("a")
    b, eb = _job("b")
    _claim(TID_A, f"job:{a}", owner_expires_at=ea)
    to.keep(TID_A, f"job:{a}", 600)
    assert _claim(TID_A, f"job:{b}", owner_expires_at=eb) == (False, "owned_by_other")
    jc.revoke(a)
    ok, row = _claim(TID_A, f"job:{b}", owner_expires_at=eb, opened=False)
    assert ok and row["owner"] == f"job:{b}" and row["kept_until"] is None
    assert row["opened"] == 1  # Neo opened it once: still closeable


def test_relay_down_releases_the_device_but_spares_kept_and_other_devices():
    a, ea = _job("a")
    _claim(TID_A, f"job:{a}", owner_expires_at=ea, device_id="d1")
    _claim(TID_B, f"job:{a}", owner_expires_at=ea, device_id="d1")
    _claim(TID_C, f"job:{a}", owner_expires_at=ea, device_id="d2")
    to.keep(TID_B, f"job:{a}", 600)
    released = to.release_device("d1")
    assert [r["target_id"] for r in released] == [TID_A]
    assert {r["target_id"] for r in to.owned_targets("d1")} == {TID_B}
    assert {r["target_id"] for r in to.owned_targets("d2")} == {TID_C}
    assert to.release_device("") == []


def test_close_attempts_are_bounded_then_the_device_reaper_owns_it():
    a, ea = _job("a")
    _claim(TID_A, f"job:{a}", owner_expires_at=ea)
    to.release_owner(f"job:{a}")
    for _ in range(to.MAX_CLOSE_ATTEMPTS):
        assert [r["target_id"] for r in to.sweep()] == [TID_A]
    assert to.sweep() == []
    assert not to.any_pending()
    # and a successful close ends it at once
    _claim(TID_B, f"job:{a}x", owner_expires_at=ea)
    to.release(TID_B, why="x")
    assert to.sweep() and (to.mark_closed(TID_B) or True)
    assert to.sweep() == []


def test_release_with_owner_only_releases_ones_own():
    a, ea = _job("a")
    b, _ = _job("b")
    _claim(TID_A, f"job:{a}", owner_expires_at=ea)
    assert to.release(TID_A, owner=f"job:{b}") is None
    assert to.release(TID_A, owner=f"job:{a}", closed=True)["closed_at"] is not None
    assert to.sweep() == []  # already closed by its owner


def test_no_cap_many_tabs_are_all_tracked():
    a, ea = _job("a")
    for i in range(60):
        assert _claim(f"T{i:015d}", f"job:{a}", owner_expires_at=ea, device_id="d")[0]
    assert len(to.owned_targets("d")) == 60


# ------------------------------------------------------------------ routes

pytest.importorskip("authlib")
from fastapi.testclient import TestClient  # noqa: E402

from neo.core import turn_principal as tp  # noqa: E402
from neo.web import pane_tabs as _tabs  # noqa: E402
from neo.web import turn_auth  # noqa: E402

LOOP = ("127.0.0.1", 51000)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "tabown.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{WHO},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", WHO)
    monkeypatch.delenv("ECHO_TURN_API_AUTH", raising=False)
    turn_auth._AUDITED.clear()
    _tabs.clear()
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    st = a.state.store
    base = getattr(st, "_base", None) or st
    base.add_invited_user(WHO, role="member"); base.set_user_role(WHO, "member")
    task, _ = base.get_or_create_task(
        thread_ts="web-t", session_uuid="u-t", conversation_id=None,
        local_task_id="web-t", user_message="pane work", now=1000,
        task_kind="dm_claude", owner_email=WHO)
    a.state._task = task
    yield a
    _tabs.clear()


def _client(app):
    return TestClient(app, base_url="http://127.0.0.1:8443", client=LOOP)


def _mint(c, task, job):
    r = c.post("/api/job-credentials", headers={"accept": "application/json",
                                                 tp.HEADER: tp.mint(task, WHO)},
               json={"job": job})
    assert r.status_code == 200, r.text
    return r.json()


def _h(tok):
    return {"accept": "application/json", jc.HEADER: tok}


def test_claim_route_job_vs_job_and_revoke_releases(app):
    t = app.state._task
    with _client(app) as c:
        ja, jb = _mint(c, t, "ja"), _mint(c, t, "jb")
        r = c.post(f"/api/browser-pane/{t}/owned-tabs", headers=_h(ja["token"]),
                   json={"target_id": TID_A, "device_id": "dev1"})
        assert r.status_code == 200 and r.json()["owner"] == f"job:{ja['jti']}"
        row = to.get(TID_A)
        assert row["job_name"] == "ja" and row["owner_expires_at"] == ja["expires_at"]
        r = c.post(f"/api/browser-pane/{t}/owned-tabs", headers=_h(jb["token"]),
                   json={"target_id": TID_A})
        assert r.status_code == 409 and r.json()["error"] == "owned_by_other"
        assert c.post(f"/api/browser-pane/{t}/owned-tabs", headers=_h(ja["token"]),
                      json={"target_id": "../bad"}).status_code == 400
        # jb cannot keep or release ja's tab
        assert c.post(f"/api/browser-pane/{t}/owned-tabs/{TID_A}/keep",
                      headers=_h(jb["token"]), json={}).status_code == 404
        assert c.delete(f"/api/browser-pane/{t}/owned-tabs/{TID_A}",
                        headers=_h(jb["token"])).status_code == 404
        listing = c.get(f"/api/browser-pane/{t}/owned-tabs", headers=_h(jb["token"])).json()
        assert [r["target_id"] for r in listing["tabs"]] == [TID_A]
        # job exit: the revoke releases everything ja held
        r = c.post("/api/job-credentials/revoke", headers=_h(ja["token"]), json={})
        assert r.status_code == 200 and r.json()["tabs_released"] == 1
    assert to.get(TID_A)["release_why"] == "job_ended"


def test_switch_and_close_refuse_another_jobs_tab(app, monkeypatch):
    t = app.state._task
    from neo.web.routes import browser_session as bs
    closed = []

    async def _fake_close(task, who, tid, why="closed"):
        closed.append(tid)
        return True

    async def _fake_switch(app_, task, who, tid):
        return 200, {"ok": True, "tab": tid}

    monkeypatch.setattr(bs, "close_tab", _fake_close)
    monkeypatch.setattr(bs, "switch_tab", _fake_switch)
    _tabs.register(t, WHO, TID_A, device_id="dev1", url="https://a.test/")
    _tabs.register(t, WHO, TID_B, device_id="dev1", url="https://b.test/")
    with _client(app) as c:
        ja, jb = _mint(c, t, "ja"), _mint(c, t, "jb")
        assert c.post(f"/api/browser-pane/{t}/owned-tabs", headers=_h(ja["token"]),
                      json={"target_id": TID_A, "device_id": "dev1"}).status_code == 200
        r = c.post(f"/api/browser-pane/{t}/tabs/{TID_A}/switch", headers=_h(jb["token"]))
        assert r.status_code == 409 and r.json()["error"] == "tab_owned_by_other_job"
        r = c.delete(f"/api/browser-pane/{t}/tabs/{TID_A}", headers=_h(jb["token"]))
        assert r.status_code == 403 and closed == []
        # jb switching to a FREE pane tab leases it: ja may not take it now
        r = c.post(f"/api/browser-pane/{t}/tabs/{TID_B}/switch", headers=_h(jb["token"]))
        assert r.status_code == 200
        lease = to.get(TID_B)
        assert lease["owner"] == f"job:{jb['jti']}" and lease["opened"] == 0
        r = c.post(f"/api/browser-pane/{t}/tabs/{TID_B}/switch", headers=_h(ja["token"]))
        assert r.status_code == 409
        # ...and a lease is not a licence to close the human's tab
        r = c.delete(f"/api/browser-pane/{t}/tabs/{TID_B}", headers=_h(jb["token"]))
        assert r.status_code == 403
        # ja closes its own
        r = c.delete(f"/api/browser-pane/{t}/tabs/{TID_A}", headers=_h(ja["token"]))
        assert r.status_code == 200 and closed == [TID_A]
        assert to.get(TID_A)["closed_at"] is not None
        # a turn is not restricted (the human's own agent)
        r = c.delete(f"/api/browser-pane/{t}/tabs/{TID_B}",
                     headers={"accept": "application/json", tp.HEADER: tp.mint(t, WHO)})
        assert r.status_code == 200 and closed == [TID_A, TID_B]


def test_desktop_owned_targets_endpoint_and_heartbeat_field(app, monkeypatch):
    from neo.web.routes import browser_session as bs
    a, ea = _job("a")
    _claim(TID_A, f"job:{a}", owner_expires_at=ea, device_id="dev1", job_name="a")
    _claim(TID_B, f"job:{a}", owner_expires_at=ea, device_id="dev2")
    monkeypatch.setattr(bs, "_auth_device", lambda tok: (
        {"device_id": "dev1", "owner": WHO, "label": "Mac"} if tok == "s3cret" else None))
    with _client(app) as c:
        assert c.get("/api/desktop/owned-targets").status_code == 401
        assert c.get("/api/desktop/owned-targets",
                     headers={"Authorization": "Bearer nope"}).status_code == 401
        r = c.get("/api/desktop/owned-targets", headers={"Authorization": "Bearer s3cret"})
        assert r.status_code == 200
        assert [x["id"] for x in r.json()["targets"]] == [TID_A]
        assert r.json()["targets"][0]["job"] == "a"
    # the same list rides every heartbeat reply, fail-open
    assert [x["id"] for x in bs._desktop_owned_targets("dev2")] == [TID_B]
    monkeypatch.setattr(to, "owned_targets", lambda d: 1 / 0)
    assert bs._desktop_owned_targets("dev1") == []


def test_heartbeat_reply_carries_neo_targets():
    src = (_REPO_ROOT / "neo/web/routes/browser_session.py").read_text()
    assert 'payload["neo_targets"] = _desktop_owned_targets(' in src


def test_sweep_closes_released_tabs_over_http_without_attaching(app, monkeypatch):
    from neo.web.routes import browser_session as bs
    a, ea = _job("a")
    _claim(TID_A, f"job:{a}", owner_expires_at=ea, device_id="dev1")
    _claim(TID_B, f"job:{a}", owner_expires_at=ea, device_id="dev1", opened=False)
    jc.revoke(a)
    hits = []

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _open(req, timeout=0):
        hits.append(req.full_url)
        return _Resp()

    from neo.domain import browser_door
    monkeypatch.setattr(browser_door, "device_get", _open)
    monkeypatch.setattr(bs, "_device_for", lambda who, did, *a, **k: {
        "device_id": did, "cdp_url": "http://relay.test/cdp/dev1"})
    monkeypatch.setattr(bs, "_cdp_headers", lambda *a, **k: {})
    n = asyncio.run(bs._tab_owner_sweep())
    assert n == 1 and hits == [f"http://relay.test/cdp/dev1/json/close/{TID_A}"]
    assert to.get(TID_A)["closed_at"] is not None
    assert asyncio.run(bs._tab_owner_sweep()) == 0  # nothing left


def test_relay_down_hook_releases_the_devices_tabs():
    src = (_REPO_ROOT / "neo/web/routes/browser_session.py").read_text()
    i = src.index("def _on_down(ident: dict, url: str)")
    assert "release_device(" in src[i:i + 800]


# ------------------------------------------------------- social_browser

def test_bridge_session_claims_keeps_and_releases_its_tabs(monkeypatch):
    from neo.domain import social_browser as sb
    calls = []
    monkeypatch.setenv("NEO_JOB_TOKEN", "j1.x.y")
    monkeypatch.setenv("NEO_TASK_NUMBER", "4214")
    monkeypatch.setattr(sb, "_pane_call", lambda m, p, payload=None, **k: (
        calls.append((m, p, payload)) or {"ok": True}))
    ids = {}

    class _Page:
        url = "https://shop.test/"

        def __init__(self, tid):
            ids[id(self)] = tid
            self.closed = False

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

    monkeypatch.setattr(sb, "page_target_id", lambda p: ids[id(p)])
    sess = sb.BridgeSession.__new__(sb.BridgeSession)
    sess.device = {"device_id": "dev1"}
    monkeypatch.setattr(sess, "hand_off", lambda page, **k: None, raising=False)
    p1, p2, pop = _Page(TID_A), _Page(TID_B), _Page(TID_C)
    sess._track_opened(p1)
    sess._track_opened(pop, claim=False)        # a popup seen in an event handler
    assert [c[2]["target_id"] for c in calls] == [TID_A]
    assert calls[0][1] == "/api/browser-pane/4214/owned-tabs"
    assert calls[0][2]["device_id"] == "dev1" and calls[0][2]["opened"] is True
    sess._track_opened(p2)                       # next claim point picks the popup up
    assert [c[2]["target_id"] for c in calls] == [TID_A, TID_C, TID_B]
    calls.clear()
    sess.keep(p2)
    assert calls == [("POST", f"/api/browser-pane/4214/owned-tabs/{TID_B}/keep",
                      {"pid": os.getpid()})]
    calls.clear()
    assert sess.close_opened() == 2
    assert sorted(c[1].split("?")[0].rsplit("/", 1)[1] for c in calls) == sorted([TID_A, TID_C])
    assert all(c[0] == "DELETE" and "closed=1" in c[1] for c in calls)


def test_bridge_session_without_a_token_makes_no_claim(monkeypatch):
    from neo.domain import social_browser as sb
    for k in ("NEO_JOB_TOKEN", "NEO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_TASK_NUMBER", "4214")
    monkeypatch.setattr(sb, "page_target_id", lambda p: 1 / 0)  # never reached
    monkeypatch.setattr(sb, "_pane_call", lambda *a, **k: 1 / 0)
    sess = sb.BridgeSession.__new__(sb.BridgeSession)

    class _P:
        def is_closed(self):
            return False

        def close(self):
            pass
    sess._track_opened(_P())
    assert sess.close_opened() == 1
