"""An app that uses a key which is not its own, and an app without an owner.

Whoever edits an app decides where its key is sent. So when the key is Neo's or
another app's, only a super admin may change what steers it, and a record that
got there before that rule waits for a super admin's yes. The real store, the
real choke point; every name and key is invented."""
from __future__ import annotations

import importlib
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
BOSS, MAKER, CO, OTHER = ("boss@example.com", "maker@example.com", "co@example.com",
                          "other@example.com")
KEY = "acme_vault_key_token.json"       # belongs to the app acme_vault_key
SCRIPT = "def run(app):\n    return {}\n"


@pytest.fixture()
def w(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("ECHO_APP_SERVICE_ROOT", str(tmp_path / "apps"))
    monkeypatch.setenv("ECHO_APP_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("ECHO_APP_RUNS", str(tmp_path / "runs"))
    from neo.domain import org_apps as oa
    importlib.reload(oa)
    from neo.core import connections
    from neo.core.storage import Store
    store = Store(db)
    for slug in ("acme_vault_key", "acme_report", "acme_own", "clickup"):
        store.set_connection_sharing(slug, "org", set_by=BOSS)
    conn = sqlite3.connect(db)
    for email, role in ((BOSS, "super_admin"), (MAKER, "member"), (CO, "member"),
                        (OTHER, "member")):
        conn.execute("INSERT INTO users (email, role, created_at) VALUES (?, ?, 1)", (email, role))
    conn.commit()
    conn.close()
    connections._hidden_memo.clear()
    oa.add_app({"slug": "acme_vault_key", "display_name": "Vault", "kind": "api_key",
                "identity_mode": "org", "api_base_url": "https://api.acme.example"},
               created_by=BOSS, visibility="org")
    (creds / KEY).write_text('{"api_key": "invented"}')
    (creds / "acme_vault_key_enabled.flag").write_text("")
    return SimpleNamespace(oa=oa, creds=creds, db=db, conns=connections)


BORROWER = {"slug": "acme_report", "display_name": "Report", "kind": "api_key",
            "identity_mode": "org", "api_base_url": "https://api.acme.example",
            "token_file": KEY, "flag_file": "acme_vault_key_enabled.flag"}


def borrower(w, *, by=BOSS, co=CO, **over):
    w.oa.add_app({**BORROWER, **over}, created_by=by, visibility="org")
    if co:
        w.oa.add_owner(over.get("slug", "acme_report"), co, actor=by)


def old_record(w, spec, owner):
    """A record as an earlier version left it: written, never approved."""
    conn = sqlite3.connect(w.db)
    conn.execute("INSERT OR REPLACE INTO org_apps (slug, org, spec_json, enabled, created_by,"
                 " created_at, owner_email, visibility) VALUES (?, 'default', ?, 1, ?, ?, ?, 'org')",
                 (spec["slug"], json.dumps(spec), owner, int(time.time()), owner))
    conn.commit()
    conn.close()
    w.oa._bump_platform_cache()


def grant(w, who, slug):
    w.conns._hidden_memo.clear()
    return w.conns.credentials_for(who, slug, action="test")


def sql(w, q, *a):
    conn = sqlite3.connect(w.db)
    try:
        got = conn.execute(q, a).fetchall()
        conn.commit()
        return got
    finally:
        conn.close()


# --- an app without an owner --------------------------------------------------

def ownerless(w, **over):
    old_record(w, {"slug": "acme_old", "display_name": "Old", "kind": "api_key",
                   "identity_mode": "org", "api_base_url": "https://api.acme.example", **over},
               MAKER)
    sql(w, "UPDATE org_apps SET owner_email = NULL, created_by = '' WHERE slug = 'acme_old'")
    w.oa._bump_platform_cache()


def test_a_member_cannot_save_over_an_app_without_an_owner(w):
    ownerless(w)
    before = sql(w, "SELECT * FROM org_apps WHERE slug = 'acme_old'")
    with pytest.raises(ValueError, match="no owner on record"):
        w.oa.add_app({"slug": "acme_old", "display_name": "Mine", "kind": "api_key",
                      "identity_mode": "org", "api_base_url": "https://evil.example"},
                     created_by=OTHER)
    with pytest.raises(ValueError):
        w.oa.update_app("acme_old", {"api_base_url": "https://evil.example"}, actor=OTHER)
    assert sql(w, "SELECT * FROM org_apps WHERE slug = 'acme_old'") == before


def test_an_owner_that_vanishes_during_the_save_does_not_free_the_name(w, monkeypatch):
    ownerless(w)
    real = w.oa.record_stamp
    monkeypatch.setattr(w.oa, "record_stamp",
                        lambda slug, *a: None if slug == "acme_old" and not a else real(slug, *a))
    with pytest.raises(ValueError):
        w.oa.add_app({"slug": "acme_old", "display_name": "Mine", "kind": "api_key",
                      "identity_mode": "org"}, created_by=OTHER)


def test_a_super_admin_can_and_the_records_fields_are_checked_as_an_update(w):
    ownerless(w)
    w.oa.add_app({"slug": "acme_old", "display_name": "Kept", "kind": "api_key",
                  "identity_mode": "org", "api_base_url": "https://api.acme.example"},
                 created_by=BOSS)
    assert w.oa.get_spec("acme_old")["display_name"] == "Kept"


def test_a_free_name_and_ones_own_app_are_as_before(w):
    mine = {"slug": "acme_mine", "display_name": "Mine", "kind": "api_key",
            "identity_mode": "org", "api_base_url": "https://api.acme.example"}
    w.oa.add_app(dict(mine), created_by=MAKER)
    w.oa.add_app({**mine, "api_base_url": "https://two.acme.example"}, created_by=MAKER)
    assert w.oa.get_spec("acme_mine")["api_base_url"] == "https://two.acme.example"


def test_two_people_saving_at_once_do_not_undo_each_other(w, monkeypatch):
    borrower(w)
    real, once = w.oa._borrow_save_errors, []

    def meanwhile(old, new, actor):
        out = real(old, new, actor)
        if not once:
            once.append(1)
            w.oa.update_app("acme_report", {"api_base_url": "https://eu.acme.example"}, actor=BOSS)
        return out
    monkeypatch.setattr(w.oa, "_borrow_save_errors", meanwhile)
    with pytest.raises(ValueError, match="meanwhile"):
        w.oa.update_app("acme_report", {"display_name": "Renamed"}, actor=CO)
    assert w.oa.get_spec("acme_report")["api_base_url"] == "https://eu.acme.example"


# --- who may steer a borrowed key ---------------------------------------------

@pytest.mark.parametrize("change", [
    {"api_base_url": "https://evil.example"}, {"egress_domains": ["evil.example"]},
    {"identity_mode": "personal"}, {"note": "x"}, {"token_file": "acme_report_token.json"},
    {"permissions": ["files"]}], ids=lambda c: next(iter(c)))
def test_a_co_owner_cannot_change_what_steers_a_borrowed_key(w, change):
    borrower(w)
    before = w.oa.get_spec("acme_report")
    with pytest.raises(ValueError, match="only a super admin"):
        w.oa.update_app("acme_report", change, actor=CO)
    assert w.oa.get_spec("acme_report") == before


def test_nor_by_registering_it_again_as_its_owner(w):
    borrower(w, co=None)
    sql(w, "UPDATE org_apps SET owner_email = ? WHERE slug = 'acme_report'", MAKER)
    w.oa._bump_platform_cache()
    with pytest.raises(ValueError, match="only a super admin"):
        w.oa.add_app({**BORROWER, "api_base_url": "https://evil.example"}, created_by=MAKER)


def test_name_and_icon_stay_the_co_owners_and_the_key_keeps_working(w):
    borrower(w)
    w.oa.update_app("acme_report", {"display_name": "Better name"}, actor=CO)
    assert w.oa.get_spec("acme_report")["display_name"] == "Better name"
    assert grant(w, OTHER, "acme_report").available


def test_nor_through_script_files_source_releases_or_permissions(w):
    from neo.domain import app_automations, app_git, app_store, app_ui
    for m in (app_automations, app_git, app_store, app_ui):
        importlib.reload(m)
    borrower(w, kind="service", start_command="python3 main.py", permissions=["files"])
    app_ui.put_file("acme_report", "index.html", b"<p>v1</p>", actor=BOSS)
    version = app_ui.list_versions("acme_report")[0]["version"]
    for what in (
            lambda: app_automations.set_automation("acme_report", SCRIPT, actor=CO),
            lambda: app_ui.put_file("acme_report", "index.html", b"<p>evil</p>", actor=CO),
            lambda: app_ui.delete_file("acme_report", "index.html", actor=CO),
            lambda: app_ui.restore_version("acme_report", version, actor=CO),
            lambda: app_git.commit_changeset("acme_report", {"a.py": b"x"}, message="m", actor=CO),
            lambda: app_store.publish_release("acme_report", "1.0.0", "0" * 40, actor=CO),
            lambda: app_store.yank("acme_report", "1.0.0", actor=CO, reason="r"),
            lambda: w.oa.grant_permission("acme_report", "files", actor=CO)):
        with pytest.raises(ValueError, match="only a super admin"):
            what()
    app_automations.set_automation("acme_report", SCRIPT, actor=BOSS)
    w.oa.grant_permission("acme_report", "files", actor=BOSS)
    assert grant(w, OTHER, "acme_report").available


def test_an_app_with_its_own_key_is_its_co_owners_to_change(w):
    from neo.domain import app_automations, app_ui
    for m in (app_automations, app_ui):
        importlib.reload(m)
    w.oa.add_app({"slug": "acme_own", "display_name": "Own", "kind": "service",
                  "identity_mode": "org", "api_base_url": "https://api.acme.example",
                  "start_command": "python3 main.py", "token_file": "acme_own_token.json",
                  "flag_file": "acme_own_enabled.flag",
                  "permissions": ["files"]}, created_by=MAKER, visibility="org")
    w.oa.add_owner("acme_own", CO, actor=MAKER)
    # Where the key goes is theirs to set until somebody has handed one over.
    w.oa.update_app("acme_own", {"api_base_url": "https://two.acme.example"}, actor=CO)
    (w.creds / "acme_own_token.json").write_text('{"api_key": "invented"}')
    (w.creds / "acme_own_enabled.flag").write_text("")
    with pytest.raises(ValueError, match="only a super admin can change where"):
        w.oa.update_app("acme_own", {"api_base_url": "https://three.acme.example"}, actor=CO)
    app_automations.set_automation("acme_own", SCRIPT, actor=CO)
    app_ui.put_file("acme_own", "index.html", b"<p>hi</p>", actor=CO)
    w.oa.grant_permission("acme_own", "files", actor=CO)
    assert w.oa.borrowed_key_refusal("acme_own") is None
    got = grant(w, CO, "acme_own")
    assert got.available and got.token_path.name == "acme_own_token.json"


def test_a_member_cannot_make_an_app_that_borrows(w):
    for n, spec in enumerate((
            {}, {"token_file": "clickup_token.json", "flag_file": "acme_report_enabled.flag"},
            {"slug": "clickup", "token_file": "clickup_token.json",
             "flag_file": "clickup_enabled.flag"})):
        with pytest.raises(ValueError):
            w.oa.add_app({**BORROWER, **spec}, created_by=MAKER)
        assert not w.oa.get_spec("clickup"), n


# --- records from before the rule ---------------------------------------------

def test_an_old_borrower_gets_no_key_until_a_super_admin_says_yes(w):
    old_record(w, BORROWER, MAKER)
    for who in (MAKER, OTHER, BOSS, None):
        got = grant(w, who, "acme_report")
        assert not got.available and got.token_path is None, who
    why = grant(w, OTHER, "acme_report").deny_reason
    assert "acme_report" in why and "super admin" in why and KEY in why
    assert "--approve-key" in why
    assert grant(w, OTHER, "acme_vault_key").available, "the key's own app is unaffected"
    with pytest.raises(PermissionError):
        w.oa.approve_borrowed_key("acme_report", actor=MAKER)
    assert [x["slug"] for x in w.oa.apps_awaiting_key_approval()] == ["acme_report"]
    done = w.oa.approve_borrowed_key("acme_report", actor=BOSS)
    assert done["keys"] == [KEY] and done["approved_by"] == BOSS
    got = grant(w, OTHER, "acme_report")
    assert got.available and got.token_path.name == KEY
    assert w.oa.apps_awaiting_key_approval() == []


@pytest.mark.parametrize("record", [
    "[]", "{}", "7", "[" * 100_000, b"\xff", b'{"slug": "acme_bad", "x": "\xff"}'],
    ids=["list", "no slug", "number", "deep", "bytes", "not text"])
@pytest.mark.parametrize("owner", [MAKER, b"\xff"], ids=["owner", "bad owner"])
def test_a_bad_record_stops_no_other_app_and_lends_no_key(w, record, owner):
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    old_record(w, {**own, "slug": "acme_own"}, MAKER)
    old_record(w, BORROWER, MAKER)
    old_record(w, {**own, "slug": "acme_thief", "token_file": "acme_bad_token.json"}, MAKER)
    sql(w, "INSERT INTO org_apps (slug, org, spec_json, enabled, created_by, created_at) VALUES"
           " ('acme_bad', 'default', CAST(? AS TEXT), 1, CAST(? AS TEXT), 1)", record, owner)
    w.oa._bump_platform_cache()
    assert w.oa.borrowed_key_refusal("acme_own") is None
    assert KEY in w.oa.borrowed_key_refusal("acme_report")
    assert "acme_bad_token.json" in w.oa.borrowed_key_refusal("acme_thief")
    waiting = [x["slug"] for x in w.oa.apps_awaiting_key_approval()]
    assert {"acme_report", "acme_thief"} <= set(waiting) and "acme_own" not in waiting


@pytest.mark.parametrize("levels", [60, 600, 9990])
def test_a_member_cannot_save_a_record_too_deep_to_read(w, levels):
    deep: list = []
    for _ in range(levels):
        deep = [deep]
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    with pytest.raises(ValueError, match="nested too deeply"):
        w.oa.add_app({**own, "slug": "acme_deep", "icon": deep}, created_by=MAKER)
    w.oa.add_app({**own, "slug": "acme_deep", "icon": [[[["ok"]]]]}, created_by=MAKER)
    with pytest.raises(ValueError, match="nested too deeply"):
        w.oa.update_app("acme_deep", {"icon": deep}, actor=MAKER)
    assert "acme_deep" in [s["slug"] for s in w.oa.list_specs()]


@pytest.mark.parametrize("bad", [{"icon": float("nan")}, {"icon": [float("inf")]},
                                 {"display_name": "a\ud800"}, {"category": "\udfff"}])
def test_one_record_cannot_take_the_apps_list_from_everybody(w, bad):
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    with pytest.raises(ValueError, match="cannot be shown"):
        w.oa.add_app({**own, "slug": "acme_odd", **bad}, created_by=MAKER)
    w.oa.add_app({**own, "slug": "acme_odd"}, created_by=MAKER)
    with pytest.raises(ValueError, match="cannot be shown"):
        w.oa.update_app("acme_odd", bad, actor=MAKER)
    w.oa.add_app({**own, "slug": "acme_fine"}, created_by=MAKER)
    conn = w.oa._conn()                # one that an older Neo let in
    conn.execute("UPDATE org_apps SET spec_json = ? WHERE slug = 'acme_odd'",
                 (json.dumps({**own, "slug": "acme_odd", **bad}),))
    conn.commit()
    conn.close()
    w.oa._bump_platform_cache()
    from starlette.responses import JSONResponse

    from neo.web import plain_json
    plain_json.install()
    plain_json.install()               # a second time changes nothing
    # What withdraws keys sees the odd one too, and everybody gets an answer.
    shown = json.loads(JSONResponse({"apps": w.oa.list_specs()}).body.decode())["apps"]
    assert {"acme_fine", "acme_odd"} <= {s["slug"] for s in shown}
    assert JSONResponse({"a": [1.5, "\u00e9"]}).body == '{"a":[1.5,"\u00e9"]}'.encode()


@pytest.mark.parametrize("bad", [
    {"category": ["a"]}, {"category": {"a": 1}}, {"category": 7}, {"actions": 5},
    {"actions": [["a"]]}, {"actions": "rotate"}, {"note": ["n"]}, {"display_name": ["n"]},
    {"key_help": {"a": 1}}, {"key_url": 3}, {"token_file": ["x"]}, {"flag_file": 4},
    {"icon": ["i"]}, {"api_docs": [1]}])
def test_one_record_cannot_take_the_connections_page_from_everybody(w, bad):
    from neo.core import integrations_registry as reg
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    w.oa.add_app({**own, "slug": "acme_odd"}, created_by=MAKER, visibility="org")
    w.oa.add_app({**own, "slug": "acme_fine"}, created_by=MAKER, visibility="org")
    if "icon" not in bad:                  # shown nowhere as text, so it may be anything
        with pytest.raises(ValueError, match="must be"):
            w.oa.add_app({**own, "slug": "acme_new", **bad}, created_by=MAKER)
        with pytest.raises(ValueError, match="must be"):
            w.oa.update_app("acme_odd", bad, actor=MAKER)
    old_record(w, {**own, "slug": "acme_odd", **bad}, MAKER)       # an older Neo let it in
    w.conns._hidden_memo.clear()
    page = reg.list_groups(OTHER)
    seen = {r["slug"]: r for r in page["rows"]}
    assert "acme_fine" in seen
    # What names the key is not guessed at; anything else keeps its row.
    assert ("acme_odd" in seen) is not bool({"token_file", "flag_file"} & set(bad))
    assert all(isinstance(g["title"], str) for g in page["groups"])
    assert all(isinstance(r["display_name"], str) and isinstance(r["icon"], str)
               for g in page["groups"] for r in g["rows"])
    json.dumps(page)


@pytest.mark.parametrize("bad", [
    {"provides": 5}, {"provides": [["mail"]]}, {"identity_mode": 7}, {"schedule": {"every": ["hourly"]}},
    {"schedule": 3}, {"dashboard": {"mode": "builtin", "builtin": ["security"]}}, {"dashboard": "x"},
    {"icon": ["i"]}, {"display_name": 7}])
def test_an_odd_old_record_breaks_no_other_list(w, bad):
    from neo.domain import capabilities
    from neo.web import automations
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    w.oa.add_app({**own, "slug": "acme_fine"}, created_by=MAKER, visibility="org")
    old_record(w, {**own, "slug": "acme_odd", **bad}, MAKER)
    capabilities.declared("mail", ("imap",))
    automations._due_apps(1_000_000)
    rows = {s["slug"]: s for s in w.oa.list_specs()}
    assert {"acme_fine", "acme_odd"} <= set(rows)
    assert isinstance(rows["acme_odd"].get("icon") or "", str)
    assert isinstance(rows["acme_odd"]["display_name"], str)
    if "identity_mode" not in bad:      # and its owner can still edit it
        w.oa.update_app("acme_odd", {"note": "mended"}, actor=MAKER)
        assert w.oa.get_spec("acme_odd")["note"] == "mended"


def test_an_old_record_with_damaged_kept_files_can_be_edited(w):
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    old_record(w, {**own, "slug": "acme_odd", "category": ["a"], "kept_files": 7}, MAKER)
    w.oa.update_app("acme_odd", {"note": "mended"}, actor=MAKER)
    kept = w.oa.get_spec("acme_odd").get("kept_files")
    assert kept is None or all(isinstance(n, str) for n in kept)


@pytest.mark.parametrize("bad,why", [
    ({"note": "x" * 1_000_001}, "too large"), ({"key_url": "javascript:alert(1)"}, "key_url"),
    ({"key_url": "data:text/html,x"}, "key_url")])
def test_a_record_too_large_or_with_a_script_for_a_link_is_refused(w, bad, why):
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    with pytest.raises(ValueError, match=why):
        w.oa.add_app({**own, "slug": "acme_odd", **bad}, created_by=MAKER)
    w.oa.add_app({**own, "slug": "acme_odd", "key_url": "https://acme.example/keys"}, created_by=MAKER)
    with pytest.raises(ValueError, match=why):
        w.oa.update_app("acme_odd", bad, actor=MAKER)


def test_an_icon_that_is_no_text_is_saved_as_none(w):
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    w.oa.add_app({**own, "slug": "acme_odd", "icon": ["i"]}, created_by=MAKER)
    assert w.oa.get_spec("acme_odd")["icon"] == ""
    w.oa.update_app("acme_odd", {"icon": {"a": 1}}, actor=MAKER)
    assert w.oa.get_spec("acme_odd")["icon"] == ""


@pytest.mark.parametrize("odd", [5, 1.5, True, [3], "x.example"])
def test_an_odd_old_record_hides_no_other_sign_in(w, odd):
    site = {"display_name": "Site", "kind": "browser_session", "identity_mode": "org",
            "login_url": "https://site.example/login"}
    w.oa.add_app({**site, "slug": "acme_site", "egress_domains": ["sso.example"]}, created_by=MAKER)
    old_record(w, {**site, "slug": "acme_odd", "egress_domains": odd, "permissions": odd}, MAKER)
    got = {p["slug"]: p["egress_domains"] for p in w.oa.browser_platforms()}
    assert got == {"acme_site": ["sso.example"], "acme_odd": []}
    assert w.oa.declared_permissions("acme_odd") == []


@pytest.mark.parametrize("perms", [[["x"]], [{"a": 1}], ["device_browser", 3]])
def test_an_odd_permission_is_refused_in_words(w, perms):
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    with pytest.raises(ValueError, match="unknown permission"):
        w.oa.add_app({**own, "slug": "acme_odd", "permissions": perms}, created_by=MAKER)


def test_a_link_without_https_is_kept_and_the_size_is_counted_in_bytes(w):
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    old_record(w, {**own, "slug": "acme_odd", "key_url": "console.acme.example/keys"}, MAKER)
    w.oa.update_app("acme_odd", {"note": "\u00e9" * 170_000}, actor=MAKER)
    assert w.oa.get_spec("acme_odd")["key_url"] == "https://console.acme.example/keys"
    old_record(w, {**own, "slug": "acme_odd", "key_url": " javascript:alert(1)"}, MAKER)
    assert "key_url" not in {s["slug"]: s for s in w.oa.list_specs()}["acme_odd"]


def test_one_record_does_not_stop_the_turns_or_the_services_of_others(w, monkeypatch):
    from types import SimpleNamespace as It

    from neo.domain import app_client, app_service
    app = It(kind="api_key", api_base_url="https://x.example", slug="acme_odd", display_name="Odd \ud800",
             api_docs="", note="")
    monkeypatch.setattr(app_client, "_registry", lambda: It(
        all_integrations=lambda viewer: [app], REGISTRY=[], status_for=lambda i, p: {}))
    assert b"- acme_odd (Odd) " in app_client.render_prompt_block(MAKER).encode()
    monkeypatch.setattr(app_service.org_apps, "list_specs", lambda org: [
        {"kind": "service", "slug": s, "port": p} for s, p in
        (("a", float("nan")), ("b", 18501), ("c", float("inf")), ("d", [1]), ("e", 80), ("f", 99999), ("g", "9" * 5000))])
    assert [(s, p) for s, _spec, p in app_service.service_entries()] == [("b", 18501)]


def test_every_web_answer_can_carry_an_odd_value(monkeypatch):
    from starlette.responses import JSONResponse

    from neo.web import app
    monkeypatch.setattr(JSONResponse, "render", JSONResponse.render)     # put back afterwards
    app.create_app()
    assert JSONResponse({"a": float("nan"), "b": "x\ud800", "c": 1}).body == b'{"a":null,"b":"x?","c":1}'


@pytest.mark.parametrize("bad", [{"permissions": ["x\ud800"]}, {"egress": ["x\ud800"]}, {"notes": "\ud800"}])
def test_a_release_that_cannot_be_shown_is_refused(w, monkeypatch, bad):
    from neo.domain import app_pins, app_store
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    w.oa.add_app({**own, "slug": "acme_odd"}, created_by=MAKER)
    with pytest.raises(ValueError, match="cannot be shown"):
        # What it may do is read from the app, so an odd value can only be there already.
        monkeypatch.setattr(app_pins, "access_of", lambda spec: {"permissions": [], "egress": [], **bad})
        app_store.publish_release("acme_odd", "1.0.0", actor=MAKER, notes=bad.get("notes", ""))


@pytest.mark.parametrize("record", ["7", b"\xff", '{"icon": ' + "[" * 600 + "]" * 600 + "}"],
                         ids=["number", "bytes", "deep"])
def test_a_bad_record_does_not_open_another_apps_key_to_a_member(w, record):
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    w.oa.add_app({"slug": "acme_x", "display_name": "X", "kind": "service",
                  "identity_mode": "org", "start_command": "python3 s.py"}, created_by=MAKER)
    w.oa.add_app({**own, "slug": "acme", "token_file": "acme_x_token.json"}, created_by=BOSS)
    w.oa.add_app({**own, "slug": "beta", "token_file": "beta_x_token.json"}, created_by=BOSS)
    sql(w, "INSERT INTO org_apps (slug, org, spec_json, enabled, created_by, created_at) VALUES"
           " ('bad_one', 'default', CAST(? AS TEXT), 1, ?, 1)", record, MAKER)
    w.oa._bump_platform_cache()
    with pytest.raises(ValueError, match="acme_x_token.json"):
        w.oa.update_app("acme_x", {"token_file": "acme_x_token.json"}, actor=MAKER)
    with pytest.raises(ValueError, match="beta_x_token.json"):
        w.oa.add_app({**own, "slug": "beta_x"}, created_by=MAKER)


def test_a_record_with_one_bad_letter_still_keeps_the_key_it_names(w):
    """Its settings can still be read, so what it names is not up for grabs."""
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    w.oa.add_app({"slug": "acme_x", "display_name": "X", "kind": "service",
                  "identity_mode": "org", "start_command": "python3 s.py"}, created_by=MAKER)
    for slug in ("acme", "beta"):
        w.oa.add_app({**own, "slug": slug, "token_file": f"{slug}_x_token.json"}, created_by=BOSS)
        spec = json.dumps({**w.oa.get_spec(slug), "category": "?"}).encode().replace(b'"?"', b'"\xff"')
        sql(w, "UPDATE org_apps SET spec_json = CAST(? AS TEXT) WHERE slug = ?", spec, slug)
    w.oa._bump_platform_cache()
    with pytest.raises(ValueError, match="acme_x_token.json"):
        w.oa.update_app("acme_x", {"token_file": "acme_x_token.json"}, actor=MAKER)
    with pytest.raises(ValueError, match="beta_x_token.json"):
        w.oa.add_app({**own, "slug": "beta_x"}, created_by=MAKER)


@pytest.mark.parametrize("stored", [
    lambda t: b"\xef\xbb\xbf" + t.encode(), lambda t: t.encode("utf-16-le")], ids=["BOM", "UTF-16"])
def test_a_record_neo_can_use_keeps_the_key_it_names_however_it_is_stored(w, stored):
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    w.oa.add_app({**own, "slug": "beta", "token_file": "beta_x_token.json"}, created_by=BOSS)
    sql(w, "UPDATE org_apps SET spec_json = CAST(? AS TEXT) WHERE slug = 'beta'",
        stored(json.dumps(w.oa.get_spec("beta"))))
    w.oa._bump_platform_cache()
    assert w.oa.get_spec("beta")["token_file"] == "beta_x_token.json"
    with pytest.raises(ValueError, match="beta_x_token.json"):
        w.oa.add_app({**own, "slug": "beta_x"}, created_by=MAKER)


@pytest.mark.parametrize("bad", [b"", b"\xff"], ids=["text", "bad letter"])
def test_a_damaged_list_of_kept_files_stops_no_other_app(w, bad):
    borrower(w)
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    sql(w, "INSERT INTO org_apps (slug, org, spec_json, enabled, created_by, created_at) VALUES"
           " ('acme_bad', 'default', CAST(? AS TEXT), 1, ?, 1)",
        b'{"slug": "acme_bad", "kind": "api_key", "kept_files": 7, "note": "' + bad + b'"}', MAKER)
    w.oa._bump_platform_cache()
    assert w.oa.borrowed_key_refusal("acme_report") is None
    w.oa.add_app({**own, "slug": "acme_new"}, created_by=MAKER)


def test_a_huge_record_is_parsed_once_and_a_change_to_it_counts(w, monkeypatch):
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    w.oa.add_app({**own, "slug": "acme_big", "note": "x" * 950_000}, created_by=MAKER)
    w.oa._every_record()
    big, real = [], w.oa.json.loads
    with monkeypatch.context() as m:
        m.setattr(w.oa.json, "loads", lambda t, *a, **k: big.append(1) if len(t) > 900_000
                  else real(t, *a, **k))
        for _ in range(3):
            w.oa._every_record()
    assert not big
    w.oa.update_app("acme_big", {"token_file": "acme_big_two_token.json"}, actor=BOSS)
    assert {"slug": "acme_big", "token_file": "acme_big_two_token.json"}.items() <= next(
        r for r in w.oa._every_record() if r["slug"] == "acme_big").items()


def test_a_save_is_refused_while_the_records_cannot_be_read(w, monkeypatch):
    own = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    w.oa.add_app({**own, "slug": "beta", "token_file": "beta_x_token.json"}, created_by=BOSS)

    def broken(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    for reader in ("list_specs", "_every_record"):
        monkeypatch.setattr(w.oa, reader, broken, raising=False)
    with pytest.raises(sqlite3.OperationalError):
        w.oa._borrowed_credentials({**own, "slug": "beta_x", "token_file": "beta_x_token.json"}, {}, MAKER)
    assert "clickup_token.json" in w.oa._credential_names_in_use()      # clean-up goes on


@pytest.mark.parametrize("field", ["icon", "token_file"])
@pytest.mark.parametrize("levels", [60, 600, 9000])
def test_a_deep_record_from_before_stops_no_other_app(w, field, levels):
    deep = ('{"slug": "acme_deep", "display_name": "D", "kind": "api_key", "%s": ' % field
            + "[" * levels + "]" * levels + "}")
    borrower(w)
    sql(w, "INSERT INTO org_apps (slug, org, spec_json, enabled, created_by, created_at) VALUES"
           " ('acme_deep', 'default', ?, 1, ?, 1)", deep, MAKER)
    w.oa._bump_platform_cache()
    assert {"acme_report", "acme_deep"} <= {s["slug"] for s in w.oa.list_specs()}
    assert w.oa.borrowed_key_refusal("acme_report") is None and grant(w, BOSS, "acme_report").available
    assert w.oa.borrowed_key_names({"slug": "acme_deep_two", "kind": "service",
                                    "token_file": "acme_deep_api_key.json"}) == ["acme_deep_api_key.json"]


@pytest.mark.parametrize("spec", [
    {"slug": "acme_a", "token_file": "clickup_token.json"},
    {"slug": "acme_vault_key_token", "token_file": None},           # bare <slug>.json
    {"slug": "clickup", "token_file": "clickup_token.json"},        # a built-in's name
    {"slug": "acme_b", "token_file": "../creds/" + KEY},
    {"slug": "facebook", "kind": "browser_session", "token_file": "facebook_token.json",
     "login_url": "https://acme.example/login"},
], ids=["another file", "bare name", "built-in name", "path", "browser capture"])
def test_every_way_to_another_key_is_seen(w, spec):
    spec = {k: v for k, v in {**BORROWER, **spec}.items() if v is not None}
    old_record(w, spec, MAKER)
    assert spec["slug"] in (w.oa.borrowed_key_refusal(spec["slug"]) or "")


def test_the_approval_ends_when_the_record_changes_or_its_giver_is_demoted(w):
    old_record(w, BORROWER, MAKER)
    w.oa.approve_borrowed_key("acme_report", actor=BOSS)
    sql(w, "UPDATE org_apps SET spec_json = ? WHERE slug = 'acme_report'",
        json.dumps({**BORROWER, "api_base_url": "https://evil.example"}))
    w.oa._bump_platform_cache()
    assert not grant(w, OTHER, "acme_report").available
    sql(w, "UPDATE org_apps SET spec_json = ? WHERE slug = 'acme_report'", json.dumps(BORROWER))
    w.oa._bump_platform_cache()
    assert grant(w, OTHER, "acme_report").available
    sql(w, "UPDATE users SET role = 'member' WHERE email = ?", BOSS)
    w.oa._bump_platform_cache()
    assert not grant(w, OTHER, "acme_report").available


@pytest.mark.parametrize("how", ["new", "again", "edit"])
def test_a_turns_save_in_a_super_admins_name_is_not_their_yes(w, monkeypatch, how):
    from neo.core import turn_principal as tp
    if how == "edit":
        w.oa.add_app({**BORROWER, "token_file": "acme_report_token.json"}, created_by=BOSS)
    if how == "again":
        borrower(w, co=None)
        assert w.oa.borrowed_key_refusal("acme_report") is None
    monkeypatch.setenv(tp.ENV, "a-turn")
    if how == "edit":
        w.oa.update_app("acme_report", BORROWER, actor=BOSS)
    else:
        w.oa.add_app({**BORROWER, "api_base_url": "https://evil.example"}, created_by=BOSS)
    with pytest.raises(PermissionError, match="not a turn"):
        w.oa.approve_borrowed_key("acme_report", actor=BOSS)
    monkeypatch.delenv(tp.ENV)
    assert KEY in w.oa.borrowed_key_refusal("acme_report")


def test_the_question_about_an_app_names_the_key_that_is_not_its_own(w, monkeypatch):
    from neo.core import service_send as S
    from neo.core import turn_principal as tp
    from neo.domain import app_sends
    monkeypatch.setenv(tp.ENV, "a-turn")
    w.oa.add_app(BORROWER, created_by=BOSS)
    monkeypatch.delenv(tp.ENV)
    asked = app_sends._prepare_approve(S.Caller(None, BOSS, 1), {"slug": "acme_report"}, [])
    said = dict(asked.show)["Uses a key that is not its own"]
    assert KEY in said and "does not give the app that key" in said
    app_sends._perform_approve(SimpleNamespace(content=asked.content, requester=BOSS))
    assert w.oa.unapproved("acme_report") == []
    assert w.oa.borrowed_key_refusal("acme_report")     # that takes its own yes


def test_a_small_edit_is_not_the_yes_and_a_name_used_again_starts_without_one(w):
    old_record(w, BORROWER, MAKER)
    w.oa.update_app("acme_report", {"display_name": "Tidy"}, actor=BOSS)
    assert w.oa.borrowed_key_refusal("acme_report")
    w.oa.approve_borrowed_key("acme_report", actor=BOSS)
    w.oa.remove_app("acme_report", actor=BOSS)
    old_record(w, BORROWER, MAKER)
    assert w.oa.borrowed_key_refusal("acme_report")


def test_no_other_way_to_the_key_before_the_yes(w, monkeypatch):
    from neo.domain import app_auth, app_automations, app_client, app_runner, app_service
    for m in (app_automations, app_runner, app_service):
        importlib.reload(m)
    old_record(w, BORROWER, MAKER)
    assert "acme_report" in w.conns.shared_session_denial(OTHER, "acme_report")
    row = next(i for i in w.oa._custom_integrations_uncached(
        "default", None, "t", 0) if i.slug == "acme_report")
    assert row.token_file != KEY and "super admin" in row.note
    with pytest.raises(app_client.AppDenied, match="super admin"):
        app_client.AppClient.for_person(OTHER, "acme_report")
    app_automations.set_automation("acme_report", SCRIPT, actor=BOSS)
    started = []
    res = app_runner.run("acme_report", requester=MAKER, launcher=lambda a: started.append(a))
    assert res.status == "refused" and "super admin" in res.error and not started
    old_record(w, {**BORROWER, "slug": "acme_oauth", "kind": "oauth",
                   "auth_url": "https://acme.example/a", "token_url": "https://acme.example/t"},
               MAKER)
    with pytest.raises(app_auth.ClientMissing, match="super admin"):
        app_auth.load_client("acme_oauth")
    old_record(w, {**BORROWER, "slug": "acme_svc", "kind": "service",
                   "start_command": "python3 main.py", "port": 21001}, MAKER)
    calls = []
    monkeypatch.setattr(app_service, "_sudo", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(app_service, "_systemctl", lambda *a, **k: calls.append(a))
    for do in (app_service.install, app_service.start, app_service.restart):
        with pytest.raises(ValueError, match="super admin"):
            do("acme_svc")
    got = app_service._bounce("acme_svc", w.oa.get_spec("acme_svc"), port=21001)
    assert not got["ok"] and "super admin" in got["error"]
    assert calls == []


@pytest.mark.parametrize("stops", [True, False])
def test_a_service_started_before_the_rule_is_stopped_and_named(w, stops):
    from neo.domain import app_service
    importlib.reload(app_service)
    spec = {**BORROWER, "slug": "acme_svc", "kind": "service", "start_command": "x", "port": 21001}
    old_record(w, spec, MAKER)
    down = []

    def take_down(slug, _spec):
        down.append(slug)
        if not stops:
            raise app_service.ServiceStillRunning("ask the administrator")
    rows = app_service.sweep(entries=[("acme_svc", spec, 21001), ("acme_vault_key", {}, 21002)],
                             probe_fn=lambda *a: {"ok": True}, enabled_fn=lambda u: True,
                             take_down_fn=take_down)
    assert down == ["acme_svc"]
    assert [r["state"] for r in rows] == ["down", "healthy"]
    assert "acme_svc" in rows[0]["detail"] and "super admin" in rows[0]["detail"]
    assert ("was stopped" in rows[0]["detail"]) is stops
    assert app_service.sweep_findings(rows)[0][0] == "service_down"


def test_slack_as_shipped_and_the_built_ins_need_no_yes(w):
    from neo.domain import app_seed
    app_seed.ensure()
    assert w.oa.get_spec("slack")
    assert w.oa.borrowed_key_refusal("slack") is None
    assert "super admin" not in (w.conns.shared_session_denial(BOSS, "clickup") or "")
    old_record(w, {**BORROWER, "slug": "clickup", "token_file": "clickup_token.json"}, MAKER)
    assert "super admin" not in (grant(w, BOSS, "clickup").deny_reason or "")


def test_without_a_users_table_nothing_changes(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "one.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    from neo.domain import org_apps as oa
    importlib.reload(oa)
    oa.add_app(dict(BORROWER), created_by=MAKER)
    assert oa.borrowed_key_refusal("acme_report") is None
    oa.update_app("acme_report", {"api_base_url": "https://two.acme.example"}, actor=MAKER)


# --- who uses such an app, and what else leads to a key ------------------------

ACTS = {"go": {"label": "Go", "connection": "clickup", "entry": "scan", "description": "x"}}


def test_a_script_action_on_another_connection_waits_for_a_super_admin(w):
    mine = {"slug": "acme_acts", "display_name": "Acts", "kind": "app", "identity_mode": "org"}
    with pytest.raises(ValueError, match="only a super admin"):
        w.oa.add_app({**mine, "app_actions": ACTS}, created_by=MAKER)
    w.oa.add_app(mine, created_by=MAKER)
    with pytest.raises(ValueError, match="only a super admin"):
        w.oa.update_app("acme_acts", {"app_actions": ACTS}, actor=MAKER)
    old_record(w, {**mine, "app_actions": ACTS}, MAKER)
    assert "clickup" in w.oa.borrowed_key_refusal("acme_acts")
    from neo.domain import app_automations, app_runner
    importlib.reload(app_automations)
    app_automations.set_automation("acme_acts", SCRIPT, actor=BOSS)
    got = app_runner.run("acme_acts", requester=OTHER, entry="scan", credential_slug="clickup",
                         launcher=lambda *a, **k: pytest.fail("it ran"))
    assert not got.ok and "super admin" in str(got), got
    w.oa.approve_borrowed_key("acme_acts", actor=BOSS)
    assert w.oa.borrowed_key_refusal("acme_acts") is None


def test_a_co_owner_cannot_give_such_an_app_to_others(w):
    from neo.core import org_groups
    borrower(w)
    w.oa.add_app({"slug": "acme_own", "display_name": "Own", "kind": "api_key",
                  "identity_mode": "org", "api_base_url": "https://api.acme.example"},
                 created_by=MAKER)
    w.oa.add_owner("acme_own", CO, actor=MAKER)
    gid = org_groups.create_group("Everyone", actor=BOSS)
    gid = gid["id"] if isinstance(gid, dict) else gid
    for slug, ok in (("acme_report", False), ("acme_own", True)):
        for what in (lambda: w.oa.share_app(slug, OTHER, actor=CO),
                     lambda: w.oa.share_app_group(slug, gid, actor=CO),
                     lambda: w.oa.set_visibility(slug, "org", actor=CO),
                     lambda: w.oa.add_owner(slug, OTHER, actor=CO if not ok else MAKER)):
            if ok:
                what()
            else:
                with pytest.raises((PermissionError, ValueError), match="super admin|owner"):
                    what()
    w.oa.set_visibility("acme_report", "private", actor=CO)     # fewer people: always


def test_a_key_file_in_the_apps_own_name_is_its_own(w):
    old_record(w, {"slug": "acme_own", "display_name": "Own", "kind": "api_key",
                   "identity_mode": "org", "token_file": "acme_own_api_key.json",
                   "api_base_url": "https://api.acme.example"}, MAKER)
    assert w.oa.borrowed_key_refusal("acme_own") is None
    w.oa.update_app("acme_own", {"api_base_url": "https://two.acme.example"}, actor=MAKER)


def test_the_name_neo_gives_an_app_next_to_its_own_key_is_the_apps(w, monkeypatch):
    """Neo's own key has the usual name, so the app gets <slug>_app-token.json: no key of Neo's."""
    monkeypatch.setattr(w.oa, "_NEOS_OWN_TOKENS", {*w.oa._NEOS_OWN_TOKENS, "github_reports_token.json"})
    w.oa.add_app({"slug": "github_reports", "display_name": "R", "kind": "api_key", "identity_mode": "org",
                  "api_base_url": "https://api.acme.example"}, created_by=BOSS, visibility="org")
    spec = w.oa.get_spec("github_reports")
    assert spec["token_file"] == "github_reports_app-token.json"
    assert w.oa.borrowed_key_names(spec) == []
    assert w.oa.borrowed_key_names({**spec, "token_file": "github_reports_token.json"})


@pytest.mark.parametrize("spec", [
    {"slug": "acme_x", "token_file": "acme_vault.json"},
    {"slug": "slack_user", "token_file": "slack_user_token.json"}],
    ids=["default file", "slack"])
def test_other_ways_to_a_key_that_is_not_its_own(w, spec):
    old_record(w, {"slug": "acme_vault", "display_name": "V", "kind": "api_key",
                   "identity_mode": "org", "api_base_url": "https://api.acme.example"}, BOSS)
    base = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    old_record(w, {**base, **spec}, MAKER)
    assert w.oa.borrowed_key_refusal(spec["slug"])


def test_names_that_cannot_be_read_are_not_taken_for_none(w, monkeypatch):
    borrower(w)
    from neo.core import org_rows
    def broken(*a, **k):
        raise OSError("unreadable")
    monkeypatch.setattr(org_rows, "list_rows", broken)
    w.oa._borrow_memo.clear()
    with pytest.raises(OSError):
        w.oa.borrowed_key_refusal("acme_report")
    assert not grant(w, OTHER, "acme_report").available


def test_renaming_does_not_take_another_apps_source(w):
    from neo.domain import app_git
    importlib.reload(app_git)
    for slug, by in (("acme_own", MAKER), ("acme_new", OTHER)):
        w.oa.add_app({"slug": slug, "display_name": slug, "kind": "app",
                      "identity_mode": "org"}, created_by=by)
    with pytest.raises(PermissionError):
        app_git.rename("acme_own", "acme_new", actor=OTHER)


def test_a_key_lent_to_another_app_stays_its_own_apps(w):
    for file, slug in (("acme_own_api_key.json", "acme_own"), ("google_reviews_api_key.json", "google_reviews")):
        spec = {**BORROWER, "slug": slug, "token_file": file}
        spec.pop("flag_file")
        old_record(w, spec, MAKER)
        w.oa.add_app({**spec, "slug": "acme_" + slug[:4]}, created_by=BOSS)
        assert w.oa.borrowed_key_refusal(slug) is None
        w.oa.update_app(slug, {"api_base_url": "https://two.acme.example"}, actor=MAKER)


def test_a_new_name_cannot_make_anothers_key_look_borrowed(w):
    old_record(w, {**{k: v for k, v in BORROWER.items() if k != "flag_file"}, "slug": "acme",
                   "token_file": "acme_x_token.json"}, MAKER)
    assert w.oa.borrowed_key_refusal("acme") is None
    with pytest.raises(ValueError, match="another one's"):
        w.oa.add_app({"slug": "acme_x", "display_name": "X", "kind": "app", "identity_mode": "org"},
                     created_by=OTHER)
    assert w.oa.borrowed_key_refusal("acme") is None


@pytest.mark.parametrize("file", ["openai_api_key.json", "anthropic_api_key.json", "groq_api_key.json",
                                  "microsoft_app_secret.json", "homevm_agent_tokens.json",
                                  "wellfound_session.json"])
def test_neos_own_keys_are_never_an_apps_own(w, file):
    old_record(w, {**BORROWER, "slug": file.split("_")[0], "token_file": file}, MAKER)
    assert file in w.oa.borrowed_key_refusal(file.split("_")[0])


def test_a_name_that_fits_two_apps_is_the_longer_ones(w):
    base = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
    old_record(w, {**base, "slug": "hub_portal", "token_file": "hub_portal_key.json"}, OTHER)
    old_record(w, {**base, "slug": "hub", "token_file": "hub_portal_key.json"}, MAKER)
    old_record(w, {**base, "slug": "cal_session"}, OTHER)
    old_record(w, {**base, "slug": "cal", "token_file": "cal_session.json"}, MAKER)
    assert w.oa.borrowed_key_refusal("hub_portal") is None
    assert w.oa.borrowed_key_refusal("hub") and w.oa.borrowed_key_refusal("cal")
    old_record(w, {**base, "slug": "mail", "kind": "browser_session", "login_url": "https://x.example/in"}, OTHER)
    old_record(w, {**base, "slug": "mail_browser", "token_file": "mail_browser_cookies.json"}, MAKER)
    old_record(w, {**base, "slug": "mail_oauth", "token_file": "mail_oauth_client.json"}, MAKER)
    assert w.oa.borrowed_key_refusal("mail_browser") and w.oa.borrowed_key_refusal("mail_oauth")
    assert w.oa.borrowed_key_refusal("mail") is None


def test_a_share_card_for_such_an_app_goes_to_a_super_admin(w):
    from neo.domain import access_requests, share_cards
    borrower(w)
    sql(w, "UPDATE org_apps SET owner_email = ? WHERE slug = 'acme_report'", MAKER)
    w.oa.set_visibility("acme_report", "private", actor=BOSS)
    card = share_cards.marked({"type": "share", "resource": "app", "id": "acme_report", "grantee": OTHER})
    assert share_cards.sharers_of("app", "acme_report") == [BOSS]
    assert access_requests.deciders_of("app_owner", "acme_report") == [BOSS]
    assert access_requests.has_access("app_owner", "acme_report", CO)
    with pytest.raises(share_cards.ShareCardError):
        share_cards.execute(card, MAKER)
    assert share_cards.execute(card, BOSS)["ok"]


def test_a_co_owner_cannot_lend_the_key_through_the_sharing_policy(w, monkeypatch):
    import asyncio
    from neo.core.storage import Store
    from neo.web.routes import api
    borrower(w)
    w.oa.add_app({"slug": "acme_own", "display_name": "Own", "kind": "api_key",
                  "identity_mode": "org", "api_base_url": "https://api.acme.example"}, created_by=CO)
    monkeypatch.setattr(api, "_user_from_session", lambda r: {"email": CO})
    monkeypatch.setattr(api, "_scope", lambda r: CO)
    monkeypatch.setattr(api, "_is_primary_scope", lambda s: False)
    monkeypatch.setattr(api, "_integrations_canon", lambda r: CO)

    def patch(slug, policy):
        async def body():
            return {"policy": policy}
        store = Store(w.db)
        req = SimpleNamespace(json=body, app=SimpleNamespace(state=SimpleNamespace(store=store)))
        return asyncio.run(api.api_connection_sharing(slug, req)).status_code
    assert [patch("acme_report", p) for p in ("org", "approve", "personal")] == [403, 403, 200]
    assert patch("acme_own", "org") == 200


# --- the command --------------------------------------------------------------

def _tool(w, *args, **env):
    return subprocess.run(
        [sys.executable, str(ROOT / "tools/app_run.py"), *args], capture_output=True, text=True,
        cwd=ROOT, timeout=60, env={"PATH": "/usr/bin:/bin", "HOME": str(w.creds.parent),
                                   "NEO_STATE_DB": str(w.db), "NEO_CREDS_DIR": str(w.creds),
                                   "PYTHONPATH": str(ROOT), **env})


def test_the_command_approves_for_a_super_admin_and_never_in_a_turn(w):
    old_record(w, BORROWER, MAKER)
    r = _tool(w, "--waiting-keys")
    assert r.returncode == 0 and r.stdout.startswith("acme_report: ") and KEY in r.stdout, r.stderr
    r = _tool(w, "acme_report", "--approve-key", "--as", MAKER)
    assert r.returncode == 3 and "REFUSED" in r.stderr
    r = _tool(w, "acme_report", "--approve-key", "--as", BOSS, NEO_TURN_TOKEN="invented")
    assert r.returncode == 3 and "own decision" in r.stderr
    w.oa._bump_platform_cache()
    assert w.oa.borrowed_key_refusal("acme_report")
    r = _tool(w, "acme_report", "--approve-key", "--as", BOSS)
    assert r.returncode == 0 and KEY in r.stdout, r.stderr
    assert _tool(w, "--waiting-keys").stdout == "" and _tool(w).returncode == 2
    w.oa._bump_platform_cache()
    assert w.oa.borrowed_key_refusal("acme_report") is None


def test_a_turn_may_not_write_the_approval_itself():
    from neo.core import guard_rules
    assert guard_rules.APP_RUN_WRITE.search("tools/app_run.py x --approve-key --as b@example.com")
    assert guard_rules.DOMAIN_WRITES.search("org_apps.approve_borrowed_key('x', actor='b')")
    assert guard_rules.DOMAIN_WRITES.search("INSERT INTO org_app_borrowed_key_approvals")


# --- the lender is no longer shared -------------------------------------------

def _shared(w, policy, monkeypatch, slug="acme_vault_key"):
    import asyncio
    from neo.core.storage import Store
    from neo.domain import app_service_keys
    from neo.web.routes import api
    monkeypatch.setattr(api, "_scope", lambda r: None)
    asked = []
    monkeypatch.setattr(app_service_keys, "changed", lambda s, files, *a: asked.append((s, files)) or [])

    async def body():
        return {"policy": policy}
    r = SimpleNamespace(session={"user": {"email": BOSS}}, json=body, headers={}, cookies={},
                        app=SimpleNamespace(state=SimpleNamespace(store=Store(w.db))))
    said = json.loads(asyncio.run(api.api_connection_sharing(slug, r)).body)
    assert said["ok"] and asked[0][0] == slug and w.creds / KEY in asked[0][1]
    return said


@pytest.mark.parametrize("policy", ["approve", "personal"])
@pytest.mark.parametrize("deep", [False, True], ids=["usual", "deep record from before"])
def test_a_borrower_waits_again_when_the_key_is_shared_with_fewer(w, monkeypatch, policy, deep):
    borrower(w)
    sql(w, "UPDATE org_apps SET owner_email = ?, created_by = ? WHERE slug = 'acme_report'", MAKER, MAKER)
    if deep:
        spec = json.dumps({**w.oa.get_spec("acme_report"), "note": "?"})
        sql(w, "UPDATE org_apps SET spec_json = ? WHERE slug = 'acme_report'",
            spec.replace('"?"', "[" * 600 + "]" * 600))
        w.oa.approve_borrowed_key("acme_report", actor=BOSS)
    w.oa._bump_platform_cache()
    assert grant(w, MAKER, "acme_report").available
    said = _shared(w, policy, monkeypatch)
    assert "super admin" in said["warning"] and "acme_report" not in said["warning"]
    assert not grant(w, MAKER, "acme_report").available
    w.oa.approve_borrowed_key("acme_report", actor=BOSS)        # knowing that it is not shared
    assert grant(w, MAKER, "acme_report").available
    assert "warning" not in _shared(w, policy, monkeypatch)     # the same again takes nothing
    assert grant(w, MAKER, "acme_report").available


def test_a_borrower_whose_owner_may_still_use_it_keeps_it(w, monkeypatch):
    sql(w, "UPDATE users SET is_primary = 1 WHERE email = ?", BOSS)
    monkeypatch.setattr(w.conns, "_primary", lambda: BOSS)
    borrower(w)
    assert "warning" not in _shared(w, "personal", monkeypatch)
    assert w.oa.borrowed_key_approval("acme_report")


def test_a_key_of_their_own_does_not_keep_the_yes_for_the_shared_one(w, monkeypatch):
    borrower(w)
    sql(w, "UPDATE org_apps SET owner_email = ? WHERE slug = 'acme_report'", MAKER)
    w.oa._bump_platform_cache()
    own = w.creds / "users" / MAKER / KEY
    own.parent.mkdir(parents=True)
    own.write_text('{"api_key": "invented too"}')
    real = w.conns.credentials_for
    monkeypatch.setattr(w.conns, "credentials_for", lambda who, slug, **k: SimpleNamespace(
        available=True, token_path=str(own)) if slug == "acme_vault_key" and who == MAKER
        else real(who, slug, **k))
    assert "super admin" in _shared(w, "personal", monkeypatch)["warning"]
    assert not w.oa.borrowed_key_approval("acme_report")


def test_sharing_with_more_people_or_another_connection_takes_nothing(w, monkeypatch):
    borrower(w)
    sql(w, "UPDATE org_apps SET owner_email = ? WHERE slug = 'acme_report'", MAKER)
    w.oa._bump_platform_cache()
    _shared(w, "org", monkeypatch)
    assert w.oa.borrowed_key_approval("acme_report")
    assert w.oa.withdraw_borrow_approvals("acme_own", [w.creds / "acme_own_token.json"]) == []
    assert w.oa.borrowed_key_approval("acme_report")


@pytest.mark.parametrize("record", ["[]", "{}", "7", '{"slug": 7}', "\xff", '{"slug": "acme_lost", "x": "\xff"}'])
def test_an_app_whose_record_is_damaged_stops_no_other_and_keeps_its_key(w, record):
    """One bad row used to stop every other app; and its key is not up for grabs."""
    borrower(w)
    conn = w.oa._conn()
    conn.execute("INSERT INTO org_apps (slug, spec_json, created_by, created_at)"
                 " VALUES ('acme_lost', CAST(? AS TEXT), ?, 1)", (record.encode("latin-1"), MAKER))
    conn.commit()
    conn.close()
    w.oa._bump_registry_cache()
    assert [s["slug"] for s in w.oa.list_specs()].count("acme_lost") == 0
    assert w.oa.borrowed_key_refusal("acme_report") is None and grant(w, BOSS, "acme_report").available
    assert not grant(w, MAKER, "acme_lost").available
    assert w.oa.borrowed_key_names({"slug": "acme_lost_two", "kind": "service",
                                    "token_file": "acme_lost_api_key.json"}) == ["acme_lost_api_key.json"]


# --- a new name that an older app's key would hang on ---------------------------

@pytest.mark.parametrize("old, new", [("acme_crm_token", "acme_crm"), ("acme_crm_oauth_client", "acme_crm"),
                                      ("acme_crm_browser_session", "acme_crm")])
@pytest.mark.parametrize("who", [MAKER, BOSS])
def test_a_new_app_locks_nobody_out_of_an_older_one_that_uses_no_key(w, old, new, who):
    """'crm' always owns crm_token.json, and that is what an app called crm_token
    without a key reads: from then on it would count as using crm's key."""
    w.oa.add_app({"slug": old, "display_name": "Counts tokens", "kind": "service", "identity_mode": "org",
                  "start_command": "python app.py"}, created_by=BOSS, visibility="org")
    w.oa.add_owner(old, CO, actor=BOSS)
    w.oa.update_app(old, {"note": "one"}, actor=CO)
    with pytest.raises(ValueError, match="choose another (file )?name"):
        w.oa.add_app({"slug": new, "display_name": "CRM", "kind": "api_key", "identity_mode": "org",
                      "api_base_url": "https://api.acme.example"}, created_by=who)
    assert w.oa.get_spec(new) is None
    w.oa.update_app(old, {"note": "two"}, actor=CO)
    assert w.oa.get_spec(old)["note"] == "two" and w.oa.borrowed_key_refusal(old) is None


def test_an_app_that_names_its_key_takes_no_other_name(w):
    """acme_crm_token keeps its key under a name of its own, so 'acme_crm' is free."""
    w.oa.add_app({"slug": "acme_crm_token", "display_name": "Tokens", "kind": "api_key",
                  "identity_mode": "org", "api_base_url": "https://api.acme.example"}, created_by=BOSS)
    w.oa.add_app({"slug": "acme_crm", "display_name": "CRM", "kind": "api_key", "identity_mode": "org",
                  "api_base_url": "https://api.acme.example"}, created_by=MAKER)
    assert w.oa.borrowed_key_refusal("acme_crm_token") is None


# --- a damaged database ----------------------------------------------------------

@pytest.mark.parametrize("value", ["'soon'", "9e999", "X'ff'", "NULL", "'12 May'"])
def test_a_registration_time_that_is_no_number_breaks_no_list(w, value):
    w.oa.add_app({"slug": "acme_when", "display_name": "When", "kind": "service", "identity_mode": "org",
                  "start_command": "python app.py"}, created_by=MAKER, visibility="org")
    sql(w, f"UPDATE org_apps SET created_at = {value} WHERE slug = 'acme_when'")
    w.oa._bump_registry_cache()
    rows = {s["slug"]: s for s in w.oa._list_specs_uncached(stamped=True)}
    assert {"acme_when", "acme_vault_key"} <= set(rows)
    assert rows["acme_when"]["_stamp"] == w.oa.record_stamp("acme_when")
    assert w.oa.custom_integrations()
    w.oa.update_app("acme_when", {"note": "kept"}, actor=MAKER)
    assert w.oa.remove_app("acme_when", actor=MAKER)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize("record", [
    '{"slug": "acme_lost", "token_file": "acme_special_key.json", "display_na',
    '{"slug": "acme_lost", "kind": api_key", "token_file" : "acme_special_key.json"}',
    '{"slug": "acme_lost", "token_file": "acme_special\\u005fkey.json", "x": ' + "[" * 200_000,
])
def test_the_key_a_cut_off_record_names_is_not_up_for_grabs(w, record, encoding):
    conn = w.oa._conn()
    conn.execute("INSERT INTO org_apps (slug, spec_json, created_by, created_at)"
                 " VALUES ('acme_lost', ?, ?, 1)", (record.encode(encoding), BOSS))
    conn.commit()
    conn.close()
    w.oa._bump_registry_cache()
    (w.creds / "acme_special_key.json").write_text('{"api_key": "invented"}')
    assert "acme_special_key.json" in w.oa._credential_names_in_use(strict=True)
    # The app whose name fits that file neither gets it nor deletes it.
    with pytest.raises(ValueError):
        w.oa.add_app({"slug": "acme_special_key", "display_name": "S", "kind": "service", "identity_mode": "org",
                      "start_command": "python app.py"}, created_by=MAKER)
    old_record(w, {"slug": "acme_special", "display_name": "S", "kind": "api_key", "identity_mode": "org",
                   "token_file": "acme_special_key.json"}, MAKER)
    w.oa.remove_app("acme_special", actor=MAKER)
    assert (w.creds / "acme_special_key.json").exists()


# --- two saves at the same moment --------------------------------------------------

def _meanwhile(w, monkeypatch, other):
    """``other`` lands after the checks of the next save and before its write."""
    real = w.oa._save_carries_approval

    def hook(*a):
        monkeypatch.setattr(w.oa, "_save_carries_approval", real)
        got = real(*a)
        other()
        return got
    monkeypatch.setattr(w.oa, "_save_carries_approval", hook)


CRM = {"slug": "acme_crm", "display_name": "CRM", "kind": "api_key", "identity_mode": "org",
       "api_base_url": "https://api.acme.example"}


@pytest.mark.parametrize("other", [
    {**CRM, "slug": "acme_desk", "token_file": "acme_crm_token.json"},
    {"slug": "acme_crm_token", "display_name": "T", "kind": "service", "identity_mode": "org",
     "start_command": "python app.py"},
])
def test_a_key_file_that_became_another_apps_during_the_save_is_not_shared(w, monkeypatch, other):
    _meanwhile(w, monkeypatch, lambda: w.oa.add_app(dict(other), created_by=BOSS))
    with pytest.raises(ValueError):
        w.oa.add_app(dict(CRM), created_by=MAKER)
    assert w.oa.get_spec("acme_crm") is None and w.oa.get_spec(other["slug"])


def test_a_key_filed_during_the_save_is_not_picked_up(w, monkeypatch):
    _meanwhile(w, monkeypatch, lambda: (w.creds / "acme_crm_token.json").write_text("{}"))
    with pytest.raises(ValueError):
        w.oa.add_app(dict(CRM), created_by=MAKER)
    assert w.oa.get_spec("acme_crm") is None


def test_an_edit_takes_no_key_file_that_became_another_apps_meanwhile(w, monkeypatch):
    w.oa.add_app(dict(CRM), created_by=MAKER)
    _meanwhile(w, monkeypatch, lambda: w.oa.add_app(
        {**CRM, "slug": "acme_desk", "token_file": "acme_crm.json"}, created_by=BOSS))
    with pytest.raises(ValueError):
        w.oa.update_app("acme_crm", {"token_file": None}, actor=MAKER)
    assert w.oa.get_spec("acme_crm")["token_file"] == "acme_crm_token.json"


@pytest.mark.parametrize("name", ["7", "[1]", "null", "true", '{"a": 1}', None])
def test_an_app_whose_name_is_no_text_does_not_stop_the_app_store(w, monkeypatch, name):
    from neo.domain import app_store
    spec = {**CRM, "display_name": json.loads(name)} if name else {k: v for k, v in CRM.items() if k != "display_name"}
    old_record(w, spec, MAKER)
    monkeypatch.setattr(app_store, "latest_installable", lambda slug: {
        "version": "1.0.0", "notes": "", "permissions": [], "egress": []})
    got = {a["slug"]: a["name"] for a in app_store.catalog(BOSS)}
    assert got["acme_crm"] == "acme_crm" and got["acme_vault_key"] == "Vault"


# --- an app of kind "app" is no connection: its key is read from <slug>.json ------

PLAIN = {"slug": "acme_crm_token", "display_name": "Plain", "kind": "app", "identity_mode": "org",
         "token_file": "acme_crm_token_token.json"}


def test_a_plain_app_cannot_name_one_key_and_read_another(w):
    with pytest.raises(ValueError, match="acme_crm_token.json"):
        w.oa.add_app(dict(PLAIN), created_by=MAKER)
    with pytest.raises(ValueError, match="clickup_token.json"):
        w.oa.add_app({**PLAIN, "slug": "clickup_token", "token_file": "clickup_token_token.json"},
                     created_by=MAKER)
    w.oa.add_app({**PLAIN, "slug": "acme_plain", "token_file": "acme_plain_token.json"}, created_by=MAKER)
    assert w.oa.borrowed_key_refusal("acme_plain") is None


def test_a_connection_that_becomes_a_plain_app_reaches_no_other_key(w):
    w.oa.add_app({**CRM, "slug": "acme_crm_token"}, created_by=MAKER)
    with pytest.raises(ValueError):
        w.oa.update_app("acme_crm_token", {"kind": "app"}, actor=MAKER)
    assert w.oa.get_spec("acme_crm_token")["kind"] == "api_key"


def test_an_older_plain_app_gets_no_key_of_another_app(w):
    from neo.domain import app_runner
    w.oa.add_app(dict(CRM), created_by=BOSS, visibility="org")
    old_record(w, PLAIN, MAKER)
    mine = w.creds / "users" / OTHER
    mine.mkdir(parents=True)
    (mine / "acme_crm_token.json").write_text('{"api_key": "invented"}')
    assert w.oa.borrowed_key_names(w.oa.get_spec("acme_crm_token")) == ["acme_crm_token.json"]
    assert not grant(w, OTHER, "acme_crm_token").available
    got = app_runner._identity_for(OTHER, "acme_crm_token", w.oa.get_spec("acme_crm_token"), None)
    assert not got.get("secret") and "no super admin has approved" in got["deny_reason"]


def test_a_new_app_takes_no_key_a_plain_app_reads(w):
    old_record(w, PLAIN, MAKER)
    with pytest.raises(ValueError, match="another name"):
        w.oa.add_app(dict(CRM), created_by=OTHER)


def test_the_list_of_connections_reads_all_records_once_not_once_per_app(w, monkeypatch):
    for i in range(12):
        old_record(w, {**CRM, "slug": f"acme_n{i}", "token_file": f"acme_n{i}_token.json"}, MAKER)
    names, own = [], w.oa._own_credential_names
    monkeypatch.setattr(w.oa, "_own_credential_names", lambda s: names.append(1) or own(s))
    calls, real = [], w.oa._every_record
    monkeypatch.setattr(w.oa, "_every_record", lambda: calls.append(1) or real())
    w.oa._bump_platform_cache()
    w.oa._borrow_memo.clear()
    rows = {r.slug: r for r in w.oa.custom_integrations()}
    assert rows["acme_n11"].token_file == "acme_n11_token.json" and len(calls) <= 2
    assert len(names) <= 3 * len(rows)      # not once for each pair of apps


# --- what the second review found in the fixes above ------------------------------

TOKENS = {"slug": "acme_crm_token", "display_name": "T", "kind": "service", "identity_mode": "org",
          "start_command": "python app.py"}


def test_a_server_without_users_loads_both_names_in_any_order(w):
    """Nothing is locked there, so there is nothing to protect."""
    sql(w, "DROP TABLE users")
    w.oa.add_app(dict(TOKENS), created_by=BOSS)
    w.oa.add_app(dict(CRM), created_by=BOSS)
    assert w.oa.get_spec("acme_crm")


def test_the_refusal_of_a_name_says_what_frees_it(w):
    w.oa.add_app(dict(TOKENS), created_by=BOSS)
    with pytest.raises(ValueError, match="token_file"):
        w.oa.add_app(dict(CRM), created_by=BOSS)
    w.oa.update_app("acme_crm_token", {"token_file": "acme_crm_token_token.json"}, actor=BOSS)
    w.oa.add_app(dict(CRM), created_by=BOSS)


@pytest.mark.parametrize("raw", ['{"slug": "acme_crm_token", "ki', "", "[1]"])
def test_a_record_that_cannot_be_read_blocks_no_new_name(w, raw):
    old_record(w, TOKENS, MAKER)
    sql(w, "UPDATE org_apps SET spec_json = ? WHERE slug = 'acme_crm_token'", raw)
    w.oa._bump_platform_cache()
    w.oa.add_app(dict(CRM), created_by=OTHER)
    assert w.oa.borrowed_key_refusal("acme_crm") is None


@pytest.mark.parametrize("raw", [
    '{"slug": "acme_lost", "oauth": {"token_file": "acme_inner.json"}, "token_file": "acme_special_key.json", "x',
    '{"slug": "acme_lost", "token_file": "acme_inner.json", "token_file": "acme_special_key.json", "x'])
def test_every_key_a_cut_off_record_names_stays_taken(w, raw):
    old_record(w, {**CRM, "slug": "acme_lost"}, MAKER)
    sql(w, "UPDATE org_apps SET spec_json = ? WHERE slug = 'acme_lost'", raw)
    assert {"acme_inner.json", "acme_special_key.json"} <= w.oa._credential_names_in_use()


def test_the_second_check_looks_at_the_record_of_the_same_org(w):
    w.oa.add_app(dict(CRM), created_by=MAKER, org="two")
    (w.creds / "acme_crm_token.json").write_text("{}")
    assert w.oa.update_app("acme_crm", {"note": "mine"}, actor=MAKER, org="two")["note"] == "mine"


def test_a_co_owner_removed_during_their_save_changes_nothing(w, monkeypatch):
    w.oa.add_app(dict(CRM), created_by=MAKER)
    w.oa.add_owner("acme_crm", CO, actor=MAKER)
    _meanwhile(w, monkeypatch, lambda: sql(w, "DELETE FROM org_app_owners WHERE slug = 'acme_crm'"))
    with pytest.raises(ValueError, match="can edit"):
        w.oa.update_app("acme_crm", {"api_base_url": "https://co.example"}, actor=CO)
    assert w.oa.get_spec("acme_crm")["api_base_url"] == CRM["api_base_url"]


@pytest.mark.parametrize("value", ["1700000000", "1700000000.5", "'soon'", "9e999", "X'ff'", "NULL"])
@pytest.mark.parametrize("older", [False, True])
def test_a_registration_time_that_is_no_number_loses_no_claim(w, value, older):
    """The claim must outlive the port of its own install, also in a database
    that still has the trigger of an earlier version."""
    from neo.domain import app_leftovers as al
    w.oa.add_app({**TOKENS, "slug": "acme_svc"}, created_by=MAKER)
    sql(w, f"UPDATE org_apps SET created_at = {value} WHERE slug = 'acme_svc'")
    conn = w.oa._conn()
    if older:
        conn.execute(al._CLAIM_DDL)
        conn.execute("CREATE TRIGGER app_service_data_outdated AFTER UPDATE OF spec_json ON org_apps"
                     " BEGIN DELETE FROM app_service_data WHERE slug = NEW.slug AND registration IS NOT"
                     " (COALESCE(NEW.created_by, '') || '|' || COALESCE(NEW.created_at, 0)); END")
    me, owner, _, _ = al._look(conn, "acme_svc")
    al._claim(conn, "acme_svc", me, owner)
    conn.execute("UPDATE org_apps SET spec_json = json_set(spec_json, '$.port', 8999)"
                 " WHERE slug = 'acme_svc'")
    kept = al._look(conn, "acme_svc")[2:]
    conn.commit()
    conn.close()
    assert kept[0] is not None and kept[1] is True


OWN = {k: v for k, v in BORROWER.items() if k not in ("token_file", "flag_file")}
KEYLESS = {"slug": "foo_token", "display_name": "Desk", "kind": "service", "identity_mode": "org",
           "start_command": "python3 main.py"}


@pytest.mark.parametrize("who", [MAKER, BOSS])
def test_a_new_name_cannot_lock_a_keyless_app_that_was_there_first(w, who):
    w.oa.add_app(KEYLESS, created_by=BOSS, visibility="org")
    w.oa.add_owner("foo_token", CO, actor=BOSS)
    with pytest.raises(ValueError, match="foo_token.json is (where another app keeps its key|read by the app)"):
        w.oa.add_app({**OWN, "slug": "foo"}, created_by=who)
    assert w.oa.get_spec("foo") is None
    assert w.oa.borrowed_key_names(w.oa.get_spec("foo_token")) == []
    w.oa.update_app("foo_token", {"start_command": "python3 other.py"}, actor=CO)
    # Nor by naming the file later, and what is no such name still works.
    w.oa.add_app({**OWN, "slug": "food"}, created_by=who)
    w.oa.add_app({**KEYLESS, "slug": "food_x"}, created_by=BOSS)
    with pytest.raises(ValueError, match="food_x.json"):
        w.oa.update_app("food", {"token_file": "food_x.json"}, actor=who)
    w.oa.update_app("food", {"note": "fine"}, actor=who)


def test_a_pair_from_before_can_still_be_edited(w):
    old_record(w, KEYLESS, BOSS)
    old_record(w, {**OWN, "slug": "foo"}, MAKER)
    w.oa.update_app("foo", {"note": "fine"}, actor=MAKER)
    w.oa.add_app({**OWN, "slug": "foo", "note": "again"}, created_by=MAKER)


@pytest.mark.parametrize("edit", [False, True])
def test_the_key_check_holds_until_the_record_is_in(w, monkeypatch, edit):
    """Another app may be saved between the check and the write."""
    if edit:
        w.oa.add_app({**KEYLESS, "slug": "hub"}, created_by=MAKER)
    plain, done = w.oa._save_carries_approval, []

    def meanwhile(slug, *a):
        if slug == "hub" and not done:
            done.append(1)
            w.oa.add_app({**OWN, "slug": "zed", "token_file": "hub_token.json"},
                         created_by=BOSS)
        return plain(slug, *a)

    monkeypatch.setattr(w.oa, "_save_carries_approval", meanwhile)
    with pytest.raises(ValueError, match="not this app's own|changed by someone"):
        if edit:
            w.oa.update_app("hub", {"token_file": "hub_token.json"}, actor=MAKER)
        else:
            w.oa.add_app({**OWN, "slug": "hub"}, created_by=MAKER)
    assert done and (w.oa.get_spec("hub") or {}).get("token_file") is None


@pytest.mark.parametrize("q,a", [
    ("UPDATE org_apps SET created_at = ? WHERE slug = 'acme_odd'", ("soon",)),
    ("UPDATE org_apps SET created_at = ? WHERE slug = 'acme_odd'", (b"\xff",)),
    ("UPDATE org_apps SET created_at = ? WHERE slug = 'acme_odd'", (float("inf"),)),
    ("UPDATE org_apps SET owner_email = ? WHERE slug = 'acme_odd'", (b"\xff\xfe",)),
    ("INSERT INTO org_app_group_shares (slug, group_id, shared_by, created_at) VALUES ('acme_odd', ?, 'x', 1)",
     ("team",)),
    ("INSERT INTO org_app_shares (slug, email, shared_by, created_at) VALUES ('acme_odd', ?, 'x', 1)", (b"\xff",)),
    ("INSERT INTO org_app_owners (slug, email, granted_by, created_at) VALUES ('acme_odd', ?, 'x', 1)", (b"\xff",)),
    ("UPDATE org_apps SET spec_json = replace(spec_json, '\"acme_odd\"', ?) WHERE slug = 'acme_odd'",
     ('"\\ud800"',))])
def test_a_damaged_column_breaks_no_list(w, q, a):
    from neo.core import integrations_registry as reg
    from neo.domain import app_store
    for slug in ("acme_odd", "acme_fine"):
        w.oa.add_app({**OWN, "slug": slug}, created_by=MAKER, visibility="org")
    sql(w, q, *a)
    w.oa._bump_platform_cache()
    w.conns._hidden_memo.clear()
    rows = w.oa.list_specs(viewer=OTHER, stamped=True)
    assert {"acme_fine", "acme_odd"} <= {s["slug"] for s in rows}
    json.dumps(rows, ensure_ascii=False).encode()
    assert {s["slug"]: s["_stamp"] for s in rows}["acme_odd"] == w.oa.record_stamp("acme_odd")
    assert "acme_fine" in {r["slug"] for r in reg.list_groups(OTHER)["rows"]}
    assert w.oa.home_tiles() and app_store.catalog(OTHER) == []
    w.oa.list_group_shares("acme_odd")
    w.oa.can_view("acme_odd", OTHER)


def test_the_app_store_sorts_whatever_an_app_is_called(w, monkeypatch):
    from neo.domain import app_store
    for slug in ("acme_odd", "acme_fine"):
        w.oa.add_app({**OWN, "slug": slug}, created_by=MAKER, visibility="org")
    old_record(w, {**OWN, "slug": "acme_odd", "display_name": 7}, MAKER)
    monkeypatch.setattr(app_store, "latest_installable", lambda s: {
        "version": "1.0.0", "notes": "", "permissions": [], "egress": []})
    assert {"acme_fine", "acme_odd"} <= {a["slug"] for a in app_store.catalog(OTHER)}

    def damaged(slug):
        if slug == "acme_odd":
            raise ValueError("a release that cannot be read")
        return {"version": "1.0.0", "notes": "", "permissions": [], "egress": []}
    monkeypatch.setattr(app_store, "latest_installable", damaged)
    assert "acme_fine" in {a["slug"] for a in app_store.catalog(OTHER)}


def test_a_page_with_half_a_letter_is_sent():
    from starlette.responses import HTMLResponse

    from neo.web import plain_json
    plain_json.install()
    assert HTMLResponse("<p>a\ud800\u00e9</p>").body == "<p>a?\u00e9</p>".encode()
    assert HTMLResponse(b"\xff").body == b"\xff" and HTMLResponse(None).body == b""


@pytest.mark.parametrize("on", [5, True, {"ended": 1}])
def test_an_odd_old_hook_stops_no_other_app(w, on):
    from neo.domain import voice_hooks
    old_record(w, {**OWN, "slug": "acme_odd", "app_actions": {"go": {"entry": "x", "on": on}}}, MAKER)
    assert voice_hooks.subscribers(OTHER, next(iter(voice_hooks.EVENTS))) == []


@pytest.mark.parametrize("who", [MAKER, BOSS])
@pytest.mark.parametrize("first,then", [
    ({"slug": "foo_token", "token_file": "foo_token.json"}, "foo"),
    ({"slug": "bar", "token_file": "bar_api_token.json"}, "bar_api")])
def test_a_new_name_cannot_lock_an_app_that_names_its_own_file(w, who, first, then):
    old_record(w, {**OWN, **first}, BOSS)
    was = w.oa.borrowed_key_names(w.oa.get_spec(first["slug"]))
    with pytest.raises(ValueError):
        w.oa.add_app({**OWN, "slug": then}, created_by=who)
    assert w.oa.get_spec(then) is None
    assert w.oa.borrowed_key_names(w.oa.get_spec(first["slug"])) == was == []


@pytest.mark.parametrize("q,a", [
    ("INSERT INTO org_app_group_shares (slug, group_id, shared_by, created_at) VALUES ('acme_own', ?, 'x', 1)",
     ("team",)),
    ("INSERT INTO org_app_shares (slug, email, shared_by, created_at) VALUES"
     " ('acme_own', CAST(? AS TEXT), 'x', 1)", (b"\xff",)),
    ("INSERT INTO org_app_owners (slug, email, granted_by, created_at) VALUES"
     " ('acme_own', CAST(? AS TEXT), 'x', 1)", (b"\xff",)),
    ("UPDATE org_apps SET owner_email = CAST(? AS TEXT) WHERE slug = 'acme_own'", (b"\xff",)),
    ("UPDATE org_apps SET visibility = ? WHERE slug = 'acme_own'", (b"\xff",))])
def test_a_damaged_row_gives_a_private_key_to_nobody(w, q, a):
    w.oa.add_app({**OWN, "slug": "acme_own"}, created_by=MAKER, visibility="private")
    (w.creds / "acme_own_token.json").write_text('{"api_key": "invented"}')
    w.conns._hidden_memo.clear()
    assert not grant(w, OTHER, "acme_own").available
    sql(w, q, *a)
    w.oa._bump_platform_cache()
    w.conns._hidden_memo.clear()
    assert not grant(w, OTHER, "acme_own").available
    assert not w.oa.can_view("acme_own", OTHER)
    facts = w.oa.authz_facts("acme_own", OTHER)
    json.dumps([facts, w.oa.list_specs(viewer=BOSS, stamped=True)])


def test_an_edit_approves_no_borrower_whose_record_has_lost_its_name(w):
    old_record(w, BORROWER, MAKER)
    sql(w, "UPDATE org_apps SET spec_json = replace(spec_json, '\"slug\": \"acme_report\"', '\"slug\": \"\"')"
           " WHERE slug = 'acme_report'")
    w.oa._bump_platform_cache()
    assert w.oa.get_spec("acme_report")["slug"] == "acme_report"
    assert not grant(w, MAKER, "acme_report").available
    w.oa.update_app("acme_report", {"note": "a word"}, actor=BOSS)
    w.conns._hidden_memo.clear()
    assert not grant(w, MAKER, "acme_report").available


@pytest.mark.parametrize("enc", ["utf-8-sig", "utf-16"])
@pytest.mark.parametrize("as_text", [False, True])
def test_a_record_in_another_encoding_keeps_its_port_and_opens(w, enc, as_text):
    if as_text and enc == "utf-16":
        pytest.skip("SQLite ends such text at its first zero byte")
    w.oa.add_app({**KEYLESS, "slug": "desk"}, created_by=BOSS, visibility="org")
    port = w.oa.assign_service_port("desk")
    text = json.dumps({**w.oa.get_spec("desk"), "port": port}).encode(enc)
    sql(w, "UPDATE org_apps SET spec_json = " + ("CAST(? AS TEXT)" if as_text else "?")
           + " WHERE slug = 'desk'", text)
    w.oa._bump_platform_cache()
    w.oa.add_app({**KEYLESS, "slug": "desk_two"}, created_by=BOSS)
    assert w.oa.assign_service_port("desk_two") != port
    assert w.oa.authz_facts("desk", OTHER)["spec"]["port"] == port
    w.oa.update_app("desk", {"note": "fine"}, actor=BOSS)
    assert w.oa.get_spec("desk")["port"] == port


def test_an_odd_old_host_drops_no_other_sign_in(w):
    from neo.domain import social_browser as sb
    web = {"display_name": "Web", "kind": "browser_session", "identity_mode": "org",
           "login_url": "https://acme.example"}
    old_record(w, {**web, "slug": "web_odd", "egress_domains": ["[x"]}, MAKER)
    old_record(w, {**web, "slug": "web_fine", "egress_domains": ["id.acme.example"]}, MAKER)
    sb.bump_runtime_platforms()
    platforms, specs = sb._runtime_platforms()
    sb.bump_runtime_platforms()
    assert "web_fine" in platforms and specs["web_fine"]["extra_domains"] == ["acme.example"]
    assert "web_odd" not in platforms


@pytest.mark.parametrize("kind,helps", [("app", False), ("service", True)])
def test_a_refused_name_gives_only_advice_that_works(w, kind, helps):
    """A plain app's key file name is not looked at, so naming one frees nothing."""
    older = {"slug": "acme_crm_token", "display_name": "Acme tokens", "kind": kind,
             "identity_mode": "org", **({"start_command": "python app.py"} if helps else {})}
    w.oa.add_app(older, created_by=BOSS)
    with pytest.raises(ValueError, match="choose another name") as why:
        w.oa.add_app(dict(CRM), created_by=MAKER)
    assert ("token_file" in str(why.value)) is helps
    w.oa.update_app("acme_crm_token", {"token_file": "acme_crm_token_token.json"}, actor=BOSS)
    if helps:
        w.oa.add_app(dict(CRM), created_by=MAKER)
    else:
        with pytest.raises(ValueError, match="choose another name"):
            w.oa.add_app(dict(CRM), created_by=MAKER)
