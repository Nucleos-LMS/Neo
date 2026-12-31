"""allow_neo_mods (org setting) — Neo onboarding, workstream D.

Off by default on a FRESH install; ON for a migrated (pre-Neo) install. When
off, Neo's own code is guarded for EVERY requester, super admins included:
the workspace guard installs, the external tool loop runs GUARDED, and the
selfmod routes that ship or resolve a change refuse.
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "neo" / "core"))

from neo.core import org_config as oc  # noqa: E402
from neo.core import workspace_guard as wg  # noqa: E402
from neo.core.storage import Store  # noqa: E402

ADMIN = "boss@example.net"
MEMBER = "pat@example.net"


def _store(tmp_path, monkeypatch, *, migrated: bool):
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    db = tmp_path / "state.db"
    s = Store(db)
    for email, role in ((ADMIN, "super_admin"), (MEMBER, "member")):
        s.upsert_user(email, email.split("@")[0], "invite")
        s.set_user_role(email, role)
    # Classify the install as the box would: an org_kv created on a DB that
    # already has users is "migrated", one created before any user is "fresh".
    c = sqlite3.connect(db)
    c.execute("DROP TABLE IF EXISTS org_kv")
    if not migrated:
        c.execute("ALTER TABLE users RENAME TO users_hold")
    c.commit()
    oc._clear_cache()
    oc.ensure_table(db=s)
    if not migrated:
        c.execute("ALTER TABLE users_hold RENAME TO users")
        c.commit()
    c.close()
    oc._clear_cache()
    return s


@pytest.fixture()
def fresh(tmp_path, monkeypatch):
    return _store(tmp_path, monkeypatch, migrated=False)


@pytest.fixture()
def migrated(tmp_path, monkeypatch):
    return _store(tmp_path, monkeypatch, migrated=True)


def _guarded(ws: Path) -> bool:
    return (ws / ".claude" / "echo_guard.marker").exists()


# ------------------------------------------------------------ the defaults

def test_fresh_install_defaults_off(fresh):
    assert oc.install_kind(db=fresh) == "fresh"
    assert wg.mods_allowed(fresh) is False


def test_migrated_install_keeps_it_on(migrated):
    assert oc.install_kind(db=migrated) == "migrated"
    assert wg.mods_allowed(migrated) is True


# ------------------------------------------------------- workspace guard

def test_off_guards_even_a_super_admin(fresh, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    assert wg.ensure_workspace_guard(ws, owner_email=ADMIN, store=fresh,
                                     requester_email=ADMIN) is True
    assert _guarded(ws)
    deny = json.loads((ws / ".claude" / "settings.json").read_text())
    assert any("echobot-selfmod" in d for d in deny["permissions"]["deny"])
    pre = wg.guard_preamble(ADMIN, 7, store=fresh)
    assert "Let Neo change itself" in pre and "change request" not in pre.lower()


def test_on_lets_a_super_admin_through_and_still_guards_members(fresh, tmp_path):
    oc.set("allow_neo_mods", True, db=fresh)
    a, m = tmp_path / "a", tmp_path / "m"
    a.mkdir(), m.mkdir()
    assert wg.ensure_workspace_guard(a, owner_email=ADMIN, store=fresh,
                                     requester_email=ADMIN) is False
    assert wg.ensure_workspace_guard(m, owner_email=MEMBER, store=fresh,
                                     requester_email=MEMBER) is True


def test_turning_it_off_reinstalls_the_guard_on_the_next_turn(migrated, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    assert not wg.ensure_workspace_guard(ws, owner_email=ADMIN, store=migrated,
                                         requester_email=ADMIN)
    oc.set("allow_neo_mods", False, db=migrated)
    assert wg.ensure_workspace_guard(ws, owner_email=ADMIN, store=migrated,
                                     requester_email=ADMIN)


def test_member_preamble_is_unchanged_by_the_setting(fresh):
    assert "change request" in wg.guard_preamble(MEMBER, 7, store=fresh).lower()


# -------------------------------------------------------- external tools

def test_external_loop_guards_a_super_admin_when_off(fresh, monkeypatch):
    from neo.core import agent_loop as al
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    assert al.tool_policy(ADMIN, fresh) == al.GUARDED
    oc.set("allow_neo_mods", True, db=fresh)
    assert al.tool_policy(ADMIN, fresh) == al.OPEN
    assert al.tool_policy(MEMBER, fresh) == al.GUARDED


# --------------------------------------------------------- selfmod routes

def _req(store):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(store=store)),
                           session={"user": {"email": ADMIN}})


def test_selfmod_shipping_refused_when_off(fresh, monkeypatch):
    from neo.web.routes import selfmod
    monkeypatch.setattr(selfmod, "_require_super_admin", lambda r: (ADMIN, None))
    email, err = selfmod._require_mod_shipper(_req(fresh))
    assert email is None and err.status_code == 403
    assert json.loads(err.body)["error"] == "neo_mods_disabled"
    oc.set("allow_neo_mods", True, db=fresh)
    assert selfmod._require_mod_shipper(_req(fresh)) == (ADMIN, None)


def test_every_shipping_route_goes_through_the_mods_gate():
    src = (ROOT / "neo" / "web" / "routes" / "selfmod.py").read_text()
    for route in ("/promote", "/stage", "/promote_batch", "/resolve"):
        m = re.search(r'@router\.post\("%s"\)\n(?:.*\n){0,25}?.*?(_require_\w+)\(request\)'
                      % re.escape(route), src)
        assert m and m.group(1) == "_require_mod_shipper", route
