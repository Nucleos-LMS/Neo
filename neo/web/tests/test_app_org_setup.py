"""An app set up for the whole org from the screen alone: Slack's keys are
checked with Slack and saved by a super admin, replaced, refused; the app is
removed and added back; a member never sees a key field, and a request for
access names only people who really heard about it."""
from __future__ import annotations

import json
import logging
import subprocess

import pytest

from .slack_stand_in import CLIENT, OTHER_CLIENT, Slack
from .test_setup_wizard import (MEMBER, SUPER, _login, app,  # noqa: F401
                                client, creds)

BOT, APP = "xoxb-right", "xapp-1-A0NEO-right"
RIGHT = {"bot_token": BOT, "app_token": APP,
         "client_id": CLIENT[0], "client_secret": CLIENT[1]}
URL = "/api/setup/slack/credentials"


@pytest.fixture(params=["vault_off", "vault_on"])
def vault_state(request, creds):  # noqa: F811
    """A fresh install has the master key and no vault flag; a server where
    the vault was turned on has both. The screen works on either."""
    from cryptography.fernet import Fernet
    (creds / "vault_master.key").write_bytes(Fernet.generate_key())
    if request.param == "vault_on":
        (creds / "vault_enabled.flag").write_text("")
    return request.param


@pytest.fixture
def slack(monkeypatch):
    from neo.channels.slack import apps
    from neo.core import public_http
    from neo.domain.app_plugins.slack import org_keys
    for v in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_NEO_BOT_TOKEN",
              "SLACK_NEO_APP_TOKEN", "NEO_SLACK_DISABLE_ECHO"):
        monkeypatch.delenv(v, raising=False)
    s = Slack()
    monkeypatch.setattr(public_http, "open_same_host", s.reach)
    monkeypatch.setattr(org_keys, "service_on", lambda: True)
    apps.clear_unusable()
    apps._verdicts.clear()
    yield s
    s.close()


@pytest.fixture
def admin(client, app, vault_state, slack):  # noqa: F811
    _login(client, app, SUPER, role="super_admin")
    return client


def _row(client):  # noqa: F811
    return next(r for r in client.get("/api/setup/status").json()["rows"]
                if r["slug"] == "slack")


def _keys():
    from neo.domain import org_setup
    return org_setup.values_now("slack")


def test_an_admin_sets_slack_up_from_the_screen(admin, creds, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    row = _row(admin)
    assert row["ready"] is False
    assert [f["key"] for f in row["recipe"]["fields"]] == [
        "bot_token", "app_token", "client_id", "client_secret"]
    assert "neo.env" not in json.dumps(row)
    assert admin.get("/api/connect/slack").json()["org_setup"]["state"] == "needs_setup"

    r = admin.post(URL, json=RIGHT)
    assert r.status_code == 200, r.text
    b = r.json()
    assert (b["workspace"], b["bot"], b["ready"], b["missing"]) == ("Acme", "neo", True, [])
    assert "within about a minute" in b["next"]
    assert _keys() == {"bot": BOT, "app": APP}
    row = _row(admin)
    assert row["ready"] and row["configured"]
    d = admin.get("/api/connect/slack").json()
    assert d["org_setup"]["state"] == "ready" and d["org_setup"]["can_manage"]
    assert d["provider_ready"] is True
    assert any(m["type"] == "oauth" and m["status"] != "unavailable" for m in d["methods"])
    # never shown again, never logged, never readable on disk
    everything = r.text + json.dumps(row) + json.dumps(d) + caplog.text
    for secret in (BOT, APP, CLIENT[1]):
        assert secret not in everything
    for f in creds.iterdir():
        if f.name != "slack_oauth_client.json":
            assert BOT.encode() not in f.read_bytes(), f.name


@pytest.mark.parametrize("change, says", [
    ({"bot_token": "xoxb-wrong"}, "does not know this key"),
    ({"bot_token": "xoxb-revoked"}, "revoked"),
    ({"bot_token": "xoxb-uninstalled"}, "removed from its workspace"),
    ({"bot_token": "xoxp-person"}, "does not start with xoxb-"),
    ({"bot_token": "xoxb-a b"}, "without spaces"),
    ({"app_token": "xapp-1-A0NEO-wrong"}, "App-Level Token"),
    ({"app_token": "xapp-1-A0NEO-noscope"}, "connections:write"),
    ({"app_token": "xapp-1-A0TWO-second"}, "two different Slack apps"),
    ({"client_id": CLIENT[0], "client_secret": "c" * 32}, "does not belong"),
    ({"client_id": "1234567890.2222222222", "client_secret": "c" * 32}, "does not know this Client ID"),
    ({"client_id": OTHER_CLIENT[0]}, "belong together"),
    ({}, "at least one key"),
])
def test_a_wrong_key_is_refused_and_changes_nothing(admin, creds, change, says):  # noqa: F811
    assert admin.post(URL, json=RIGHT).status_code == 200
    before = (_keys(), (creds / "slack_oauth_client.json").read_bytes())
    r = admin.post(URL, json=change)
    assert r.status_code == 422, r.text
    assert says in " ".join(r.json()["errors"])
    for v in change.values():
        if v.startswith("xoxb-") or v == "c" * 32:
            assert v not in r.text
    assert (_keys(), (creds / "slack_oauth_client.json").read_bytes()) == before


def test_another_workspace_needs_a_clear_yes(admin):
    assert admin.post(URL, json=RIGHT).status_code == 200
    move = {"bot_token": "xoxb-elsewhere", "app_token": "xapp-1-A0ELSE-elsewhere"}
    r = admin.post(URL, json=move)
    assert r.status_code == 422
    assert r.json()["other_workspace"] == {"from": "Acme", "to": "Other Co"}
    assert _keys()["bot"] == BOT
    r = admin.post(URL, json={**move, "allow_other_workspace": True})
    assert r.status_code == 200 and r.json()["workspace"] == "Other Co"
    assert _keys()["bot"] == "xoxb-elsewhere"


def test_the_workspace_is_remembered_when_the_old_key_died(admin, slack):
    assert admin.post(URL, json=RIGHT).status_code == 200
    slack.dead[BOT] = "token_revoked"
    r = admin.post(URL, json={"bot_token": "xoxb-elsewhere",
                              "app_token": "xapp-1-A0ELSE-elsewhere"})
    assert r.status_code == 422 and r.json()["other_workspace"]["from"] == "Acme"


def test_replace_key_takes_both_new_tokens(admin):
    assert admin.post(URL, json=RIGHT).status_code == 200
    r = admin.post(URL, json={"bot_token": "xoxb-second", "app_token": "xapp-1-A0TWO-second"})
    assert r.status_code == 200, r.text
    assert _keys() == {"bot": "xoxb-second", "app": "xapp-1-A0TWO-second"}


def test_slack_not_answering_changes_nothing(admin, slack):
    slack.down = True
    r = admin.post(URL, json=RIGHT)
    assert r.status_code == 422 and "could not reach Slack" in r.json()["errors"][0]
    assert _keys() == {"bot": "", "app": ""}


def test_a_save_that_breaks_half_way_puts_everything_back(admin, creds, monkeypatch):  # noqa: F811
    from neo.web.routes import setup
    assert admin.post(URL, json=RIGHT).status_code == 200
    before = (_keys(), (creds / "slack_oauth_client.json").read_bytes())
    real, n = setup._atomic_write_0600, []

    def broken(path, blob):
        n.append(1)
        if len(n) == 1:
            raise OSError("disk full")
        real(path, blob)
    monkeypatch.setattr(setup, "_atomic_write_0600", broken)
    r = admin.post(URL, json={"bot_token": "xoxb-second", "app_token": "xapp-1-A0TWO-second",
                              "client_id": OTHER_CLIENT[0], "client_secret": OTHER_CLIENT[1]})
    assert r.status_code == 500 and "still in use" in r.json()["errors"][0]
    assert (_keys(), (creds / "slack_oauth_client.json").read_bytes()) == before


def test_the_settings_client_is_replaced_too(admin):
    """An org whose Slack sign-in client lives in Settings: that one wins over
    the file, so a new pair saved only in the file would never be used."""
    from neo.core import app_secrets, org_config
    from neo.domain import app_auth
    org_config.set("oauth_slack_client_id", "1.1", by=SUPER)
    app_secrets.upsert("slack_app", "old", owner=SUPER)
    assert admin.post(URL, json=RIGHT).status_code == 200
    c = app_auth.load_client("slack")
    assert (c["client_id"], c["client_secret"]) == CLIENT


def test_two_slack_apps_the_one_that_works_gets_the_new_key(admin, monkeypatch):
    from neo.channels.slack import apps
    from neo.core import app_secrets
    app_secrets.upsert(apps.NEO_BOT_SECRET, BOT, owner=SUPER)
    app_secrets.upsert(apps.NEO_APP_SECRET, APP, owner=SUPER)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-revoked")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-1-A0OLD-old")
    monkeypatch.setattr(apps, "_auth_check", lambda t: t != "xoxb-revoked")
    r = admin.post(URL, json={"bot_token": "xoxb-second", "app_token": "xapp-1-A0TWO-second"})
    assert r.status_code == 200, r.text
    assert app_secrets.get(apps.NEO_BOT_SECRET) == "xoxb-second"
    assert not app_secrets.get("app:slack:bot")


def test_no_service_is_said_plainly(admin, monkeypatch):
    from neo.domain.app_plugins.slack import org_keys
    monkeypatch.setattr(org_keys, "service_on", lambda: False)
    assert "not running" in admin.post(URL, json=RIGHT).json()["next"]


def test_remove_add_back_and_set_up_again(admin, client, app):  # noqa: F811
    from neo.domain import app_seed, org_apps
    assert admin.post(URL, json=RIGHT).status_code == 200
    fresh = (org_apps.get_spec("slack"), org_apps._owner_of("slack"))
    assert org_apps.remove_app("slack")
    app_seed.ensure()                       # a restart does not bring it back
    d = admin.get("/api/connect/slack").json()["org_setup"]
    assert (d["state"], d["can_manage"]) == ("removed", True)

    _login(client, app, MEMBER, role="member")
    assert client.post("/api/setup/slack/restore").status_code == 403
    d = client.get("/api/connect/slack").json()["org_setup"]
    assert (d["state"], d["can_manage"]) == ("removed", False)
    assert org_apps.get_spec("slack") is None

    _login(client, app, SUPER, role="super_admin")
    assert client.post("/api/setup/slack/restore").json() == {"ok": True, "state": "created"}
    assert client.post("/api/setup/slack/restore").json()["state"] == "present"
    assert (org_apps.get_spec("slack"), org_apps._owner_of("slack")) == fresh
    assert app_seed.ensure("slack") == {"slack": "unchanged"}
    r = client.post(URL, json={"bot_token": "xoxb-second", "app_token": "xapp-1-A0TWO-second"})
    assert r.status_code == 200 and r.json()["ready"]


def test_every_shipped_app_can_be_added_back(admin):
    from neo.domain import app_seed, org_apps
    from neo.web import app_catalog
    app_seed.ensure()
    for slug in app_seed.seeds():
        before = org_apps.get_spec(slug)
        assert before, slug
        org_apps.remove_app(slug)
        app_id = app_catalog.SLUG_TO_APP.get(slug, slug)
        d = admin.get(f"/api/connect/{app_id}").json()
        if not d["methods"]:
            assert d["org_setup"]["state"] == "removed", slug
        assert admin.post(f"/api/setup/{slug}/restore").status_code == 200, slug
        assert org_apps.get_spec(slug) == before, slug


def test_remove_says_what_it_does(admin):
    from neo.domain import app_seed
    app_seed.ensure()
    rows = {r["slug"]: r for r in admin.get("/api/org/apps").json()["apps"]}
    note = rows["slack"]["_remove_note"]
    assert "for everyone" in note and "keys set up for everyone stay" in note
    assert "keys set up" not in rows["hubspot"]["_remove_note"]


def test_only_shipped_apps_can_be_added_back(admin):
    assert admin.post("/api/setup/nope/restore").status_code == 404


def test_a_member_never_gets_the_form(client, app, slack, vault_state):  # noqa: F811
    _login(client, app, SUPER, role="super_admin")
    _login(client, app, MEMBER, role="member")
    assert client.get("/api/setup/status").status_code == 403
    assert client.post(URL, json=RIGHT).status_code == 403
    d = client.get("/api/connect/slack").json()
    assert d["org_setup"]["can_manage"] is False
    assert d["org_setup"]["can_set_up"]
    assert not slack.calls and _keys() == {"bot": "", "app": ""}


def test_a_request_names_only_people_who_heard_about_it(client, app):  # noqa: F811
    store = app.state.store
    base = getattr(store, "_base", store)
    # the row a stray test start leaves behind: owner, reserved, never used
    with base._conn() as c:
        c.execute("UPDATE users SET name=NULL, provider=NULL, role='owner', "
                  "last_seen_at=created_at WHERE email=?", (SUPER,))
        c.execute("INSERT OR IGNORE INTO users (email, role, is_primary, created_at, "
                  "last_seen_at) VALUES (?, 'owner', 0, 5, 5)", ("ghost@example.com",))
    _login(client, app, MEMBER, role="member")
    b = client.post("/api/connect/slack/request-access").json()
    assert b["ok"] and b["approvers"] == []

    base.upsert_user("real@nucleos.invalid", name="Real Admin")
    base.set_user_role("real@nucleos.invalid", "super_admin")
    b = client.post("/api/connect/slack/request-access").json()
    assert [a["name"] for a in b["approvers"]] == ["Real Admin"]
    with base._conn() as c:
        rows = c.execute("SELECT kind, title FROM notifications WHERE user_email=?",
                         ("real@nucleos.invalid",)).fetchall()
    assert [r[0] for r in rows] == ["request"] and MEMBER in rows[0][1]


def test_service_on_reads_systemd(monkeypatch):
    from neo.domain.app_plugins.slack import org_keys

    def run(state):
        monkeypatch.setattr(org_keys.subprocess, "run", lambda *a, **k:
                            subprocess.CompletedProcess(a, 0, state + "\n", ""))
        return org_keys.service_on()
    assert (run("active"), run("inactive"), run("")) == (True, False, None)


def test_built_in_apps_have_an_admin_half_too(admin, client, app, creds, monkeypatch):  # noqa: F811
    for v in ("MICROSOFT_CLIENT_ID", "MICROSOFT_CLIENT_SECRET"):
        monkeypatch.delenv(v, raising=False)
    d = admin.get("/api/connect/notion").json()["org_setup"]
    assert (d["state"], d["can_manage"], d["missing"]) == (
        "needs_setup", True, ["Client ID", "Client Secret"])
    d = admin.get("/api/connect/microsoft365").json()["org_setup"]
    assert (d["state"], d["settings"]) == ("needs_setup", "/settings/sign-in-apps")
    (creds / "notion_oauth_client.json").write_text("{}")
    assert admin.get("/api/connect/notion").json()["org_setup"]["state"] == "ready"
    _login(client, app, MEMBER, role="member")
    d = client.get("/api/connect/microsoft365").json()["org_setup"]
    assert d["can_manage"] is False and d["can_set_up"]


def test_a_neo_without_https_says_so_in_plain_words(admin, slack, monkeypatch):  # noqa: F811
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "http://10.0.0.5:8000")
    r = admin.post(URL, json=RIGHT)
    assert r.status_code == 422
    assert "https address" in r.json()["errors"][0]
    assert "redirect_uri" not in r.text
    assert not any(_keys().values())


def test_the_keys_outlive_the_admin_who_saved_them(admin, monkeypatch):
    """They are Neo's, not that person's, and an older one's entry is not
    dropped because the user list was locked for a moment."""
    from neo.core import app_secrets
    from neo.domain import org_people
    app_secrets.upsert("app:hubspot:bot", "older", owner=SUPER)
    assert admin.post(URL, json=RIGHT).status_code == 200
    assert app_secrets.get("app:hubspot:bot") == "older"
    monkeypatch.setattr(org_people, "is_super_admin_email", lambda e, **k: False)
    monkeypatch.setattr(org_people, "roles_readable", lambda **k: False)
    app_secrets._cache["stamp"] = None
    assert app_secrets.get("app:hubspot:bot") == "older"
    monkeypatch.setattr(org_people, "roles_readable", lambda **k: True)
    app_secrets._cache["stamp"] = None
    assert _keys() == {"bot": BOT, "app": APP}


def test_keys_can_be_saved_on_an_edited_record(admin):
    """A Slack row somebody edited before org keys existed is never refreshed."""
    from neo.domain import app_seed, org_apps
    app_seed.ensure()
    spec = {k: v for k, v in org_apps.get_spec("slack").items() if k != "org_credentials"}
    org_apps.add_app({**spec, "note": "ours"}, created_by=SUPER, visibility="org")
    assert not (org_apps.get_spec("slack") or {}).get("org_credentials")
    r = admin.post(URL, json=RIGHT)
    assert r.status_code == 200, r.text
    assert _keys() == {"bot": BOT, "app": APP}
    now = org_apps.get_spec("slack")
    assert set(now["org_credentials"]) == {"bot", "app"} and now["note"] == "ours"


@pytest.mark.parametrize("dead, change, says", [
    (BOT, {"app_token": APP}, "Bot User OAuth Token saved here does not work"),
    (APP, {"bot_token": BOT}, "App-Level Token saved here does not work"),
])
def test_a_dead_other_half_is_said(admin, slack, dead, change, says):
    assert admin.post(URL, json=RIGHT).status_code == 200
    slack.dead[dead] = "token_revoked"
    r = admin.post(URL, json=change)
    assert r.status_code == 422 and says in " ".join(r.json()["errors"])


def test_only_the_sign_in_client_says_nothing_about_the_bot(admin):
    assert admin.post(URL, json=RIGHT).status_code == 200
    r = admin.post(URL, json={"client_id": OTHER_CLIENT[0], "client_secret": OTHER_CLIENT[1]})
    assert r.status_code == 200 and r.json()["next"] == ""


def test_undo_leaves_no_new_client_secret_behind(admin, creds, monkeypatch):  # noqa: F811
    """Client id in Settings, its secret only in the file."""
    from neo.core import app_secrets, org_config
    assert admin.post(URL, json=RIGHT).status_code == 200
    org_config.set("oauth_slack_client_id", CLIENT[0], by=SUPER)
    app_secrets.remove("slack_app", owner="")
    (creds / "slack_oauth_client.json").write_text("not json")
    real = org_config.set

    def broken(key, value, **k):
        if value == OTHER_CLIENT[0]:
            raise OSError("disk full")
        return real(key, value, **k)
    monkeypatch.setattr(org_config, "set", broken)
    r = admin.post(URL, json={"client_id": OTHER_CLIENT[0], "client_secret": OTHER_CLIENT[1]})
    assert r.status_code == 500
    assert org_config.get("oauth_slack_client_id") == CLIENT[0]
    assert app_secrets.get("slack_app") == ""
    assert (creds / "slack_oauth_client.json").read_text() == "not json"


def test_a_failed_undo_is_not_called_undone(admin, monkeypatch):
    from neo.core import app_secrets
    assert admin.post(URL, json=RIGHT).status_code == 200
    real, n = app_secrets.upsert, []

    def broken(*a, **k):
        n.append(1)
        if len(n) > 1:
            raise OSError("disk full")
        return real(*a, **k)
    monkeypatch.setattr(app_secrets, "upsert", broken)
    r = admin.post(URL, json={"bot_token": "xoxb-second", "app_token": "xapp-1-A0TWO-second"})
    assert r.status_code == 500
    assert "still in use" not in r.text and "fill in every key" in r.text


def test_two_admins_at_once_take_turns(admin, monkeypatch):
    import threading
    from neo.domain import org_setup
    inside, most = [], []
    real = org_setup.check

    def slow(*a, **k):
        inside.append(1)
        most.append(len(inside))
        import time
        time.sleep(0.2)
        inside.pop()
        return real(*a, **k)
    monkeypatch.setattr(org_setup, "check", slow)
    ts = [threading.Thread(target=admin.post, args=(URL,), kwargs={"json": j}) for j in
          (RIGHT, {"bot_token": "xoxb-second", "app_token": "xapp-1-A0TWO-second"})]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert most == [1, 1]
    assert _keys() in ({"bot": BOT, "app": APP},
                       {"bot": "xoxb-second", "app": "xapp-1-A0TWO-second"})


@pytest.mark.parametrize("slug", ["slack", "hubspot"])
def test_what_remove_says_about_sign_ins_is_what_it_does(admin, creds, slug):  # noqa: F811
    from neo.domain import app_seed, org_apps, org_setup
    app_seed.ensure()
    name = org_apps.get_spec(slug).get("token_file") or f"{slug}_token.json"
    mine = creds / "users" / "somebody" / name
    mine.parent.mkdir(parents=True, exist_ok=True)
    mine.write_text("{}")
    note = org_setup.remove_note(slug)
    org_apps.remove_app(slug)
    assert mine.exists() == ("stay on this Neo" in note)
    assert mine.exists() != ("is deleted" in note)


def test_no_unit_is_not_a_command_that_fails(monkeypatch):
    from neo.domain.app_plugins.slack import org_keys
    monkeypatch.setattr(org_keys, "org_key_values", lambda: {"bot": "b", "app": "a"})
    monkeypatch.setattr(org_keys, "service_on", lambda: False)
    monkeypatch.setattr(org_keys, "service_installed", lambda: False)
    monkeypatch.setattr("neo.core.org_config.set", lambda *a, **k: None)
    c = org_keys.Checked(facts={"team_id": "T1", "workspace": "Acme"})
    assert "systemctl" not in org_keys.org_keys_saved(c, SUPER)
