"""Slack scope: whoever messages Neo in Slack gets exactly what THEIR Neo
account gives them, never the owner's.

The open-source rule: "someone would only have access to what their Neo user
account would give them access to." Made-up org Zephyr (zephyr.example):
owner Ada (UADA), active members Ben (UBEN) and Cy (UCY), plus accounts that
must never run a turn. Fake Slack, temp database and credentials dir; nothing
real is read, sent or restarted.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from neo.tests.test_slack_unified_submit import bot, turn  # noqa: F401  (fixtures)

ADA, BEN, CY = "ada@zephyr.example", "ben@zephyr.example", "cy@zephyr.example"
PROFILES = {
    "UADA": {"real_name": "Ada Owner", "profile": {"email": ADA}, "team_id": "T0Z"},
    "UBEN": {"real_name": "Ben Member", "profile": {"email": BEN}, "team_id": "T0Z"},
    "UCY": {"real_name": "Cy Member", "profile": {"email": CY}, "team_id": "T0Z"},
    "UNEW": {"real_name": "Nobody New", "profile": {"email": "new@zephyr.example"}, "team_id": "T0Z"},
    "UGUEST": {"real_name": "Gina", "profile": {"email": "gina@zephyr.example"}, "team_id": "T0Z",
               "is_restricted": True},
    "UGONE": {"real_name": "Gone", "profile": {"email": "gone@zephyr.example"}, "team_id": "T0Z",
              "deleted": True},
}


class FakeSlack:
    token = "xoxb-zeph"

    def __init__(self, profiles=None, fail=False):
        self.profiles, self.fail = profiles or PROFILES, fail

    def users_info(self, user):
        if self.fail or user not in self.profiles:
            raise RuntimeError("slack_down" if self.fail else "user_not_found")
        return {"user": dict(self.profiles[user], id=user)}

    def auth_test(self):
        return {"team_id": "T0Z", "user_id": "U0ZBOT"}

    def conversations_members(self, **kw):
        return {"members": ["U0ZBOT", "UBEN"]}      # solo room: unconditional

    def chat_postMessage(self, **kw):
        return {"ok": True, "ts": "1.0"}


@pytest.fixture()
def org(turn, monkeypatch, tmp_path):
    """Zephyr: users table in the turn's temp store; fake Slack for identity."""
    from neo.channels.slack import access, slack_api
    from neo.core import identity
    b, store = turn.bot, turn.store
    con = sqlite3.connect(store.db_path)
    for e, role, prim in ((ADA, "owner", 1), (BEN, "member", 0), (CY, "member", 0)):
        con.execute("INSERT OR IGNORE INTO users (id,email,name,role,is_primary,created_at)"
                    " VALUES (?,?,?,?,?,1)", (e, e, e.split("@")[0], role, prim))
    con.commit(); con.close()
    fake = FakeSlack()
    access.reset()
    monkeypatch.setenv("NEO_STATE_DB", str(store.db_path))
    monkeypatch.setenv("ALLOWED_USER_IDS", "")
    monkeypatch.setattr(b, "ALLOWED_USERS", set())
    monkeypatch.setattr(b, "OWNER_USER_IDS", {"UADA"})
    monkeypatch.setattr(slack_api, "_OWNER_IDS", {"UADA"})
    monkeypatch.setattr(slack_api, "_client", lambda: fake)
    monkeypatch.setattr(slack_api, "_DISPLAY_CACHE", {})
    monkeypatch.setattr(slack_api, "_EMAIL_CACHE", {})
    monkeypatch.setattr(identity, "_owner_slack_ids", lambda: {"UADA"})
    monkeypatch.setattr(identity, "_primary", lambda: ADA)
    from neo.domain import org_people
    monkeypatch.setattr(org_people, "primary_email", lambda **k: ADA)
    from neo.core import org_config
    monkeypatch.setattr(org_config, "primary_user_email", lambda **k: ADA)
    monkeypatch.setattr(b, "_resolve_requester_email",
                        lambda uid: identity.resolve_identity(slack_user_id=uid, store=store))
    monkeypatch.setattr(b, "_acl_client", lambda: fake)
    prompts = []
    monkeypatch.setattr(b, "build_slack_prompt", lambda **kw: (prompts.append(kw), "SYS")[1])
    turn.prompts, turn.fake = prompts, fake
    return turn


def _say(org, user, *, ts, thread=None, channel="D0Z1", ctype="im", text="hi"):
    ev = {"type": "message", "channel": channel, "channel_type": ctype, "user": user,
          "text": text, "ts": ts, "team": "T0Z"}
    if thread:
        ev["thread_ts"] = thread
    org.bot._process(ev, org.fake)
    return ev


def _who_runs(org, thread_ts):
    """Who the brain turn runs as: what runner.run resolves for this task
    (the identity every wrapper, vault read and store scope keys on)."""
    from neo.core import runner
    tn = org.store.get_task_by_thread(thread_ts)["task_number"] if hasattr(
        org.store, "get_task_by_thread") else _task_for(org, thread_ts)
    ws = org.bot.WORKSPACE_BASE / f"t{tn}"
    guarded, req = runner._install_self_mod_guard(ws, store=org.store, task_number=tn)
    return tn, req


def _task_for(org, thread_ts):
    con = sqlite3.connect(org.store.db_path)
    try:
        return con.execute("select task_number from tasks where local_task_id=?",
                           (thread_ts,)).fetchone()[0]
    finally:
        con.close()


# ---- 1. a member's turn runs as THEM -------------------------------------
def test_member_dm_task_is_owned_and_run_as_the_member_not_the_owner(org):
    _say(org, "UBEN", ts="1790000001.000001")
    tn, req = _who_runs(org, "1790000001.000001")
    assert org.store.get_task(tn)["owner_email"] == BEN
    assert req == BEN, f"turn must run as Ben, ran as {req!r}"
    assert req not in (ADA, None)


def test_member_turn_loads_the_members_skills_not_the_owners(org):
    _say(org, "UBEN", ts="1790000002.000001")
    users = {p.get("user") for p in org.prompts}
    assert ADA not in users and "ada" not in users, "Ben's prompt must not compose Ada's skills"
    assert any(u and BEN in str(u) for u in users), f"expected Ben's skill user, got {users}"


def test_owner_still_runs_as_owner(org):
    _say(org, "UADA", ts="1790000003.000001")
    tn, req = _who_runs(org, "1790000003.000001")
    assert req == ADA and org.store.get_task(tn)["owner_email"] == ADA


# ---- 2. two people, one shared thread: each acts as themselves -----------
def test_two_people_in_one_thread_each_act_as_themselves(org):
    t = "1790000004.000001"
    _say(org, "UBEN", ts=t, channel="G0ROOM", ctype="group")
    _, r1 = _who_runs(org, t)
    _say(org, "UCY", ts="1790000004.000002", thread=t, channel="G0ROOM", ctype="group")
    _, r2 = _who_runs(org, t)
    _say(org, "UBEN", ts="1790000004.000003", thread=t, channel="G0ROOM", ctype="group")
    _, r3 = _who_runs(org, t)
    _say(org, "UADA", ts="1790000004.000004", thread=t, channel="G0ROOM", ctype="group")
    _, r4 = _who_runs(org, t)
    assert (r1, r2, r3, r4) == (BEN, CY, BEN, ADA)


# ---- 3. a member cannot read the owner's data ----------------------------
def test_member_scoped_store_cannot_see_owners_tasks(org):
    owner_tn, _ = org.store.get_or_create_task(
        thread_ts="1790000005.1", session_uuid="s", conversation_id="D0A",
        local_task_id="1790000005.1", user_message="ada private", now=1,
        task_kind="dm_claude", owner_email=ADA)
    ben = org.store.for_owner(BEN) if hasattr(org.store, "for_owner") else None
    assert ben is not None
    assert ben.get_task(owner_tn) is None
    assert owner_tn not in ben.get_tasks([owner_tn])


@pytest.fixture()
def vault(monkeypatch, tmp_path, org):
    creds = tmp_path / "creds"; creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    con = sqlite3.connect(org.store.db_path)
    con.execute("CREATE TABLE IF NOT EXISTS connection_sharing (slug TEXT PRIMARY KEY, policy TEXT)")
    con.commit(); con.close()
    (creds / "readai_token.json").write_text(json.dumps({"access_token": "ADA-ORG-SECRET"}))
    from neo.core import connections
    monkeypatch.setattr(connections, "_primary", lambda: ADA)
    return connections


def test_member_gets_no_owner_credential_under_default_sharing(vault):
    g = vault.credentials_for(BEN, "readai")
    assert g.token_path is None or not g.available


@pytest.mark.parametrize("who", ["unverified:ben member", "user-UBEN", "unverified:Nobody New"])
def test_unverified_slack_requester_never_gets_owner_credentials(vault, who):
    """A Slack sender we could not tie to an account used to resolve to
    'nobody' and fail OPEN to the primary user's org credential."""
    g = vault.credentials_for(who, "readai")
    assert g.token_path is None, f"{who!r} was handed the owner's credential"


# ---- 4. who gets in: ACL denials never run as the owner ------------------
def _dispatches(org, monkeypatch, user, *, ctype="im", channel="D0Z1", ts="1790000006.000001"):
    got = []
    monkeypatch.setattr(org.bot, "_try_claim_event", lambda *a, **k: True)
    monkeypatch.setattr(org.bot, "_stamp_event_received", lambda *a, **k: None)
    monkeypatch.setattr(org.bot, "_is_solo_channel", lambda *a, **k: True)

    class _T:
        def __init__(self, target=None, args=(), **kw): self.args = args
        def start(self): got.append(self.args[0].get("user"))
    monkeypatch.setattr(org.bot.threading, "Thread", _T)
    ev = {"type": "message", "channel": channel, "channel_type": ctype, "user": user,
          "text": "hi", "ts": ts, "team": "T0Z"}
    org.bot.on_message(ev, org.fake, lambda *a, **k: None)
    return got


@pytest.mark.parametrize("ctype", ["im", "mpim", "group"])
@pytest.mark.parametrize("user", ["UNEW", "UGUEST", "UGONE", "UMISSING"])
def test_unmatched_guest_deactivated_never_dispatch(org, monkeypatch, user, ctype):
    assert _dispatches(org, monkeypatch, user, ctype=ctype) == []


@pytest.mark.parametrize("ctype", ["im", "mpim", "group"])
def test_slack_lookup_error_is_denied_not_owner(org, monkeypatch, ctype):
    org.fake.fail = True
    assert _dispatches(org, monkeypatch, "UBEN", ctype=ctype) == []


@pytest.mark.parametrize("ctype", ["im", "mpim", "group"])
def test_active_member_dispatches(org, monkeypatch, ctype):
    assert _dispatches(org, monkeypatch, "UBEN", ctype=ctype) == ["UBEN"]


def test_member_removed_mid_thread_is_denied_on_the_next_message(org, monkeypatch):
    assert _dispatches(org, monkeypatch, "UBEN", ts="1790000007.000001") == ["UBEN"]
    con = sqlite3.connect(org.store.db_path)
    con.execute("DELETE FROM users WHERE email=?", (BEN,)); con.commit(); con.close()
    assert _dispatches(org, monkeypatch, "UBEN", ts="1790000007.000002") == []


def test_member_downgraded_to_guest_loses_org_credentials_next_message(org, vault):
    con = sqlite3.connect(org.store.db_path)
    con.execute("UPDATE users SET role='guest' WHERE email=?", (BEN,)); con.commit(); con.close()
    g = vault.credentials_for(BEN, "readai")
    assert g.token_path is None


# ---- 5. blank / missing sender ids: nothing runs, nothing is granted ----------
@pytest.mark.parametrize("ctype", ["im", "mpim", "group"])
@pytest.mark.parametrize("user", [None, "", "   ", "U0BOT0"])
def test_blank_or_missing_sender_never_dispatches(org, monkeypatch, user, ctype):
    assert _dispatches(org, monkeypatch, user, ctype=ctype) == []


@pytest.mark.parametrize("who", [None, "", "unverified:", "user-UNEW"])
def test_unresolved_slack_requester_gets_nothing_from_any_app(vault, who):
    for app in ("readai", "slack", "clickup", "github"):
        g = vault.credentials_for(who, app)
        assert g.token_path is None and g.deny_reason, (who, app)
