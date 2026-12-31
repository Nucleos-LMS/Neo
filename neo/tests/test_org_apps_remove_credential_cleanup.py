"""remove_app() must scrub credential bytes, not just the DB row.

Marketplace delete/re-add audit (Alex: "you should be able to
delete connections and then add them back again from an app marketplace"):
``add_app`` defaults ``token_file``/``flag_file`` to ``f"{slug}_..."``, and
the slug is derived from the app name, so deleting "Acme Expense" and then
re-adding "Acme Expense" lands on the exact same filenames. Before this fix,
``remove_app`` dropped the DB row but left the token/flag on disk — a fresh
re-add of the same slug silently inherited the DELETED app's credential and
reported itself "connected" before anyone supplied a new one.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
@pytest.fixture()
def apps(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "orgapps.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    import importlib
    from neo.domain import org_apps
    importlib.reload(org_apps)
    return org_apps


def _spec(**over):
    base = {
        "slug": "acme_expense",
        "display_name": "Acme Expense",
        "kind": "api_key",
        "identity_mode": "org",
        "category": "Finance",
    }
    base.update(over)
    return base


def test_remove_app_deletes_the_flat_token_and_flag(apps, tmp_path):
    apps.add_app(_spec(), created_by="alex@example.com")
    creds = tmp_path / "creds"
    creds.mkdir(parents=True, exist_ok=True)
    token = creds / "acme_expense_token.json"
    flag = creds / "acme_expense_enabled.flag"
    token.write_text("{}")
    flag.write_text("")

    assert apps.remove_app("acme_expense", actor="alex@example.com")

    assert not token.exists()
    assert not flag.exists()


def test_remove_app_deletes_every_per_user_credential(apps, tmp_path):
    apps.add_app(_spec(identity_mode="personal"), created_by="alex@example.com")
    creds = tmp_path / "creds"
    for user in ("alex@example.com", "blair@example.com"):
        d = creds / "users" / user
        d.mkdir(parents=True, exist_ok=True)
        (d / "acme_expense_token.json").write_text("{}")
        (d / "acme_expense_enabled.flag").write_text("")

    assert apps.remove_app("acme_expense", actor="alex@example.com")

    for user in ("alex@example.com", "blair@example.com"):
        d = creds / "users" / user
        assert not (d / "acme_expense_token.json").exists()
        assert not (d / "acme_expense_enabled.flag").exists()


def test_reregistering_the_same_slug_starts_disconnected(apps, tmp_path):
    """The actual end-to-end promise: delete, then add it back, and the
    fresh record must NOT read as already connected."""
    apps.add_app(_spec(), created_by="alex@example.com")
    creds = tmp_path / "creds"
    creds.mkdir(parents=True, exist_ok=True)
    (creds / "acme_expense_token.json").write_text('{"api_key": "stale-secret"}')

    assert apps.remove_app("acme_expense", actor="alex@example.com")
    apps.add_app(_spec(), created_by="alex@example.com")  # "add it back"

    assert not (creds / "acme_expense_token.json").exists()


def test_remove_app_survives_a_missing_creds_dir(apps):
    """No token was ever written — cleanup must not raise."""
    apps.add_app(_spec(), created_by="alex@example.com")
    assert apps.remove_app("acme_expense", actor="alex@example.com")


def test_remove_app_on_unknown_slug_is_a_noop(apps):
    # actor=None is the trusted-internal-cleanup path (no owner gate), so
    # this exercises the "nothing to delete" branch cleanly.
    assert apps.remove_app("never_existed", actor=None) is False


# --- ownership: an app may only ever delete inside its own name space -------
#
# (Alex: "fix the borrowed-credential deletion first"). token_file
# is a settable field, and pointing it at an EXISTING vault credential is the
# supported way to reuse a key instead of minting a second one — sample_portal
# reuses clickup_token.json. Unlinking whatever the record names would then
# delete the ClickUp credential for every other caller.


def test_remove_app_never_deletes_a_borrowed_credential(apps, tmp_path):
    """The sample_portal case: the record POINTS AT a shared credential it
    does not own, so removing the app must leave those bytes alone."""
    apps.add_app(
        _spec(slug="sample_portal", display_name="Sentinel Portal", kind="service",
              start_command="node server.mjs",
              token_file="clickup_token.json",
              flag_file="clickup_enabled.flag"),
        created_by="alex@example.com",
    )
    creds = tmp_path / "creds"
    creds.mkdir(parents=True, exist_ok=True)
    shared_token = creds / "clickup_token.json"
    shared_flag = creds / "clickup_enabled.flag"
    shared_token.write_text('{"api_key": "the-real-clickup-key"}')
    shared_flag.write_text("")

    assert apps.remove_app("sample_portal", actor="alex@example.com")

    assert shared_token.exists(), "removing a borrower deleted the lender's key"
    assert shared_flag.exists()
    assert shared_token.read_text() == '{"api_key": "the-real-clickup-key"}'


def test_remove_app_still_deletes_its_own_slug_named_files(apps, tmp_path):
    """Ownership is the slug name space, so a borrower still cleans up any
    credential filed under its OWN name."""
    apps.add_app(
        _spec(slug="sample_portal", display_name="Sentinel Portal", kind="service",
              start_command="node server.mjs",
              token_file="clickup_token.json"),
        created_by="alex@example.com",
    )
    creds = tmp_path / "creds"
    creds.mkdir(parents=True, exist_ok=True)
    own = creds / "sample_portal_token.json"
    own.write_text("{}")

    assert apps.remove_app("sample_portal", actor="alex@example.com")
    assert not own.exists()


def test_remove_app_deletes_browser_session_capture_files(apps, tmp_path):
    """browser_platforms derives the capture filenames from the slug, so they
    are owned too — and the old version never cleaned them up."""
    apps.add_app(
        _spec(slug="acme_portal", kind="browser_session",
              login_url="https://portal.acme.com/login"),
        created_by="alex@example.com",
    )
    creds = tmp_path / "creds"
    creds.mkdir(parents=True, exist_ok=True)
    cookies = creds / "acme_portal_browser_cookies.json"
    session = creds / "acme_portal_browser_session.json"
    cookies.write_text("[]")
    session.write_text("{}")

    assert apps.remove_app("acme_portal", actor="alex@example.com")
    assert not cookies.exists()
    assert not session.exists()


def test_a_live_borrower_keeps_the_lenders_credential_alive(apps, tmp_path):
    """Delete the app that OWNS the file while another record still points at
    it: the borrower is using those bytes, so they stay."""
    apps.add_app(_spec(slug="acme_expense"), created_by="alex@example.com")
    apps.add_app(
        _spec(slug="acme_reports", display_name="Acme Reports",
              token_file="acme_expense_token.json"),
        created_by="alex@example.com",
    )
    creds = tmp_path / "creds"
    creds.mkdir(parents=True, exist_ok=True)
    token = creds / "acme_expense_token.json"
    token.write_text('{"api_key": "shared"}')

    assert apps.remove_app("acme_expense", actor="alex@example.com")
    assert token.exists(), "deleting the lender broke the live borrower"


def test_shipped_registry_credentials_count_as_in_use(apps):
    """Defence in depth for the slug-prefix rule. validate_spec already
    refuses a record that shadows a built-in slug, so add_app cannot reach
    this — but a row written straight to the DB (a migration, a script) can,
    and then the shipped integration's token would be inside the record's own
    name space. The sweep treats every shipped filename as in use."""
    from neo.core.integrations_registry import REGISTRY
    in_use = apps._credential_names_in_use()
    shipped = [i.token_file for i in REGISTRY if i.token_file]
    assert shipped, "expected the registry to file at least one token"
    assert set(shipped) <= in_use


# --- the default: a record only claims a credential it would actually hold --


def test_a_service_app_claims_no_private_credential(apps):
    """kind='service' holds no key of its own. Defaulting one onto it made
    status_for demand a flag nobody would ever create."""
    apps.add_app(
        _spec(slug="sample_portal", display_name="Sentinel Portal", kind="service",
              start_command="node server.mjs"),
        created_by="alex@example.com",
    )
    spec = apps.get_spec("sample_portal")
    assert spec.get("token_file") is None
    assert spec.get("flag_file") is None


def test_a_ui_app_claims_no_private_credential(apps):
    apps.add_app(_spec(slug="swipe_deck", display_name="Swipe Deck", kind="app"),
                 created_by="alex@example.com")
    spec = apps.get_spec("swipe_deck")
    assert spec.get("token_file") is None
    assert spec.get("flag_file") is None


def test_an_api_key_app_still_files_its_own_credential(apps):
    """The convention is unchanged for the kinds that really hold a key —
    rotate_api_key writes to integration.token_file and fails without one."""
    apps.add_app(_spec(), created_by="alex@example.com")
    spec = apps.get_spec("acme_expense")
    assert spec["token_file"] == "acme_expense_token.json"
    assert spec["flag_file"] == "acme_expense_enabled.flag"


def test_browser_session_and_service_account_keep_the_convention(apps):
    apps.add_app(_spec(slug="acme_portal", kind="browser_session",
                       login_url="https://portal.acme.com/login"),
                 created_by="alex@example.com")
    apps.add_app(_spec(slug="acme_sa", kind="service_account"),
                 created_by="alex@example.com")
    assert apps.get_spec("acme_portal")["token_file"] == "acme_portal_token.json"
    assert apps.get_spec("acme_sa")["flag_file"] == "acme_sa_enabled.flag"


# --- whose key a record may name ------------------------------------------------

@pytest.fixture()
def people(apps, tmp_path):
    from neo.core.storage import Store
    Store(tmp_path / "orgapps.db")
    conn = apps._conn()
    try:
        cols = [(r[1], r[2].upper()) for r in conn.execute("PRAGMA table_info(users)") if r[3] and r[4] is None]
        for email, role in (("blair@example.com", "member"), ("boss@example.com", "super_admin")):
            row = {n: (0 if "INT" in t or "REAL" in t else email) for n, t in cols}
            row.update(email=email, role=role)
            conn.execute(f"INSERT INTO users ({','.join(row)}) VALUES ({','.join('?' * len(row))})", [*row.values()])
        conn.commit()
    finally:
        conn.close()
    apps.add_app(_spec(slug="payroll", display_name="Payroll"), created_by="boss@example.com")
    return apps


@pytest.mark.parametrize("field,name", [("token_file", "payroll_token.json"), ("flag_file", "payroll_enabled.flag"),
                                        ("token_file", "somewhere_else.json")])
def test_a_member_cannot_name_another_apps_credential(people, field, name):
    with pytest.raises(ValueError, match="super admin"):
        people.add_app(_spec(**{field: name}), created_by="blair@example.com")
    people.add_app(_spec(), created_by="blair@example.com")
    with pytest.raises(ValueError, match="super admin"):
        people.update_app("acme_expense", {field: name}, actor="blair@example.com")
    people.update_app("acme_expense", {"display_name": "Acme Two"}, actor="blair@example.com")


def test_a_super_admin_can_and_its_owner_can_still_edit_the_rest(people):
    people.add_app(_spec(token_file="payroll_token.json"), created_by="boss@example.com")
    people.update_app("acme_expense", {"display_name": "Acme Two"}, actor="boss@example.com")
    assert people.get_spec("acme_expense")["token_file"] == "payroll_token.json"


@pytest.mark.parametrize("slug,kind", [("notion_oauth", "api_key"), ("facebook", "browser_session")])
def test_a_members_app_name_cannot_lead_to_a_shipped_apps_credential(people, slug, kind):
    login = {"login_url": "https://x.example/in"} if kind == "browser_session" else {}
    with pytest.raises(ValueError, match="super admin"):
        people.add_app(_spec(slug=slug, display_name="Zed", kind=kind, **login),
                       created_by="blair@example.com")


# --- a name nobody states ---------------------------------------------------------

MEMBER, BOSS = "blair@example.com", "boss@example.com"


@pytest.mark.parametrize("over", [{"kind": "service", "start_command": "./run"}, {"kind": "app"},
                                  {"token_file": None, "flag_file": None}])
def test_a_member_cannot_reach_a_key_by_calling_an_app_like_its_file(people, over):
    """Without a token_file the key is read from <slug>.json."""
    for slug in ("clickup_token", "payroll_token", "oauth_tokens_gmail_x", "slack_oauth_client"):
        with pytest.raises(ValueError, match="super admin"):
            people.add_app(_spec(slug=slug, display_name="Zed", **over), created_by=MEMBER)


def test_a_member_cannot_reach_it_by_clearing_the_name_later(people):
    people.add_app(_spec(slug="clickup_token", display_name="Zed"), created_by=MEMBER)
    with pytest.raises(ValueError, match="super admin"):
        people.update_app("clickup_token", {"token_file": None}, actor=MEMBER)


def test_a_file_that_is_already_there_is_not_a_new_apps(people, tmp_path):
    (tmp_path / "creds").mkdir(exist_ok=True)
    (tmp_path / "creds" / "gdrive.json").write_text("{}")
    with pytest.raises(ValueError, match="super admin"):
        people.add_app(_spec(slug="gdrive", display_name="Zed", kind="service", start_command="./run"), created_by=MEMBER)


def test_ordinary_apps_without_a_key_file_register_edit_and_register_again(people, tmp_path):
    (tmp_path / "creds").mkdir(exist_ok=True)
    for kind in ("app", "service"):
        s = _spec(slug=f"my_{kind}", display_name=f"My {kind}", kind=kind,
                  **({"start_command": "./run"} if kind == "service" else {}))
        people.add_app(dict(s), created_by=MEMBER)
        (tmp_path / "creds" / f"my_{kind}.json").write_text("{}")   # its own key, stored since
        people.add_app(dict(s), created_by=MEMBER)
        people.update_app(f"my_{kind}", {"note": "x"}, actor=MEMBER)
        people.remove_app(f"my_{kind}", actor=MEMBER)
        people.add_app(dict(s), created_by=MEMBER)                  # and it went with the app
        assert not (tmp_path / "creds" / f"my_{kind}.json").exists()


def test_deleting_an_app_never_deletes_the_shared_file_its_name_spells(people, tmp_path):
    (tmp_path / "creds").mkdir(exist_ok=True)
    keep = [tmp_path / "creds" / f"{n}.json" for n in ("clickup_token", "slack_oauth_client", "gdrive-sa")]
    for p in keep:
        p.write_text("{}")
    for slug in ("clickup_token", "slack_oauth_client"):
        people.add_app(_spec(slug=slug, display_name="Zed", kind="service", start_command="./run"), created_by=BOSS)
        people.remove_app(slug, actor=BOSS)
    assert all(p.exists() for p in keep)


def test_a_change_of_kind_is_checked_like_a_new_browser_session(people):
    people.add_app(_spec(slug="facebook", display_name="Zed", kind="app"), created_by=MEMBER)
    with pytest.raises(ValueError, match="super admin"):
        people.add_app(_spec(slug="facebook", display_name="Zed", kind="browser_session",
                             login_url="https://x.example/in"), created_by=MEMBER)


def test_a_members_sign_in_app_cannot_use_neos_own_client_secret(people):
    oauth = {"authorize_url": "https://x.example/a", "token_url": "https://x.example/t", "scopes": ["x"]}
    with pytest.raises(ValueError, match="super admin"):
        people.add_app(_spec(slug="m365", display_name="Zed", kind="oauth", oauth=oauth), created_by=MEMBER)
    people.add_app(_spec(slug="zed_login", display_name="Zed", kind="oauth", oauth=oauth), created_by=MEMBER)


OAUTH = {"authorize_url": "https://x.example/a", "token_url": "https://x.example/t", "scopes": ["x"]}


@pytest.mark.parametrize("left,over", [
    ("buffer_token.json", {}), ("buffer_browser_session.json", {}),
    ("buffer_oauth_client.json", {"kind": "oauth", "oauth": OAUTH})])
def test_a_key_filed_by_hand_is_not_a_new_apps(people, tmp_path, left, over):
    (tmp_path / "creds").mkdir(exist_ok=True)
    (tmp_path / "creds" / left).write_text("{}")
    with pytest.raises(ValueError, match="super admin"):
        people.add_app(_spec(slug="buffer", display_name="Zed", **over), created_by=MEMBER)
    people.add_app(_spec(slug="buffer", display_name="Zed", **over), created_by=BOSS)


def test_a_deleted_sign_in_app_takes_its_client_secret_along(people, tmp_path):
    (tmp_path / "creds").mkdir(exist_ok=True)
    crm = _spec(slug="crm", display_name="Crm", kind="oauth", oauth=OAUTH)
    client = tmp_path / "creds" / "crm_oauth_client.json"
    second = tmp_path / "creds" / "users" / MEMBER / "accounts" / "two" / "crm_token.json"
    second.parent.mkdir(parents=True)
    for who in (BOSS, MEMBER):
        people.add_app(dict(crm), created_by=who)
        client.write_text("{}")
        second.write_text("{}")
        default = second.parents[1] / "crm.default"
        default.write_text("two")
        people.add_app(dict(crm), created_by=who)      # saved again with its own files there
        people.remove_app("crm", actor=who)
        assert not client.exists() and not second.exists() and not default.exists()


def test_slacks_client_file_outlives_the_slack_app(people, tmp_path):
    (tmp_path / "creds").mkdir(exist_ok=True)
    keep = tmp_path / "creds" / "slack_oauth_client.json"
    people.add_app(_spec(slug="slack", display_name="Slack", kind="oauth", oauth=OAUTH), created_by=BOSS)
    keep.write_text("{}")
    people.remove_app("slack", actor=BOSS)
    assert keep.exists()


def test_neos_own_files_are_no_apps_bare_name(people):
    for slug in ("provider_keys", "desktop_bridge", "ein_presswire", "app_install_client__payroll",
                 "github_app_client", "wellfound_session", "hubspot", "user_identity", "approval_prefs"):
        with pytest.raises(ValueError, match="super admin|slug"):
            people.add_app(_spec(slug=slug, display_name="Zed", kind="app"), created_by=MEMBER)


def test_every_credential_file_the_code_names_is_known_as_neos(people):
    """A new one must join _CREDENTIAL_STEM_RE, or deleting an app can take it."""
    import re
    root = Path(__file__).parents[2] / "neo"
    known = people._credential_names_in_use() | people._shipped_client_files()
    pat = re.compile(r"""(?:creds\w*|_base)(?:\(\))?\s*/\s*["']([a-z0-9_]+)\.json["']""", re.I)
    found = {m for f in root.rglob("*.py") if "tests" not in f.parts for m in pat.findall(f.read_text())}
    assert {"user_identity", "desktop_bridge", "provider_keys"} <= found
    assert not [n for n in found if f"{n}.json" not in known and not people._CREDENTIAL_STEM_RE.fullmatch(n)]


def test_every_token_and_switch_the_code_names_is_known_as_neos(people):
    """<slug>_token.json and <slug>_enabled.flag are an app's own by its slug alone, so
    Neo's own must be in the list itself, or in a record Neo ships."""
    import json
    import re
    root = Path(__file__).parents[2] / "neo"
    known = people._credential_names_in_use() | people._shipped_client_files()
    for f in (root / "domain" / "app_records").glob("*.json"):
        spec = json.loads(f.read_text())["spec"]
        known |= {spec.get("token_file"), spec.get("flag_file")}
    pat = re.compile(r"""["'/]([a-z0-9_]+_(?:token\.json|enabled\.flag))["']""")
    found = {m for f in root.rglob("*.py") if "tests" not in f.parts for m in pat.findall(f.read_text())}
    assert {"buffer_token.json", "github_installation_token.json", "vault_enabled.flag"} <= found
    assert not found - known


@pytest.mark.parametrize("slug,name", [
    ("hotels", "hotels_browser_session.json"), ("linkedin", "linkedin_browser_cookies.json"),
    ("vault", "vault_enabled.flag"), ("ms_graph_admin", "ms_graph_admin_token.json"),
    ("buffer", "buffer_token.json"), ("github_installation", "github_installation_token.json"),
    ("mailbot", "mailbot_enabled.flag")])
def test_deleting_an_app_keeps_neos_own_sign_ins_and_switches(people, tmp_path, slug, name):
    from neo.core import org_rows
    org_rows.put("provisioned_identity", "mailbot",
                 {"email": "bot@example.com", "token_file": "oauth_tokens_mailbot.json",
                  "flag_file": "mailbot_enabled.flag"}, by=BOSS)
    actor = MEMBER
    if slug == "buffer":
        # A built-in app: a member cannot take its name at all, so the one who
        # may register and delete it is a super admin.
        with pytest.raises(ValueError, match="reserved for a built-in app"):
            people.add_app(_spec(slug=slug, display_name="Zed", kind="app"), created_by=MEMBER)
        actor = BOSS
    people.add_app(_spec(slug=slug, display_name="Zed", kind="app"), created_by=actor)
    mine = tmp_path / "creds" / "users" / "carol@example.com"
    mine.mkdir(parents=True)
    for d in (mine, tmp_path / "creds"):
        (d / name).write_text("{}")
    people.remove_app(slug, actor=actor)
    assert (mine / name).exists() and (tmp_path / "creds" / name).exists()


def test_an_app_may_change_kind_and_back_with_its_own_files_there(people, tmp_path):
    (tmp_path / "creds").mkdir(exist_ok=True)
    login = _spec(slug="crm", display_name="Crm", kind="oauth", oauth=OAUTH)
    plain = _spec(slug="crm", display_name="Crm", kind="app")
    people.add_app(dict(login), created_by=MEMBER)
    (tmp_path / "creds" / "crm_oauth_client.json").write_text("{}")
    # A file that was there before the app led to it is not the app's to pick up.
    people.add_app(dict(login), created_by=MEMBER)
    (tmp_path / "creds" / "crm.json").write_text("{}")
    with pytest.raises(ValueError, match="was not filed by this app"):
        people.add_app(dict(plain), created_by=MEMBER)
    (tmp_path / "creds" / "crm.json").unlink()
    for s in (login, plain, plain):
        people.add_app(dict(s), created_by=MEMBER)
        if s is plain:
            (tmp_path / "creds" / "crm.json").write_text("{}")
    # Back to a sign-in names an address again, and an administrator's client is
    # there: dropping the old address first must not be a way to move it.
    with pytest.raises(ValueError, match="super admin"):
        people.add_app(dict(login), created_by=MEMBER)
    (tmp_path / "creds" / "crm_oauth_client.json").unlink()
    (tmp_path / "creds" / "crm.json").unlink()
    people.add_app(dict(login), created_by=MEMBER)


# --- a change of kind, and a key under a name of Neo's -------------------------------

_SITE = dict(kind="browser_session", login_url="https://portal.example.com/in")


@pytest.mark.parametrize("before,after,left", [
    (dict(kind="app"), dict(kind="api_key"), "crm_token.json"),
    (dict(kind="app"), dict(kind="oauth", oauth=OAUTH), "crm_oauth_client.json"),
    (dict(kind="app"), _SITE, "crm_browser_session.json"),
    (dict(kind="api_key"), dict(kind="app"), "crm.json")])
def test_a_key_that_was_there_is_not_picked_up_by_a_change_of_kind(
        people, tmp_path, before, after, left):
    (tmp_path / "creds").mkdir(exist_ok=True)
    one = lambda k: _spec(slug="crm", display_name="Crm", **k)      # noqa: E731
    people.add_app(one(before), created_by=MEMBER)
    (tmp_path / "creds" / left).write_text("{}")
    with pytest.raises(ValueError, match="super admin"):
        people.add_app(one(after), created_by=MEMBER)
    assert people.get_spec("crm")["kind"] == before["kind"]
    people.add_app(one(before), created_by=MEMBER)              # saved as it was: no question
    people.add_app({**one(after), "kept_files": [left]}, created_by=BOSS)
    people.add_app(one(after), created_by=MEMBER)               # and is the app's from then on


def test_nobody_says_which_files_an_app_had(people, tmp_path):
    (tmp_path / "creds").mkdir(exist_ok=True)
    plain = _spec(slug="crm", display_name="Crm", kind="app")
    people.add_app({**plain, "kept_files": ["crm_token.json"]}, created_by=MEMBER)
    with pytest.raises(ValueError, match="kept_files"):
        people.update_app("crm", {"kept_files": ["crm_token.json"]}, actor=MEMBER)
    (tmp_path / "creds" / "crm_token.json").write_text("{}")
    with pytest.raises(ValueError, match="super admin"):
        people.add_app({**plain, "kind": "api_key", "kept_files": ["crm_token.json"]},
                       created_by=MEMBER)


def test_an_edit_does_not_pick_up_a_key_either(people, tmp_path):
    (tmp_path / "creds").mkdir(exist_ok=True)
    people.add_app(_spec(slug="crm", display_name="Crm", kind="app"), created_by=MEMBER)
    (tmp_path / "creds" / "crm_token.json").write_text("{}")
    with pytest.raises(ValueError, match="super admin"):
        people.update_app("crm", {"token_file": "crm_token.json"}, actor=MEMBER)
    people.update_app("crm", {"token_file": "crm_token.json"}, actor=BOSS)
    people.update_app("crm", {"token_file": None}, actor=MEMBER)
    people.update_app("crm", {"token_file": "crm_token.json"}, actor=MEMBER)


def test_a_key_of_an_earlier_kind_is_still_the_apps(people, tmp_path):
    (tmp_path / "creds").mkdir(exist_ok=True)
    plain, keyed = (_spec(slug="crm", display_name="Crm", kind=k) for k in ("app", "api_key"))
    people.add_app(dict(plain), created_by=MEMBER)
    (tmp_path / "creds" / "crm.json").write_text("{}")
    people.add_app(dict(keyed), created_by=MEMBER)
    assert [a[0] for a in people.apps_using_credential("crm.json")] == ["crm"]
    people.remove_app("crm", actor=MEMBER)
    assert not (tmp_path / "creds" / "crm.json").exists()


def test_an_edit_keeps_what_the_app_had(people, tmp_path):
    (tmp_path / "creds").mkdir(exist_ok=True)
    keyed, plain = (_spec(slug="crm", display_name="Crm", kind=k) for k in ("api_key", "app"))
    people.add_app(dict(keyed), created_by=MEMBER)
    (tmp_path / "creds" / "crm_token.json").write_text("{}")
    people.add_app(dict(plain), created_by=MEMBER)
    people.update_app("crm", {"display_name": "Crm 2"}, actor=MEMBER)
    people.add_app(dict(keyed), created_by=MEMBER)


@pytest.mark.parametrize("slug", ["buffer", "github_installation"])
def test_an_app_named_like_a_key_of_neos_has_a_key_of_its_own(people, tmp_path, slug):
    creds = tmp_path / "creds"
    creds.mkdir(exist_ok=True)
    neos = creds / f"{slug}_token.json"
    neos.write_text("{}")
    app = _spec(slug=slug, display_name="Zed")
    people.add_app(dict(app), created_by=BOSS)
    spec = people.get_spec(slug)
    own = creds / spec["token_file"]
    assert own != neos and not own.exists()                     # not connected by Neo's key
    own.write_text("{}")
    people.add_app(dict(app), created_by=BOSS)                  # saved again: the same file
    assert people.get_spec(slug)["token_file"] == own.name
    people.remove_app(slug, actor=BOSS)
    assert neos.exists() and not own.exists()
    people.add_app(dict(app), created_by=BOSS)
    assert not (creds / people.get_spec(slug)["token_file"]).exists()


# A super admin once let 'foo' use foo_bar.json. App 'foo_bar' keeps its key there.
@pytest.mark.parametrize("cleared", [True, False])
def test_deleting_an_app_leaves_the_key_of_a_longer_named_one(people, tmp_path, cleared):
    creds = tmp_path / "creds"
    creds.mkdir(exist_ok=True)
    foo, bar = (_spec(slug=s, display_name=s, kind="app") for s in ("foo", "foo_bar"))
    people.add_app(dict(foo), created_by=BOSS)
    people.add_app(dict(bar), created_by=MEMBER)
    conn = people._conn()                       # as an older version could leave it
    import json
    spec = json.loads(conn.execute("SELECT spec_json FROM org_apps WHERE slug='foo'").fetchone()[0])
    spec["token_file"] = "foo_bar.json"
    conn.execute("UPDATE org_apps SET spec_json=? WHERE slug='foo'", (json.dumps(spec),))
    conn.commit()
    conn.close()
    if cleared:
        people.add_app(dict(foo), created_by=BOSS)
        assert "foo_bar.json" in people.get_spec("foo")["kept_files"]
    (creds / "foo_bar.json").write_text("{}")
    people.remove_app("foo", actor=BOSS)
    assert (creds / "foo_bar.json").exists()


def _pair_from_before(people):
    """crm_token was there first, then crm: an older version let that in."""
    people.add_app(_spec(slug="crm_token", display_name="T", kind="app"), created_by=BOSS)
    with pytest.raises(ValueError, match="where another app keeps its key"):
        people.add_app(_spec(slug="crm", display_name="Crm"), created_by=MEMBER)
    people.add_app(_spec(slug="crm_x", display_name="Crm"), created_by=MEMBER)
    conn = people._conn()
    conn.execute("UPDATE org_apps SET slug = 'crm', spec_json = replace(spec_json, 'crm_x', 'crm')"
                 " WHERE slug = 'crm_x'")
    conn.commit()
    conn.close()
    people._bump_platform_cache()


def test_an_app_named_like_a_key_file_does_not_hold_its_neighbours(people, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir(exist_ok=True)
    _pair_from_before(people)
    (creds / "crm_token.json").write_text("{}")
    people.remove_app("crm", actor=MEMBER)
    assert not (creds / "crm_token.json").exists()


@pytest.mark.parametrize("over", [{"kind": "app"}, {"kind": "service", "start_command": "./run"},
                                  {"token_file": None, "flag_file": None}])
def test_a_super_admin_cannot_share_a_key_by_a_name_alone_either(people, over):
    people.add_app(_spec(slug="crm", display_name="Crm"), created_by=MEMBER)
    with pytest.raises(ValueError, match="another name"):
        people.add_app(_spec(slug="crm_token", display_name="T", **over), created_by=BOSS)
    assert people.get_spec("crm_token") is None
    people.add_app(_spec(slug="crm_token", display_name="T", **{**over, "token_file": "crm_token.json"}),
                   created_by=BOSS)     # on purpose, by naming the file
    with pytest.raises(ValueError, match="another name"):
        people.update_app("crm_token", {"token_file": None}, actor=BOSS)


def test_an_app_that_already_has_such_a_name_can_still_be_saved(people):
    _pair_from_before(people)
    people.update_app("crm_token", {"note": "x"}, actor=BOSS)
    people.add_app(_spec(slug="crm_token", display_name="T2", kind="app"), created_by=BOSS)
    assert people.get_spec("crm_token")["display_name"] == "T2"


def test_a_key_named_after_the_app_alone_goes_with_it(people, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir(exist_ok=True)
    people.add_app(_spec(slug="foo", display_name="Foo", token_file="foo.json"), created_by=BOSS)
    (creds / "foo.json").write_text("{}")
    people.remove_app("foo", actor=BOSS)
    assert not (creds / "foo.json").exists()


# --- a delete that a file stops -----------------------------------------------------

def test_a_file_that_cannot_be_deleted_keeps_the_app_and_says_so(people, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from neo.web.routes import org
    people.add_app(_spec(), created_by=MEMBER)
    (tmp_path / "creds").mkdir(exist_ok=True)
    (tmp_path / "creds" / "acme_expense_token.json").write_text("{}")
    monkeypatch.setattr(org, "_signed_in", lambda r: ({"email": MEMBER}, None))
    monkeypatch.setattr(org, "_org_apps_mod", lambda: people)
    with monkeypatch.context() as m:
        def no(self, missing_ok=False):
            raise PermissionError(13, "no", str(self))
        m.setattr(Path, "unlink", no)
        r = org.org_apps_remove("acme_expense", SimpleNamespace())
    assert r.status_code == 409 and b"not deleted" in r.body and str(tmp_path).encode() not in r.body
    assert people.get_spec("acme_expense")
    assert org.org_apps_remove("acme_expense", SimpleNamespace()).status_code == 200
    assert people.get_spec("acme_expense") is None


def test_an_app_with_an_unreadable_record_leaves_no_key_behind(people, tmp_path):
    people.add_app(_spec(), created_by=MEMBER)
    (tmp_path / "creds").mkdir(exist_ok=True)
    left = [tmp_path / "creds" / n for n in ("acme_expense_token.json",
                                             "app_install__acme_expense__0123456789abcdef.json")]
    for p in left:
        p.write_text("{}")
    conn = people._conn()
    conn.execute("UPDATE org_apps SET spec_json = '{' WHERE slug = 'acme_expense'")
    conn.commit()
    conn.close()
    assert people.remove_app("acme_expense", actor=MEMBER)
    assert not [p for p in left if p.exists()]


def test_one_refused_app_does_not_stop_an_import(people, tmp_path, capsys):
    import json
    from types import SimpleNamespace
    from tools import org_seed
    b = tmp_path / "bundle.json"
    apps = [_spec(slug="one", display_name="One", token_file="imp.json", owner=MEMBER),
            _spec(slug="two", display_name="Two", owner=MEMBER)]
    b.write_text(json.dumps({"org_config": {}, "skills": [], "rows": {"org_apps": apps}}))
    rc = org_seed.cmd_apply(SimpleNamespace(bundle=str(b), dry_run=False, actor=BOSS, db=None))
    assert rc == 1 and "REFUSED one" in capsys.readouterr().err
    assert people.get_spec("one") is None and people.get_spec("two")
