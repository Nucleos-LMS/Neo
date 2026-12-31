"""App scratch space: an org-wide cap + an optional per-app size.

A private-network service app's declared scratch paths are RAM-backed tmpfs.
They were a hard-coded 256m each; an app whose download unpacks bigger hit
ENOSPC. Now:

 * org setting ``app_scratch_max_mb`` (super admin; default 256 = today's
   behaviour; 64..4096) caps EACH scratch path,
 * ``private_network.scratch_mb`` lets a record ask for a size, never above
   the cap,
 * app_private_net renders ECHO_PNET_SCRATCH_MB and the launcher mounts each
   path with size=<N>m (clamped again, default 256 on junk).

Paths are relative to this file (the gate runs the suite in a detached
worktree).
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import sqlite3
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for _p in (str(ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.domain import app_private_net as P                        # noqa: E402
from neo.domain import app_private_net_launcher as L               # noqa: E402

SUPER = "super@example.com"
ADMIN = "admin@example.com"
HOST = "gw.example.com"
PN = {"tun": True, "allow": [HOST, "10.20.0.0/24"], "scratch": ["/opt/acme"]}
SPEC = {"slug": "scratchy", "display_name": "Scratchy", "kind": "service",
        "identity_mode": "org", "start_command": "python3 app.py",
        "runtime_image": {"distro": "ubuntu", "suite": "noble", "packages": []},
        "private_network": PN}
NET = {"hosts": {HOST: ["203.0.113.7"]}, "endpoints": [["203.0.113.7", 443]]}


# ------------------------------------------------------------ org setting --

@pytest.fixture()
def store(tmp_path):
    from neo.core import storage
    return storage.Store.system(tmp_path / "state.db", reason="scratch setting test")


def test_setting_defaults_to_todays_256(store):
    assert store.get_org_settings()["app_scratch_max_mb"] == 256


def test_setting_round_trips_and_validates(store):
    assert store.set_app_scratch_max_mb(1024)["app_scratch_max_mb"] == 1024
    for bad in (63, 4097, 0, -1, "1024", 1024.0, True, None):
        with pytest.raises(ValueError):
            store.set_app_scratch_max_mb(bad)
    assert store.get_org_settings()["app_scratch_max_mb"] == 1024
    assert store.set_app_scratch_max_mb(64)["app_scratch_max_mb"] == 64
    assert store.set_app_scratch_max_mb(4096)["app_scratch_max_mb"] == 4096


def test_constants_agree_everywhere():
    from neo.core import storage
    from neo.domain import org_apps
    for mod_vals in ((storage.APP_SCRATCH_DEFAULT_MB, storage.APP_SCRATCH_MIN_MB,
                      storage.APP_SCRATCH_MAX_MB),
                     (L.SCRATCH_DEFAULT_MB, L.SCRATCH_MIN_MB, L.SCRATCH_MAX_MB)):
        assert mod_vals == (org_apps.APP_SCRATCH_DEFAULT_MB,
                            org_apps.APP_SCRATCH_MIN_MB, org_apps.APP_SCRATCH_MAX_MB)


# ------------------------------------------------------------- the route --

class _Req:
    def __init__(self, email, store, body):
        self.session = {"user": {"email": email}}
        self.app = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
        self._body = body

    async def json(self):
        return self._body


@pytest.fixture()
def org_route(store):
    for email, role in ((SUPER, "super_admin"), (ADMIN, "admin")):
        store.upsert_user(email)
        store.set_user_role(email, role)
    from neo.web.routes import org as O
    return O


def test_super_admin_sets_the_cap_over_the_api(org_route, store):
    r = asyncio.run(org_route.patch_settings(
        _Req(SUPER, store, {"app_scratch_max_mb": 1024})))
    assert r.status_code == 200
    assert json.loads(r.body)["app_scratch_max_mb"] == 1024


def test_admin_cannot_set_the_cap_and_nothing_else_in_that_patch_lands(org_route, store):
    r = asyncio.run(org_route.patch_settings(
        _Req(ADMIN, store, {"app_scratch_max_mb": 2048, "allow_all_signins": True})))
    assert r.status_code == 403
    s = store.get_org_settings()
    assert s["app_scratch_max_mb"] == 256 and s["allow_all_signins"] is False


def test_api_refuses_out_of_range(org_route, store):
    for bad in (32, 5000, "big", None):
        r = asyncio.run(org_route.patch_settings(
            _Req(SUPER, store, {"app_scratch_max_mb": bad})))
        assert r.status_code == 400, bad
    assert store.get_org_settings()["app_scratch_max_mb"] == 256


# -------------------------------------------------- per-app + the clamp --

@pytest.fixture()
def org_apps_db(monkeypatch, tmp_path):
    db = tmp_path / "pnet.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    from neo.domain import org_apps
    importlib.reload(org_apps)
    return org_apps, db


def test_record_scratch_mb_validation(org_apps_db):
    oa, _ = org_apps_db
    assert oa.validate_private_network({**PN, "scratch_mb": 512}) == []
    for bad in (63, 4097, "512", True, 512.5):
        assert any("scratch_mb" in e for e in
                   oa.validate_private_network({**PN, "scratch_mb": bad})), bad
    no_paths = {k: v for k, v in PN.items() if k != "scratch"}
    assert any("needs at least one" in e for e in
               oa.validate_private_network({**no_paths, "scratch_mb": 512}))


def test_org_cap_reads_default_without_db_or_column(org_apps_db):
    oa, db = org_apps_db
    assert oa.app_scratch_max_mb() == 256
    assert not db.exists(), "reading the setting must not mint a state.db"
    sqlite3.connect(db).execute(
        "CREATE TABLE org_settings (id INTEGER PRIMARY KEY)").connection.commit()
    assert oa.app_scratch_max_mb() == 256          # db predates the column


def test_org_cap_reads_the_stored_setting(org_apps_db):
    oa, db = org_apps_db
    from neo.core import storage
    storage.Store.system(db, reason="scratch test").set_app_scratch_max_mb(1024)
    assert oa.app_scratch_max_mb() == 1024


def test_effective_size_is_capped_by_the_org(org_apps_db):
    oa, _ = org_apps_db
    assert oa.effective_scratch_mb(PN, 256) == 256             # unset -> cap
    assert oa.effective_scratch_mb(PN, 1024) == 1024
    assert oa.effective_scratch_mb({**PN, "scratch_mb": 512}, 1024) == 512
    assert oa.effective_scratch_mb({**PN, "scratch_mb": 2048}, 1024) == 1024
    assert oa.effective_scratch_mb({**PN, "scratch_mb": 2048}, 256) == 256


def test_scratch_mb_change_needs_a_fresh_approval(org_apps_db):
    oa, _ = org_apps_db
    conn = oa._conn()
    conn.execute("CREATE TABLE IF NOT EXISTS users ("
                 " email TEXT PRIMARY KEY, role TEXT, is_primary INTEGER)")
    conn.executemany("INSERT OR REPLACE INTO users VALUES (?, ?, 0)",
                     [(SUPER, "super_admin"), (ADMIN, "admin")])
    conn.commit()
    conn.close()
    old = dict(PN)
    new = {**PN, "scratch_mb": 1024}
    approval = {"sha256": oa.private_network_hash(old), "approved_by": SUPER}
    # Same value under a valid approval: anyone who can edit may keep it.
    assert oa.private_network_change_blockers(old, actor=ADMIN, pn_old=old,
                                              approval=approval) == []
    # scratch_mb is part of the pinned value: a change needs a super admin.
    assert oa.private_network_change_blockers(new, actor=ADMIN, pn_old=old,
                                              approval=approval) != []
    assert oa.private_network_change_blockers(new, actor=SUPER, pn_old=old,
                                              approval=approval) == []


# ------------------------------------------------------- unit env render --

def test_unit_env_carries_the_effective_size(org_apps_db):
    env = P.launcher_env(SPEC, net=NET, port=9100, egress_port=9200,
                         scratch_max_mb=1024)
    assert env["ECHO_PNET_SCRATCH_MB"] == "1024"
    spec = {**SPEC, "private_network": {**PN, "scratch_mb": 512}}
    assert P.launcher_env(spec, net=NET, port=9100, egress_port=9200,
                          scratch_max_mb=1024)["ECHO_PNET_SCRATCH_MB"] == "512"
    # No explicit cap -> reads the (unset) org setting -> today's 256.
    assert P.launcher_env(SPEC, net=NET, port=9100,
                          egress_port=9200)["ECHO_PNET_SCRATCH_MB"] == "256"


# -------------------------------------------------------------- launcher --

class _MountLog:
    def __init__(self):
        self.mounts: list[tuple] = []

    def mount(self, src, target, fstype, flags, data=None):
        self.mounts.append((target, fstype, data))


def _cfg(**over):
    env = P.launcher_env(SPEC, net=NET, port=9100, egress_port=9200,
                         scratch_max_mb=1024)
    env["PORT"] = "9100"
    env.update(over)
    return L.Config(env)


@pytest.mark.parametrize("raw,want", [
    ("1024", 1024), ("512", 512), (None, 256), ("", 256), ("junk", 256),
    ("10", 64), ("99999", 4096)])
def test_launcher_reads_and_clamps_the_size(raw, want):
    over = {} if raw is None else {"ECHO_PNET_SCRATCH_MB": raw}
    env = P.launcher_env(SPEC, net=NET, port=9100, egress_port=9200,
                         scratch_max_mb=1024)
    env["PORT"] = "9100"
    if raw is None:
        env.pop("ECHO_PNET_SCRATCH_MB")
    env.update(over)
    assert L.Config(env).scratch_mb == want


def test_setup_fs_mounts_each_scratch_path_with_the_size(monkeypatch, tmp_path):
    monkeypatch.setattr(L, "SCRATCH", str(tmp_path / "pnet"))
    monkeypatch.setattr(L.shutil, "copytree",
                        lambda src, dst, **kw: os.makedirs(dst, exist_ok=True))
    cfg = _cfg(ECHO_PNET_SCRATCH="/opt/acme,/srv/acme-data")
    s = _MountLog()
    L.setup_fs(cfg, s)
    scratch = {t: d for t, f, d in s.mounts if t in ("/opt/acme", "/srv/acme-data")}
    assert scratch == {"/opt/acme": "mode=0755,size=1024m",
                       "/srv/acme-data": "mode=0755,size=1024m"}
    # The /etc copy and /var/log stay at their own fixed sizes.
    assert (str(tmp_path / "pnet"), "tmpfs", "mode=0700,size=64m") in s.mounts
    if os.path.isdir("/var/log"):
        assert ("/var/log", "tmpfs", "mode=0755,size=32m") in s.mounts
