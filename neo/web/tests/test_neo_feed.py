"""Neo update feed (P3): invites, signed instance auth, revocation, opt-in
telemetry, fleet view, and Settings > Updates.

What this file pins, because each is a promise made to people running Neo:

* The feed does not exist unless the org turned the publisher role on (404).
* An invite is one-time, expirable, revocable, and only its hash is stored.
* Every feed call after redeem is signed by the instance's own key; a revoked
  installation is refused (403) even with a valid signature.
* Telemetry is opt-in end to end: the CLIENT makes zero outbound report calls
  while ``share_usage_stats`` is off (default), and the SERVER refuses any
  report that is not flagged shared or carries anything beyond
  version/health/update_result — refused whole, nothing stored.
* An update check records nothing about the instance.

No network: the instance client talks to the app through an in-process
urlopen adapter over Starlette's TestClient.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import FastAPI, Request  # noqa: E402
from starlette.middleware.sessions import SessionMiddleware  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from neo.core import neo_feed as feed  # noqa: E402
from neo.core import neo_feed_client as fc  # noqa: E402
from neo.core import neo_feed_proto as proto  # noqa: E402
from neo.core import org_config  # noqa: E402

SUPER = "root@example.org"
ADMIN = "ops@example.org"
MEMBER = "pat@example.org"
VERSION = "2026.11.09.1"
ART = f"neo-{VERSION}.tar.zst"


class _Store:
    roles = {SUPER: "super_admin", ADMIN: "admin", MEMBER: "member"}

    def get_user(self, email):
        r = self.roles.get(email)
        return {"email": email, "role": r} if r else None


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("NEO_FEED_DIR", str(tmp_path / "feed"))
    (tmp_path / "data").mkdir()
    ch = tmp_path / "feed" / "v1" / "channels"
    ch.mkdir(parents=True)
    arts = tmp_path / "feed" / "artifacts"
    arts.mkdir()
    (arts / ART).write_bytes(b"tarball-bytes")
    (arts / (ART + ".sig")).write_text("c2ln")
    pointer = json.dumps({"version": VERSION, "url": f"/api/neo/feed/v1/artifacts/{ART}",
                          "sha256": hashlib.sha256(b"tarball-bytes").hexdigest(), "sig": "c2ln",
                          "manifest": {"version": VERSION, "changelog": "first"}}).encode()
    (ch / "stable.json").write_bytes(pointer)
    (ch / "stable.json.sig").write_text("cG9pbnRlcg==")

    from neo.web.routes import neo_feed as r_feed
    from neo.web.routes import neo_updates as r_upd

    app = FastAPI()
    app.state.store = _Store()

    @app.get("/_login/{email}")
    async def _login(email: str, request: Request):
        request.session["user"] = {"email": email}
        return {"ok": True}

    r_feed.register_router(app)
    r_upd.register_router(app)
    app.add_middleware(SessionMiddleware, secret_key="t" * 32)
    org_config.set("publisher_enabled", True, by="test")
    return {"app": app, "tmp": tmp_path, "pointer": pointer, "r_upd": r_upd}


def _client(app, who=None) -> TestClient:
    c = TestClient(app, base_url="https://pub.test")
    if who:
        assert c.get(f"/_login/{who}").status_code == 200
    return c


def _adapter(app):
    """urlopen() replacement that serves requests from the in-process app."""
    tc = TestClient(app, base_url="https://pub.test")
    calls = []

    class _Resp(io.BytesIO):
        def __init__(self, r):
            super().__init__(r.content)
            self.status = r.status_code
            self.headers = r.headers

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout=None):
        calls.append((req.get_method(), req.full_url))
        r = tc.request(req.get_method(), req.full_url, headers=dict(req.header_items()),
                       content=req.data)
        if r.status_code >= 400:
            raise urllib.error.HTTPError(req.full_url, r.status_code, "x", r.headers,
                                         io.BytesIO(r.content))
        return _Resp(r)

    urlopen.calls = calls
    return urlopen


def _invite(app, channel="stable") -> str:
    r = _client(app, SUPER).post("/api/neo/feed/admin/invites", json={"channel": channel})
    assert r.status_code == 200, r.text
    return r.json()["code"]


def _enrolled(env, name="i1"):
    op = _adapter(env["app"])
    cl = fc.FeedClient(env["tmp"] / name, urlopen=op)
    cl.redeem("https://pub.test/api/neo/feed", _invite(env["app"]))
    return cl, op


def _rows(env, table):
    c = sqlite3.connect(os.environ["NEO_STATE_DB"])
    c.row_factory = sqlite3.Row
    return [dict(r) for r in c.execute(f"SELECT * FROM {table}")]


# ---------------------------------------------------------------------------
# gating
# ---------------------------------------------------------------------------

def test_feed_is_404_unless_publisher_enabled(env):
    org_config.set("publisher_enabled", False, by="test")
    c = _client(env["app"], SUPER)
    assert c.post("/api/neo/feed/v1/redeem", json={}).status_code == 404
    assert c.get("/api/neo/feed/v1/channels/stable.json").status_code == 404
    assert c.post("/api/neo/feed/admin/invites", json={}).status_code == 404
    assert c.get("/api/neo/feed/admin/installations").status_code == 404


def test_admin_api_is_super_admin_only(env):
    app = env["app"]
    assert _client(app).post("/api/neo/feed/admin/invites", json={}).status_code == 401
    assert _client(app, MEMBER).get("/api/neo/feed/admin/invites").status_code == 403
    assert _client(app, ADMIN).post("/api/neo/feed/admin/invites", json={}).status_code == 403
    assert _client(app, ADMIN).get("/api/neo/feed/admin/installations").status_code == 403
    assert _client(app, SUPER).get("/api/neo/feed/admin/invites").status_code == 200


def test_invite_code_is_shown_once_and_only_its_hash_is_stored(env):
    code = _invite(env["app"])
    listed = _client(env["app"], SUPER).get("/api/neo/feed/admin/invites").json()["invites"]
    assert listed and "code" not in listed[0] and listed[0]["status"] == "open"
    assert code not in json.dumps(listed)
    row = _rows(env, "neo_invites")[0]
    assert code not in json.dumps(row)
    assert row["code_hash"] == hashlib.sha256(code.encode()).hexdigest()


def test_bad_channel_refused(env):
    r = _client(env["app"], SUPER).post("/api/neo/feed/admin/invites", json={"channel": "nightly"})
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# redeem
# ---------------------------------------------------------------------------

def test_full_flow_redeem_check_download(env):
    cl, op = _enrolled(env)
    st = cl.status()
    assert st["enrolled"] and st["instance_id"].startswith("inst_") and st["channel"] == "stable"
    assert oct(cl.key_path.stat().st_mode & 0o777) == "0o600"
    got = cl.check()
    assert got["raw"] == env["pointer"] and got["pointer"]["version"] == VERSION
    assert got["pointer_sig"] == "cG9pbnRlcg=="
    dest = cl.download(got["pointer"]["url"], env["tmp"] / "dl" / ART)
    assert dest.read_bytes() == b"tarball-bytes"
    assert (env["tmp"] / "dl" / (ART + ".sig")).read_text() == "c2ln"
    # an update check records NOTHING about the instance
    inst = _rows(env, "neo_installations")[0]
    assert inst["last_seen"] is None and inst["version"] is None and inst["health"] is None


def test_invite_is_one_time(env):
    code = _invite(env["app"])
    op = _adapter(env["app"])
    fc.FeedClient(env["tmp"] / "a", urlopen=op).redeem("https://pub.test/api/neo/feed", code)
    with pytest.raises(fc.FeedClientError) as e:
        fc.FeedClient(env["tmp"] / "b", urlopen=op).redeem("https://pub.test/api/neo/feed", code)
    assert e.value.status == 403


def test_revoked_and_expired_invites_refused(env):
    code = _invite(env["app"])
    inv_id = _rows(env, "neo_invites")[0]["id"]
    c = _client(env["app"], SUPER)
    assert c.post(f"/api/neo/feed/admin/invites/{inv_id}/revoke").json()["ok"] is True
    op = _adapter(env["app"])
    with pytest.raises(fc.FeedClientError) as e:
        fc.FeedClient(env["tmp"] / "a", urlopen=op).redeem("https://pub.test/api/neo/feed", code)
    assert e.value.status == 403

    old = feed.create_invite("stable", by=SUPER, now=int(time.time()) - 100, ttl=10)
    with pytest.raises(fc.FeedClientError) as e:
        fc.FeedClient(env["tmp"] / "b", urlopen=op).redeem("https://pub.test/api/neo/feed",
                                                          old["code"])
    assert e.value.status == 403


def test_redeem_requires_proof_of_key(env):
    code = _invite(env["app"])
    k = proto.new_private_key()
    other = proto.new_private_key()
    c = _client(env["app"])
    r = c.post("/api/neo/feed/v1/redeem", json={
        "invite": code, "instance_pubkey": proto.public_b64(k),
        "proof": proto.sign(other, proto.redeem_message(code))})
    assert r.status_code == 400 and r.json()["error"] == "bad_proof"
    # the failed attempt did not burn the invite
    r = c.post("/api/neo/feed/v1/redeem", json={
        "invite": code, "instance_pubkey": proto.public_b64(k),
        "proof": proto.sign(k, proto.redeem_message(code))})
    assert r.status_code == 200


def test_redeem_is_rate_limited(env):
    c = _client(env["app"])
    codes = [c.post("/api/neo/feed/v1/redeem", json={"invite": "nope"}).status_code
             for _ in range(12)]
    assert codes[-1] == 429


def test_redeem_rate_limit_survives_a_restart(env):
    """The allowance lives in the state DB: a fresh app (a restarted worker)
    does not hand out a new one."""
    c = _client(env["app"])
    for _ in range(10):
        c.post("/api/neo/feed/v1/redeem", json={"invite": "nope"})
    from neo.web.routes import neo_feed as r_feed

    fresh = FastAPI()
    fresh.state.store = _Store()
    r_feed.register_router(fresh)
    r = TestClient(fresh, base_url="https://pub.test").post(
        "/api/neo/feed/v1/redeem", json={"invite": "nope"})
    assert r.status_code == 429
    assert len(_rows(env, "neo_feed_rate")) == 10


def test_rate_window_expires(env):
    assert all(feed.rate_ok("b", 2, 60, now=1000.0 + i) for i in range(2))
    assert not feed.rate_ok("b", 2, 60, now=1010.0)
    assert feed.rate_ok("other", 2, 60, now=1010.0)
    assert feed.rate_ok("b", 2, 60, now=1061.0)


# ---------------------------------------------------------------------------
# signed requests + revocation
# ---------------------------------------------------------------------------

def test_replayed_request_is_refused_and_survives_restart(env):
    cl, _op = _enrolled(env)
    iid = cl.meta()["instance_id"]
    key = proto.load_private(cl.key_path.read_bytes())
    path = "/api/neo/feed/v1/channels/stable.json"
    c = _client(env["app"])
    h = proto.sign_request(key, iid, "GET", path, b"", int(time.time()))
    assert proto.HDR_NONCE in h
    assert c.get(path, headers=h).status_code == 200
    r = c.get(path, headers=h)
    assert (r.status_code, r.json()["error"]) == (401, "replayed")
    # the cache is in the DB, not the process
    from neo.web.routes import neo_feed as r_feed

    fresh = FastAPI()
    fresh.state.store = _Store()
    r_feed.register_router(fresh)
    assert TestClient(fresh, base_url="https://pub.test").get(path, headers=h).status_code == 401
    # same second, same request, fresh nonce: a legitimate repeat still works
    ts = int(time.time())
    for _ in range(2):
        assert c.get(path, headers=proto.sign_request(key, iid, "GET", path, b"", ts)).status_code == 200


def test_legacy_nonceless_request_is_replay_checked_by_signature(env):
    cl, _op = _enrolled(env)
    iid = cl.meta()["instance_id"]
    key = proto.load_private(cl.key_path.read_bytes())
    path = "/api/neo/feed/v1/channels/stable.json"
    c = _client(env["app"])
    h = proto.sign_request(key, iid, "GET", path, b"", int(time.time()), nonce="")
    assert proto.HDR_NONCE not in h
    assert c.get(path, headers=h).status_code == 200
    assert c.get(path, headers=h).json()["error"] == "replayed"


def test_nonce_is_bound_by_the_signature(env):
    cl, _op = _enrolled(env)
    iid = cl.meta()["instance_id"]
    key = proto.load_private(cl.key_path.read_bytes())
    path = "/api/neo/feed/v1/channels/stable.json"
    c = _client(env["app"])
    h = proto.sign_request(key, iid, "GET", path, b"", int(time.time()))
    swapped = dict(h, **{proto.HDR_NONCE: proto.new_nonce()})
    assert c.get(path, headers=swapped).json()["error"] == "bad_signature"
    stripped = {k: v for k, v in h.items() if k != proto.HDR_NONCE}
    assert c.get(path, headers=stripped).json()["error"] == "bad_signature"
    assert c.get(path, headers=dict(h, **{proto.HDR_NONCE: "NOT-HEX"})).json()["error"] == "bad_nonce"
    # failed attempts never reach the cache, so the genuine request still works
    assert _rows(env, "neo_feed_replay") == []
    assert c.get(path, headers=h).status_code == 200
    assert len(_rows(env, "neo_feed_replay")) == 1


def test_replay_cache_entries_expire(env):
    assert feed._first_use("inst_x", "n1", now=1000)
    assert not feed._first_use("inst_x", "n1", now=1000 + feed.REPLAY_TTL_SECS - 1)
    assert feed._first_use("inst_y", "n1", now=1001)          # per instance
    assert feed._first_use("inst_x", "n1", now=1000 + feed.REPLAY_TTL_SECS)
    assert feed.REPLAY_TTL_SECS > 2 * proto.SKEW_SECS

def test_unsigned_badly_signed_and_stale_requests_refused(env):
    cl, _op = _enrolled(env)
    c = _client(env["app"])
    path = "/api/neo/feed/v1/channels/stable.json"
    assert c.get(path).status_code == 401
    iid = cl.meta()["instance_id"]
    imposter = proto.new_private_key()
    h = proto.sign_request(imposter, iid, "GET", path, b"", int(time.time()))
    assert c.get(path, headers=h).json()["error"] == "bad_signature"
    key = proto.load_private(cl.key_path.read_bytes())
    h = proto.sign_request(key, iid, "GET", path, b"", int(time.time()) - 3600)
    assert c.get(path, headers=h).json()["error"] == "stale_timestamp"
    # a signature for one path does not open another
    h = proto.sign_request(key, iid, "GET", path, b"", int(time.time()))
    assert c.get(f"/api/neo/feed/v1/artifacts/{ART}", headers=h).status_code == 401
    assert c.get(path, headers=h).status_code == 200


def test_revoked_installation_gets_403_everywhere(env):
    cl, _op = _enrolled(env)
    iid = cl.meta()["instance_id"]
    admin = _client(env["app"], SUPER)
    assert admin.post(f"/api/neo/feed/admin/installations/{iid}/revoke",
                      json={"revoked": True}).json()["ok"]
    for fn in (lambda: cl.check(),
               lambda: cl.download(f"/api/neo/feed/v1/artifacts/{ART}", env["tmp"] / "x"),):
        with pytest.raises(fc.FeedClientError) as e:
            fn()
        assert e.value.status == 403
    org_config.set("share_usage_stats", True, by="test")
    with pytest.raises(fc.FeedClientError) as e:
        cl.report(VERSION, "ok")
    assert e.value.status == 403
    # un-revoke restores access
    admin.post(f"/api/neo/feed/admin/installations/{iid}/revoke", json={"revoked": False})
    assert cl.check()["pointer"]["version"] == VERSION


def test_artifact_names_are_strict(env):
    cl, _op = _enrolled(env)
    key = proto.load_private(cl.key_path.read_bytes())
    iid = cl.meta()["instance_id"]
    c = _client(env["app"])
    for bad in ("..%2Fstate.db", "neo-1.tar.zst", "MANIFEST.json", f"{ART}.part"):
        path = f"/api/neo/feed/v1/artifacts/{bad}"
        h = proto.sign_request(key, iid, "GET", path, b"", int(time.time()))
        assert c.get(path, headers=h).status_code in (401, 404), bad


def test_desktop_files_need_no_invite_and_only_exact_names_work(env, tmp_path):
    d = tmp_path / "feed" / "v1" / "desktop"
    d.mkdir()
    good, link = hashlib.sha256(b"app").hexdigest(), "a" * 64
    (d / good).write_bytes(b"app")
    (d / link).symlink_to(tmp_path / "state.db")
    (d / f".{good}.tmp").write_bytes(b"half")
    c = _client(env["app"])
    r = c.get(f"/api/neo/feed/v1/desktop/{good}")
    assert r.status_code == 200 and r.content == b"app"
    assert r.headers["content-type"] == "application/octet-stream"
    for bad in (link, "b" * 64, good.upper(), good[:-1], f".{good}.tmp", f"{good}%0a",
                "..%2Fchannels%2Fstable.json", "..%2F..%2F..%2Fstate.db"):
        assert c.get(f"/api/neo/feed/v1/desktop/{bad}").status_code == 404, bad
    org_config.set("publisher_enabled", False, by="test")
    assert c.get(f"/api/neo/feed/v1/desktop/{good}").status_code == 404


# ---------------------------------------------------------------------------
# telemetry: opt-in on BOTH sides
# ---------------------------------------------------------------------------

def test_share_usage_stats_defaults_off():
    assert org_config.REGISTRY["share_usage_stats"][1] is False


def test_client_sends_zero_reports_when_sharing_off(env, monkeypatch):
    cl, op = _enrolled(env)
    assert org_config.get("share_usage_stats") is False   # the default
    before = list(op.calls)

    def _no_network(*a, **k):
        raise AssertionError("report made a network call while sharing is off")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)
    cl._urlopen = _no_network
    assert cl.report(VERSION, "ok", "success") is False
    assert op.calls == before
    # an unreadable settings store is also OFF, never on
    monkeypatch.setattr(org_config, "get", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert cl.report(VERSION, "ok") is False
    monkeypatch.setattr(org_config, "get", lambda *a, **k: "yes")  # truthy but not True
    assert cl.report(VERSION, "ok") is False


def test_client_reports_when_sharing_on_and_fleet_shows_it(env):
    cl, op = _enrolled(env)
    _cl2, _ = _enrolled(env, "i2")   # never shares
    org_config.set("share_usage_stats", True, by="test")
    assert cl.report(VERSION, "ok", "success") is True
    assert op.calls[-1][0] == "POST" and op.calls[-1][1].endswith("/v1/report")
    fleet = _client(env["app"], SUPER).get("/api/neo/feed/admin/installations").json()
    assert fleet["not_sharing_count"] == 1 and fleet["total"] == 2
    [s] = fleet["sharing"]
    assert s["instance_id"] == cl.meta()["instance_id"]
    assert (s["version"], s["health"], s["last_update_result"]) == (VERSION, "ok", "success")
    # the non-sharing install is listed only by what the publisher itself created
    assert set(fleet["installations"][1]) == {"instance_id", "channel", "created_at", "revoked"}


def _signed_report(env, cl, body: dict):
    key = proto.load_private(cl.key_path.read_bytes())
    raw = json.dumps(body).encode()
    path = "/api/neo/feed/v1/report"
    h = proto.sign_request(key, cl.meta()["instance_id"], "POST", path, raw, int(time.time()))
    h["Content-Type"] = "application/json"
    return _client(env["app"]).post(path, content=raw, headers=h)


def test_server_refuses_unshared_or_extra_field_reports_and_stores_nothing(env):
    cl, _op = _enrolled(env)
    base = {"version": VERSION, "health": "ok", "update_result": None}
    r = _signed_report(env, cl, base)                               # no shared flag
    assert r.status_code == 403 and r.json()["error"] == "not_shared"
    r = _signed_report(env, cl, {**base, "shared": False})
    assert r.status_code == 403
    r = _signed_report(env, cl, {**base, "shared": True, "hostname": "acme-prod"})
    assert r.status_code == 400 and r.json()["error"] == "unexpected_fields"
    r = _signed_report(env, cl, {**base, "shared": True, "health": "users=40"})
    assert r.status_code == 400
    r = _signed_report(env, cl, {**base, "shared": True, "version": "x" * 200})
    assert r.status_code == 400
    inst = _rows(env, "neo_installations")[0]
    assert inst["last_seen"] is None and inst["version"] is None and inst["health"] is None
    assert _signed_report(env, cl, {**base, "shared": True}).status_code == 200


def test_report_fields_match_the_settings_explainer(env):
    names = {f["name"] for f in env["r_upd"].SHARE_EXPLAINER["fields"]}
    assert names == set(feed.REPORT_KEYS) - {"shared"}


# ---------------------------------------------------------------------------
# Settings > Updates (every instance)
# ---------------------------------------------------------------------------

def test_updates_panel_reads_status_and_is_admin_only(env):
    app = env["app"]
    assert _client(app, MEMBER).get("/api/neo/updates").status_code == 403
    st = {"current_version": VERSION, "state": "idle",
          "history": [{"version": "2026.11.10.1", "result": "failed", "rolled_back": True}]}
    (env["tmp"] / "data" / "update-status.json").write_text(json.dumps(st))
    j = _client(app, ADMIN).get("/api/neo/updates").json()
    assert j["status"]["history"][0]["rolled_back"] is True
    assert j["settings"] == {"update_mode": "manual", "update_channel": "stable",
                             "update_window": "02:00-05:00", "share_usage_stats": False,
                             "allow_neo_mods": False, "upstream_repo": ""}
    assert j["publisher_enabled"] is True and j["client"]["enrolled"] is False


def test_update_settings_validated_and_super_admin_only(env):
    app = env["app"]
    assert _client(app, ADMIN).put("/api/neo/updates/settings",
                                   json={"update_mode": "auto"}).status_code == 403
    c = _client(app, SUPER)
    assert c.put("/api/neo/updates/settings", json={"update_mode": "sometimes"}).status_code == 400
    assert c.put("/api/neo/updates/settings", json={"update_window": "late"}).status_code == 400
    assert c.put("/api/neo/updates/settings", json={"publisher_enabled": False}).status_code == 400
    # an invalid value anywhere refuses the whole body — nothing half-applied
    assert c.put("/api/neo/updates/settings",
                 json={"update_mode": "auto", "update_channel": "nightly"}).status_code == 400
    assert org_config.get("update_mode") == "manual"
    r = c.put("/api/neo/updates/settings", json={"update_mode": "auto", "update_channel": "beta",
                                                 "update_window": "01:00-03:30",
                                                 "share_usage_stats": True})
    assert r.status_code == 200 and r.json()["settings"]["update_channel"] == "beta"
    assert org_config.get("share_usage_stats") is True


def test_self_change_switch(env):
    """Settings > Updates > "Let Neo change itself" is what the ship routes read."""
    app = env["app"]
    assert _client(app, ADMIN).put("/api/neo/updates/settings",
                                   json={"allow_neo_mods": True}).status_code == 403
    assert org_config.neo_mods_allowed() is False
    for on in (True, False):
        r = _client(app, SUPER).put("/api/neo/updates/settings", json={"allow_neo_mods": on})
        assert r.status_code == 200 and r.json()["settings"]["allow_neo_mods"] is on
        assert org_config.neo_mods_allowed() is on


def test_install_now_queues_a_request_only_on_a_release_install(env, monkeypatch):
    c = _client(env["app"], SUPER)
    monkeypatch.setattr(env["r_upd"], "_ROOT", env["tmp"] / "checkout")
    assert c.post("/api/neo/updates/install").status_code == 409
    rel = env["tmp"] / "release"
    rel.mkdir()
    (rel / "MANIFEST.json").write_text(json.dumps({"version": VERSION}))
    monkeypatch.setattr(env["r_upd"], "_ROOT", rel)
    r = c.post("/api/neo/updates/install")
    assert r.status_code == 200
    q = json.loads((env["tmp"] / "data" / "update-request.json").read_text())
    assert q["action"] == "install" and q["requested_by"] == SUPER


def test_check_now_compares_feed_with_current(env, monkeypatch):
    cl, op = _enrolled(env, "self")
    monkeypatch.setenv("NEO_DATA", str(env["tmp"] / "self"))
    real = fc.FeedClient
    monkeypatch.setattr(fc, "FeedClient", lambda *a, **k: real(urlopen=op))
    rel = env["tmp"] / "release"
    rel.mkdir()
    (rel / "MANIFEST.json").write_text(json.dumps({"version": "2026.11.01.1"}))
    monkeypatch.setattr(env["r_upd"], "_ROOT", rel)
    j = _client(env["app"], SUPER).post("/api/neo/updates/check").json()
    assert j["available"] is True and j["latest"] == VERSION and j["signed"] is True


def test_verify_pointer_against_pinned_key(tmp_path):
    k = proto.new_private_key()
    raw = b'{"version":"x"}'
    sig = proto.sign(k, hashlib.sha256(raw).digest())
    pub = tmp_path / "publisher.pub"
    pub.write_text(proto.public_b64(k))
    assert fc.verify_pointer(raw, sig, pub)
    assert not fc.verify_pointer(raw + b" ", sig, pub)
    assert not fc.verify_pointer(raw, None, pub)


# ---------------------------------------------------------------------------
# one-line installer: invite TTLs, the one-liner, /install.sh, real-IP limiter
# ---------------------------------------------------------------------------

def test_invite_default_ttl_is_seven_days(env):
    assert feed.INVITE_TTL_SECS == 7 * 86400
    r = _client(env["app"], SUPER).post("/api/neo/feed/admin/invites", json={"channel": "stable"})
    inv = r.json()
    assert abs(inv["expires_at"] - (int(time.time()) + 7 * 86400)) < 60


@pytest.mark.parametrize("hours", [24, 168, 336])
def test_invite_ttl_choices(env, hours):
    r = _client(env["app"], SUPER).post("/api/neo/feed/admin/invites",
                                        json={"channel": "stable", "ttl_hours": hours})
    assert r.status_code == 200, r.text
    assert abs(r.json()["expires_at"] - (int(time.time()) + hours * 3600)) < 60


@pytest.mark.parametrize("hours", [0, 1, 25, 720, -24, "x", 10 ** 9])
def test_invite_ttl_outside_the_choices_refused(env, hours):
    r = _client(env["app"], SUPER).post("/api/neo/feed/admin/invites",
                                        json={"channel": "stable", "ttl_hours": hours})
    assert r.status_code == 400 and r.json()["error"] == "bad_ttl"
    assert feed.list_invites() == []


def test_invite_carries_the_one_liner_when_a_feed_host_is_set(env, monkeypatch):
    c = _client(env["app"], SUPER)
    monkeypatch.delenv("NEO_FEED_HOST", raising=False)
    monkeypatch.setattr("neo.core.public_urls.feed_host", lambda: "")
    assert c.post("/api/neo/feed/admin/invites", json={}).json()["install_command"] is None
    monkeypatch.setattr("neo.core.public_urls.feed_host", lambda: "updates.example.org")
    r = c.post("/api/neo/feed/admin/invites", json={})
    assert r.headers["cache-control"] == "no-store"
    cmd = r.json()["install_command"]
    assert cmd == ("curl --proto '=https' --tlsv1.2 -fsSL "
                   "https://updates.example.org/install.sh | sudo bash")
    # the code is NOT baked into the command: it is typed at the prompt
    assert r.json()["code"] not in cmd


def test_install_sh_served_only_by_exact_name_and_only_when_publishing(env):
    d = env["tmp"] / "feed"
    (d / "install.sh").write_text("#!/bin/bash\n{ main; }\n")
    (d / "install.sh.sig").write_text("c2ln\n")
    (d / "install.sh.sha256").write_text("ab  install.sh\n")
    (d / "install.sh.meta.json").write_text("{}")
    c = _client(env["app"])
    for name in ("install.sh", "install.sh.sig", "install.sh.sha256"):
        r = c.get(f"/{name}")
        assert r.status_code == 200, name
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["content-type"].startswith("text/plain")
    for bad in ("install.sh.meta.json", "install.sh.tmp", "..%2finstall.sh", "install.sh/x"):
        assert c.get(f"/{bad}").status_code == 404, bad
    with pytest.raises(feed.FeedError):
        feed.bootstrap_path("install.sh.meta.json")
    with pytest.raises(feed.FeedError):
        feed.bootstrap_path("../feed/install.sh")
    org_config.set("publisher_enabled", False, by="test")
    assert c.get("/install.sh").status_code == 404


def test_install_sh_404_until_emitted(env):
    assert _client(env["app"]).get("/install.sh").status_code == 404


def _peer(app, peer: str):
    return TestClient(app, base_url="https://pub.test", client=(peer, 50000))


def test_redeem_limiter_keys_on_the_real_client_behind_the_proxy(env):
    """Behind nginx every peer is 127.0.0.1: the bucket is the address nginx
    appended (rightmost XFF), so one abuser cannot lock out everyone else…"""
    app = env["app"]
    via_proxy = _peer(app, "127.0.0.1")
    for _ in range(12):
        r = via_proxy.post("/api/neo/feed/v1/redeem", json={"invite": "nope"},
                           headers={"X-Forwarded-For": "198.51.100.7"})
    assert r.status_code == 429
    r = via_proxy.post("/api/neo/feed/v1/redeem", json={"invite": "nope"},
                       headers={"X-Forwarded-For": "198.51.100.8"})
    assert r.status_code != 429  # a different real client still gets an answer


def test_redeem_limiter_ignores_a_spoofed_leftmost_xff(env):
    """…and the abuser cannot mint a fresh bucket per request by prepending
    its own X-Forwarded-For (nginx appends the real address on the right)."""
    via_proxy = _peer(env["app"], "127.0.0.1")
    codes = [via_proxy.post("/api/neo/feed/v1/redeem", json={"invite": "nope"},
                            headers={"X-Forwarded-For": f"10.0.0.{i}, 198.51.100.7"}).status_code
             for i in range(12)]
    assert codes[-1] == 429


def test_redeem_limiter_ignores_xff_from_an_untrusted_peer(env):
    direct = _peer(env["app"], "203.0.113.9")
    codes = [direct.post("/api/neo/feed/v1/redeem", json={"invite": "nope"},
                         headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code
             for i in range(12)]
    assert codes[-1] == 429


def test_rate_key_buckets_ipv6_by_64():
    from neo.web.routes import neo_feed as r_feed

    assert r_feed._rate_key("2001:db8:1:2:aaaa::1") == r_feed._rate_key("2001:db8:1:2:bbbb::9")
    assert r_feed._rate_key("2001:db8:1:2::1") != r_feed._rate_key("2001:db8:1:3::1")
    assert r_feed._rate_key("::ffff:198.51.100.7") == "198.51.100.7"
    assert r_feed._rate_key("198.51.100.7") == "198.51.100.7"


def test_web_process_without_the_root_key_degrades_cleanly(tmp_path, monkeypatch):
    """The one-line installer keeps the instance key root:root 0600 (only the
    updater signs). A non-root process gets a FeedClientError, never a 500."""
    cl = fc.FeedClient(tmp_path / "d")
    cl.dir.mkdir(parents=True)
    cl.key_path.write_bytes(os.urandom(32))
    real = fc.safe_files.plain_bytes

    def denied(path, *a):
        if path == cl.key_path:
            raise PermissionError(13, "Permission denied")
        return real(path, *a)

    monkeypatch.setattr(fc.safe_files, "plain_bytes", denied)
    with pytest.raises(fc.FeedClientError, match="held by the updater"):
        cl._key()


# --- OS security updates ------------------------------------------

def test_updates_panel_carries_os_patch_state_for_admins_only(env, monkeypatch):
    from neo.core import os_patch
    monkeypatch.setattr(os_patch, "status", lambda fresh=False: {
        "supported": True, "security_pending": 2, "security_packages": ["nginx"],
        "problems": [{"code": "security_pending", "text": "x"}]})
    (env["tmp"] / "data" / "update-status.json").write_text(json.dumps(
        {"os_security": {"state": "done", "by": SUPER}}))
    monkeypatch.setattr(env["r_upd"], "turn_firewall", lambda: {"on": False, "why": "no nft"})
    assert _client(env["app"], MEMBER).get("/api/neo/updates").status_code == 403
    j = _client(env["app"], ADMIN).get("/api/neo/updates").json()
    assert j["turn_firewall"] == {"on": False, "why": "no nft"}
    j = j["os_patch"]
    assert j["security_pending"] == 2 and j["last_apply"]["state"] == "done"
    assert j["can_apply"] is False  # git checkout: no root updater to hand it to
    # never on the public probe
    assert "os_patch" not in _client(env["app"]).get("/healthz").text


def test_os_security_now_is_super_admin_only_and_queues_for_the_root_updater(env, monkeypatch):
    app = env["app"]
    assert _client(app, ADMIN).post("/api/neo/updates/os-security").status_code == 403
    c = _client(app, SUPER)
    monkeypatch.setattr(env["r_upd"], "_ROOT", env["tmp"] / "checkout")
    assert c.post("/api/neo/updates/os-security").status_code == 409
    rel = env["tmp"] / "release"
    rel.mkdir()
    (rel / "MANIFEST.json").write_text(json.dumps({"version": VERSION}))
    monkeypatch.setattr(env["r_upd"], "_ROOT", rel)
    assert c.post("/api/neo/updates/os-security").status_code == 200
    q = json.loads((env["tmp"] / "data" / "update-request.json").read_text())
    assert q["action"] == "os-security" and q["by"] == SUPER
    # one queued request at a time: never clobber a pending Neo install
    assert c.post("/api/neo/updates/os-security").status_code == 409


def _lane_env(env, monkeypatch, installed=True):
    monkeypatch.setattr(env["r_upd"], "_ROOT", env["tmp"] / "checkout")
    lane = env["tmp"] / "data" / "os-lane"
    unit = env["tmp"] / "neo-os-lane.path"
    if installed:
        lane.mkdir(parents=True, exist_ok=True)
        unit.write_text("[Path]\n")
    monkeypatch.setenv("NEO_OS_LANE_UNIT", str(unit))
    monkeypatch.delenv("NEO_OS_LANE_REQUEST", raising=False)
    return lane / "request.json"


def test_checkout_without_the_lane_explains_instead_of_queuing(env, monkeypatch):
    req = _lane_env(env, monkeypatch, installed=False)
    c = _client(env["app"], SUPER)
    r = c.post("/api/neo/updates/os-security")
    assert r.status_code == 409 and "os_lane_install.sh" in r.json()["detail"]
    r = c.post("/api/neo/updates/reboot", json={"confirm": "restart"})
    assert r.status_code == 409 and "sudo reboot" in r.json()["detail"]
    assert not req.exists()


def test_checkout_with_the_lane_queues_security_and_restart(env, monkeypatch):
    req = _lane_env(env, monkeypatch)
    c = _client(env["app"], SUPER)
    assert c.post("/api/neo/updates/os-security").status_code == 200
    assert json.loads(req.read_text())["action"] == "os-security"
    assert c.post("/api/neo/updates/reboot", json={"confirm": "restart"}).status_code == 409  # busy
    req.unlink()
    r = c.post("/api/neo/updates/reboot", json={"confirm": "restart"})
    assert r.status_code == 200
    q = json.loads(req.read_text())
    assert q["action"] == "reboot" and q["by"] == SUPER


def test_restart_needs_the_confirm_word_and_a_super_admin(env, monkeypatch):
    req = _lane_env(env, monkeypatch)
    assert _client(env["app"], SUPER).post("/api/neo/updates/reboot", json={}).status_code == 400
    assert _client(env["app"], SUPER).post("/api/neo/updates/reboot").status_code == 400
    r = _client(env["app"], MEMBER).post("/api/neo/updates/reboot", json={"confirm": "restart"})
    assert r.status_code in (401, 403)
    assert _client(env["app"]).post("/api/neo/updates/reboot", json={"confirm": "restart"}).status_code in (401, 403)
    assert not req.exists()


# --- restart + server boot status --------------------------------

def test_updates_panel_reports_boot_time_and_finished_restart(env, monkeypatch):
    from neo.core import os_patch
    monkeypatch.setattr(os_patch, "status", lambda fresh=False: {"supported": True})
    r_upd = env["r_upd"]
    now = time.time()
    monkeypatch.setattr(r_upd, "_boot_time", lambda n=None: now - 120)
    monkeypatch.setattr(r_upd, "_process_start", lambda b: now - 90)
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 160))
    (env["tmp"] / "data" / "update-status.json").write_text(json.dumps(
        {"reboot": {"state": "rebooting", "by": SUPER, "at": at}}))
    j = _client(env["app"], SUPER).get("/api/neo/updates").json()
    lr = j["os_patch"]["last_reboot"]
    assert lr["state"] == "done" and lr["by"] == SUPER and 65 <= lr["offline_s"] <= 75
    srv = j["os_patch"]["server"]
    assert srv["boot_at"].endswith("Z") and 115 <= srv["uptime_s"] <= 125
    # admins (not super) see the result but not who asked
    j = _client(env["app"], ADMIN).get("/api/neo/updates").json()
    assert j["os_patch"]["last_reboot"]["state"] == "done"
    assert "by" not in j["os_patch"]["last_reboot"] and "by" not in j["status"]["reboot"]
    # the file itself is untouched (root owns it; the web process only reads)
    assert json.loads((env["tmp"] / "data" / "update-status.json").read_text())["reboot"]["state"] == "rebooting"


def test_the_enrollment_is_never_written_through_a_link(tmp_path):
    """The installer enrolls as root, in a folder of the account Neo runs as."""
    cl = fc.FeedClient(tmp_path / "d")
    cl.dir.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    for name in ("instance.tmp", "instance.json", "instance.json.tmp"):
        (cl.dir / name).symlink_to(victim)
    cl._write_meta({"instance_id": "i1"})
    assert victim.read_text() == "keep" and victim.stat().st_mode & 0o777 != 0o640
    assert not cl.meta_path.is_symlink() and cl.meta()["instance_id"] == "i1"
    assert cl.meta_path.stat().st_mode & 0o777 == 0o640

    other = tmp_path / "other"
    other.mkdir(mode=0o755)
    linked = fc.FeedClient(tmp_path / "e")
    linked.dir.parent.mkdir()
    linked.dir.symlink_to(other)
    for write in (lambda: linked._write_meta({}), linked.public_key):
        with pytest.raises(OSError):
            write()
    assert not list(other.iterdir()) and other.stat().st_mode & 0o777 == 0o755
