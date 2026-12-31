"""A plain app (kind "app") is no connection: Neo reads <slug>.json for it,
whatever key file its record names. Every name and key here is invented."""
from __future__ import annotations

import importlib
import sqlite3
from types import SimpleNamespace

import pytest

BOSS, MAKER, CO = "boss@example.com", "maker@example.com", "co@example.com"
CRM = {"slug": "acme_crm", "display_name": "CRM", "kind": "api_key", "identity_mode": "org",
       "api_base_url": "https://api.acme.example"}


OTHERS = "choose another name|not this app's own credential file"


def plain(slug, **over):
    return {"slug": slug, "display_name": "Plain", "kind": "app", "identity_mode": "org",
            "token_file": f"{slug}_token.json", **over}


@pytest.fixture()
def w(monkeypatch, tmp_path):
    creds, db = tmp_path / "creds", tmp_path / "state.db"
    creds.mkdir()
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("ECHO_APP_SERVICE_ROOT", str(tmp_path / "apps"))
    monkeypatch.setenv("ECHO_APP_STATE_ROOT", str(tmp_path / "state"))
    from neo.domain import org_apps as oa
    importlib.reload(oa)
    from neo.core import connections
    from neo.core.storage import Store
    store = Store(db)
    conn = sqlite3.connect(db)
    for email, role in ((BOSS, "super_admin"), (MAKER, "member"), (CO, "member")):
        conn.execute("INSERT INTO users (email, role, created_at) VALUES (?, ?, 1)", (email, role))
    conn.commit()
    conn.close()
    return SimpleNamespace(oa=oa, creds=creds, conns=connections, store=store)


def key_of(w, slug):
    """What Neo hands a script of this app when somebody else runs it. A plain
    app gets that person's own <slug>.json, a connection the shared one."""
    from neo.domain import app_runner
    w.store.set_connection_sharing(slug, "org", set_by=BOSS)
    if w.oa.get_spec(slug):
        w.oa.set_visibility(slug, "org", actor=BOSS)
    w.conns._hidden_memo.clear()
    return app_runner._identity_for(CO, slug, w.oa.get_spec(slug) or {}, None).get("secret")


def put(w, name):
    """A saved key, for everybody and as CO's own."""
    for d in (w.creds, w.creds / "users" / CO):
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text('{"api_key": "invented"}')


def no_other_key(w, slug, kind):
    """A connection or service called like another one's key file is refused, or it
    keeps to the key file of its own that it names, and cannot drop that name."""
    more = {"start_command": "python app.py"} if kind == "service" else {}
    put(w, f"{slug}.json")
    try:
        w.oa.add_app(plain(slug, kind=kind, **more), created_by=MAKER)
    except ValueError:
        assert w.oa.get_spec(slug) is None
        return
    assert key_of(w, slug) is None
    with pytest.raises(ValueError, match=OTHERS):
        w.oa.update_app(slug, {"token_file": None}, actor=MAKER)
    assert key_of(w, slug) is None


def shipped():
    from neo.core.integrations_registry import REGISTRY
    from neo.core.providers import PROVIDERS
    from neo.domain import org_apps as oa
    names = {n for ig in REGISTRY for n in (ig.token_file, ig.oauth_client_file) if n}
    names |= {p["card_keyfile"] for p in PROVIDERS.values()} | {"provider_keys.json"}
    return sorted(s for s in (n[:-5] for n in names if n.endswith(".json")) if oa._SLUG_RE.fullmatch(s))


# --- 1. at registration -----------------------------------------------------------

def test_the_way_a_key_reaches_an_app_is_the_one_tested_here(w):
    """Control: with the check off, the plain app does get the other app's key."""
    w.oa.add_app(dict(CRM), created_by=BOSS)
    put(w, "acme_crm_token.json")
    w.oa._borrowed_credentials = w.oa._borrow_save_errors = lambda *a: []
    w.oa.borrowed_key_refusal = lambda *a, **k: None
    w.oa.add_app(plain("acme_crm_token"), created_by=MAKER)
    assert key_of(w, "acme_crm_token") == "invented"


@pytest.mark.parametrize("there", [True, False])
@pytest.mark.parametrize("own_file", [True, False])
def test_a_plain_app_cannot_be_called_like_another_apps_key(w, there, own_file):
    w.oa.add_app(dict(CRM), created_by=BOSS)
    if there:
        put(w, "acme_crm_token.json")
    spec = plain("acme_crm_token")
    if not own_file:
        del spec["token_file"]
    with pytest.raises(ValueError, match=OTHERS):
        w.oa.add_app(spec, created_by=MAKER)
    assert w.oa.get_spec("acme_crm_token") is None


@pytest.mark.parametrize("kind", ["app", "service"])
@pytest.mark.parametrize("slug", shipped())
def test_nor_like_a_built_in_connections_key(w, slug, kind):
    if kind == "app":
        with pytest.raises(ValueError):
            w.oa.add_app(plain(slug), created_by=MAKER)
        assert w.oa.get_spec(slug) is None
    else:
        no_other_key(w, slug, kind)


def test_nor_like_a_key_file_a_super_admin_named(w):
    w.oa.add_app({**CRM, "token_file": "acme_special.json"}, created_by=BOSS)
    with pytest.raises(ValueError, match=OTHERS):
        w.oa.add_app(plain("acme_special"), created_by=MAKER)


# --- 2. by a later change ---------------------------------------------------------

@pytest.mark.parametrize("slug", ["acme_crm_token", "clickup_token", "metabase_token", "hubspot"])
@pytest.mark.parametrize("kind", ["api_key", "service"])
def test_no_other_kind_gets_the_name_first(w, slug, kind):
    w.oa.add_app(dict(CRM), created_by=BOSS)
    no_other_key(w, slug, kind)


@pytest.mark.parametrize("slug", ["acme_crm_token", "clickup_token"])
def test_an_older_record_cannot_become_a_plain_app(w, monkeypatch, slug):
    """A connection from before the rule, whose name is another one's key file."""
    w.oa.add_app(dict(CRM), created_by=BOSS)
    with monkeypatch.context() as m:
        m.setattr(w.oa, "_borrowed_credentials", lambda *a: [])
        w.oa.add_app(plain(slug, kind="api_key"), created_by=MAKER)
    put(w, f"{slug}.json")
    with pytest.raises(ValueError, match="kind can't change"):
        w.oa.update_app(slug, {"kind": "app"}, actor=MAKER)
    with pytest.raises(ValueError, match=OTHERS):
        w.oa.add_app(plain(slug), created_by=MAKER)
    assert w.oa.get_spec(slug)["kind"] == "api_key" and key_of(w, slug) is None


def test_a_plain_app_cannot_be_pointed_at_another_key_later(w):
    w.oa.add_app(dict(CRM), created_by=BOSS)
    put(w, "acme_crm_token.json")
    w.oa.add_app(plain("acme_plain"), created_by=MAKER)
    for change in ({"token_file": "acme_crm_token.json"}, {"token_file": "clickup_token.json"}):
        with pytest.raises(ValueError, match="super admin"):
            w.oa.update_app("acme_plain", change, actor=MAKER)
        with pytest.raises(ValueError, match="super admin"):
            w.oa.add_app(plain("acme_plain", **change), created_by=MAKER)
    w.oa.update_app("acme_plain", {"token_file": None}, actor=MAKER)
    assert key_of(w, "acme_plain") is None


# --- 3. a super admin files a key under a name a member's app already has ----------

SPECIAL = {**CRM, "token_file": "acme_special.json"}


@pytest.mark.parametrize("app", [plain("acme_special"), plain("acme_special", token_file=None),
                                 plain("acme_special", kind="service", token_file=None,
                                       start_command="python app.py")])
def test_no_key_is_filed_under_a_name_a_members_app_reads(w, app):
    w.oa.add_app({k: v for k, v in app.items() if v}, created_by=MAKER)
    with pytest.raises(ValueError, match="choose another file name"):
        w.oa.add_app(dict(SPECIAL), created_by=BOSS)
    w.oa.add_app(dict(CRM), created_by=BOSS)
    with pytest.raises(ValueError, match="choose another file name"):
        w.oa.update_app("acme_crm", {"token_file": "acme_special.json"}, actor=BOSS)


def test_a_super_admins_own_apps_and_older_records_are_as_before(w, monkeypatch):
    w.oa.add_app(plain("acme_special"), created_by=BOSS)
    w.oa.add_app(dict(SPECIAL), created_by=BOSS)
    w.oa.add_app(plain("acme_other"), created_by=MAKER)
    with monkeypatch.context() as m:
        m.setattr(w.oa, "_borrowed_credentials", lambda *a: [])
        w.oa.add_app({**CRM, "slug": "acme_desk", "token_file": "acme_other.json"}, created_by=BOSS)
    w.oa.update_app("acme_desk", {"note": "x"}, actor=BOSS)
    w.oa.update_app("acme_other", {"note": "x"}, actor=MAKER)


def test_an_app_cannot_drop_its_file_name_to_read_another_apps_key(w):
    w.oa.add_app(plain("acme_special", kind="api_key"), created_by=MAKER)
    w.oa.add_app(dict(SPECIAL), created_by=BOSS)
    put(w, "acme_special.json")
    with pytest.raises(ValueError, match=OTHERS):
        w.oa.update_app("acme_special", {"token_file": None}, actor=MAKER)
    assert key_of(w, "acme_special") is None


def test_an_app_can_drop_its_file_name_when_nobody_uses_the_other(w):
    w.oa.add_app(plain("acme_special", kind="api_key"), created_by=MAKER)
    put(w, "acme_special_token.json")
    w.oa.update_app("acme_special", {"token_file": None}, actor=MAKER)


# --- 4. two saves at the same moment ----------------------------------------------

def meanwhile(w, monkeypatch, other):
    """``other`` lands just before the next save takes the write lock."""
    real = w.oa._conn

    class Conn:
        def __init__(self):
            self.real = real()

        def execute(self, sql, *a):
            if sql == "BEGIN IMMEDIATE" and w.oa._conn is not real:
                monkeypatch.setattr(w.oa, "_conn", real)
                other()
            return self.real.execute(sql, *a)

        def __getattr__(self, name):
            return getattr(self.real, name)
    monkeypatch.setattr(w.oa, "_conn", Conn)


def test_two_members_at_once_do_not_share_a_key(w, monkeypatch):
    meanwhile(w, monkeypatch, lambda: w.oa.add_app(dict(CRM), created_by=CO))
    with pytest.raises(ValueError):
        w.oa.add_app(plain("acme_crm_token"), created_by=MAKER)
    assert w.oa.get_spec("acme_crm_token") is None


def test_two_members_at_once_with_a_connection_do_not_either(w, monkeypatch):
    meanwhile(w, monkeypatch, lambda: w.oa.add_app(dict(CRM), created_by=CO))
    try:
        w.oa.add_app(plain("acme_crm_token", kind="api_key"), created_by=MAKER)
    except ValueError:
        return
    put(w, "acme_crm_token.json")
    assert key_of(w, "acme_crm_token") is None


def test_two_members_at_once_do_not_get_one_name(w, monkeypatch):
    meanwhile(w, monkeypatch, lambda: w.oa.add_app(plain("acme_same"), created_by=CO))
    with pytest.raises(ValueError, match="belongs to"):
        w.oa.add_app(plain("acme_same"), created_by=MAKER)


def test_a_super_admin_names_the_file_during_a_members_save(w, monkeypatch):
    meanwhile(w, monkeypatch, lambda: w.oa.add_app(dict(SPECIAL), created_by=BOSS))
    with pytest.raises(ValueError, match=OTHERS):
        w.oa.add_app(plain("acme_special"), created_by=MAKER)
    assert w.oa.get_spec("acme_special") is None


def test_a_member_takes_the_name_during_a_super_admins_save(w, monkeypatch):
    meanwhile(w, monkeypatch, lambda: w.oa.add_app(plain("acme_special"), created_by=MAKER))
    with pytest.raises(ValueError, match="choose another file name"):
        w.oa.add_app(dict(SPECIAL), created_by=BOSS)
    assert w.oa.get_spec("acme_crm") is None


def test_really_at_the_same_moment_only_one_is_saved(w):
    """Two threads, the real lock, nothing replaced."""
    import threading
    for i in range(10):
        go, errs = threading.Barrier(2), []

        def save(spec, who):
            go.wait()
            try:
                w.oa.add_app(spec, created_by=who)
            except ValueError as e:
                errs.append(str(e))
        jobs = [threading.Thread(target=save, args=a) for a in (
            (plain(f"acme_s{i}"), MAKER),
            ({**CRM, "slug": f"acme_c{i}", "token_file": f"acme_s{i}.json"}, BOSS))]
        [t.start() for t in jobs]
        [t.join() for t in jobs]
        assert len(errs) == 1, errs
        assert bool(w.oa.get_spec(f"acme_s{i}")) != bool(w.oa.get_spec(f"acme_c{i}"))


def test_a_key_taken_back_during_a_co_owners_save_stays_taken_back(w, monkeypatch):
    w.oa.add_app(dict(CRM), created_by=BOSS)
    put(w, "acme_crm_token.json")
    w.oa.add_app({**CRM, "slug": "acme_desk", "token_file": "acme_crm_token.json"}, created_by=BOSS)
    w.oa.add_owner("acme_desk", CO, actor=BOSS)
    meanwhile(w, monkeypatch, lambda: w.oa.update_app(
        "acme_desk", {"token_file": "acme_desk_token.json"}, actor=BOSS))
    # A label is the one thing a co-owner may change while the key is a borrowed one.
    with pytest.raises(ValueError, match="changed by someone else meanwhile"):
        w.oa.update_app("acme_desk", {"display_name": "Desk 2"}, actor=CO)
    assert w.oa.get_spec("acme_desk")["token_file"] == "acme_desk_token.json"
