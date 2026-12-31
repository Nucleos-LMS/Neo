"""What was begun for an app must not reach the next app of its name:
a sign-in, a refresh, a key or an approval that finishes late."""
from __future__ import annotations

import asyncio
import importlib
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

MEMBER, BOSS, CO = "blair@example.com", "boss@example.com", "casey@example.com"
KEY = {"slug": "acme_expense", "display_name": "Acme Expense", "kind": "api_key",
       "identity_mode": "org", "category": "Finance"}
SVC = {"slug": "hello_service", "display_name": "Hello Service", "kind": "service",
       "identity_mode": "org", "category": "Internal", "start_command": "node server.mjs",
       "health_path": "/healthz", "db": "sqlite"}


LOGIN = {"login_url": "https://x.example/in"}
OAUTH = {"authorize_url": "https://x.example/a", "token_url": "https://x.example/t"}


def _spec(**over):
    return {**KEY, **over}


def _kind(kind):
    return {"service": {**SVC, "slug": "acme_expense"}, "oauth": _spec(kind=kind, oauth=OAUTH, identity_mode="personal"),
            "browser_session": _spec(kind=kind, **LOGIN)}.get(kind) or _spec(kind=kind)


def _server():
    """What a request knows of the running server: the database with the roles."""
    from neo.core.storage import Store
    return NS(state=NS(store=Store(Path(os.environ["NEO_STATE_DB"]))))


@pytest.fixture()
def people(monkeypatch, tmp_path):
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("ECHO_APP_SERVICE_ROOT", str(tmp_path / "apps"))
    monkeypatch.setenv("ECHO_APP_STATE_ROOT", str(tmp_path / "state"))
    (tmp_path / "creds").mkdir()
    from neo.domain import org_apps as mod
    importlib.reload(mod)
    from neo.core.storage import Store
    Store(db)
    conn = mod._conn()
    try:
        cols = [(r[1], r[2].upper()) for r in conn.execute("PRAGMA table_info(users)")
                if r[3] and r[4] is None]
        for email, role in ((MEMBER, "member"), (CO, "member"), (BOSS, "super_admin")):
            row = {n: (0 if "INT" in t or "REAL" in t else email) for n, t in cols}
            row.update(email=email, role=role)
            conn.execute(f"INSERT INTO users ({','.join(row)}) VALUES "
                         f"({','.join('?' * len(row))})", [*row.values()])
        conn.commit()
    finally:
        conn.close()
    mod.add_app(_spec(slug="payroll", display_name="Payroll"), created_by=BOSS)
    return mod



def _files(tmp_path, *names):
    out = [tmp_path / "creds" / n for n in names]
    for f in out:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x")
    return out


@pytest.mark.parametrize("again", [False, True])
def test_a_sign_in_that_finishes_after_the_delete_is_not_kept(people, monkeypatch, tmp_path, again):
    """The name's next owner would find it there."""
    import neo.web.routes.app_auth as routes
    from neo.domain import app_auth
    importlib.reload(app_auth)
    importlib.reload(routes)
    people.add_app(_kind("oauth"), created_by=MEMBER)
    monkeypatch.setattr(routes.oauth_state, "consume", lambda *a: True)
    monkeypatch.setattr(app_auth, "load_client", lambda slug: {"client_id": "c"})

    def exchange(*a):
        people.remove_app("acme_expense", actor=MEMBER)
        if again:
            people.add_app(_kind("oauth"), created_by=CO)
        return {"access_token": "SECRET", "token_type": "bearer"}
    monkeypatch.setattr(app_auth, "exchange_code", exchange)
    req = NS(session={"user": {"email": MEMBER}}, query_params={"code": "c", "state": "s"},
             base_url="https://neo.example/", app=_server())
    r = asyncio.run(routes.callback(req, "acme_expense"))
    assert not [p for p in (tmp_path / "creds").rglob("acme_expense*")]
    assert r.status_code == 409


def test_a_sign_in_to_an_app_that_is_still_there_is_kept(people, monkeypatch, tmp_path):
    import neo.web.routes.app_auth as routes
    from neo.domain import app_auth
    importlib.reload(app_auth)
    importlib.reload(routes)
    people.add_app(_kind("oauth"), created_by=MEMBER)
    monkeypatch.setattr(routes.oauth_state, "consume", lambda *a: True)
    monkeypatch.setattr(app_auth, "load_client", lambda slug: {"client_id": "c"})
    monkeypatch.setattr(app_auth, "exchange_code", lambda *a: {"access_token": "SECRET"})
    req = NS(session={"user": {"email": MEMBER}}, query_params={"code": "c", "state": "s"},
             base_url="https://neo.example/", app=_server())
    r = asyncio.run(routes.callback(req, "acme_expense"))
    assert r.status_code == 200
    assert [p.name for p in (tmp_path / "creds").rglob("acme_expense*token.json")]


def _callback(people, monkeypatch):
    """(routes, app_auth, request) for a sign-in that comes back with a token."""
    import neo.web.routes.app_auth as routes
    from neo.domain import app_auth
    importlib.reload(app_auth)
    importlib.reload(routes)
    people.add_app(_kind("oauth"), created_by=MEMBER)
    monkeypatch.setattr(routes.oauth_state, "consume", lambda *a: True)
    monkeypatch.setattr(app_auth, "load_client", lambda slug: {"client_id": "c"})
    monkeypatch.setattr(app_auth, "exchange_code", lambda *a: {"access_token": "SECRET"})
    return routes, app_auth, NS(session={"user": {"email": MEMBER}}, app=_server(),
                                query_params={"code": "c", "state": "s"},
                                base_url="https://neo.example/")


def _short_wait(people, monkeypatch):
    real = people._conn

    def conn():
        c = real()
        c.execute("PRAGMA busy_timeout=50")
        return c
    monkeypatch.setattr(people, "_conn", conn)


def test_a_sign_in_while_the_database_is_busy_says_so(people, monkeypatch, tmp_path):
    routes, _, req = _callback(people, monkeypatch)
    _short_wait(people, monkeypatch)
    other = people._conn()
    other.execute("BEGIN IMMEDIATE")
    r = asyncio.run(routes.callback(req, "acme_expense"))
    other.close()
    assert r.status_code == 503 and b"again" in r.body
    assert not [p for p in (tmp_path / "creds").rglob("acme_expense*")]


def test_a_sign_in_looks_its_folder_up_before_it_holds_the_database(people, monkeypatch, tmp_path):
    """The first look-up in a process may write there, and would wait for itself."""
    routes, app_auth, req = _callback(people, monkeypatch)
    _short_wait(people, monkeypatch)
    conns = app_auth._connections()
    real, first = conns.token_path, []

    def token_path(*a, **k):
        if not first:
            first.append(1)
            c = people._conn()
            c.execute("BEGIN IMMEDIATE")
            c.close()
        return real(*a, **k)
    monkeypatch.setattr(conns, "token_path", token_path)
    assert asyncio.run(routes.callback(req, "acme_expense")).status_code == 200


def _expiring(people, monkeypatch, tmp_path, during):
    """Refresh acme_expense's token; ``during`` runs while the provider answers."""
    import json
    from neo.domain import app_auth
    importlib.reload(app_auth)
    app = _kind("oauth")
    app["oauth"] = {**app["oauth"], "refresh": True}
    people.add_app(dict(app), created_by=MEMBER)
    [f] = _files(tmp_path, "acme_expense_token.json")
    f.write_text(json.dumps({"access_token": "OLD", "refresh_token": "R", "expires_at": 1,
                             "vault_owner": MEMBER}))
    monkeypatch.setattr(app_auth, "load_client", lambda slug: {"client_id": "c"})

    def post(url, form):
        return during(app) or (200, json.dumps({"access_token": "NEW", "expires_in": 3600}))
    monkeypatch.setattr(app_auth, "_post_form", post)
    return f, app_auth.ensure_fresh("acme_expense", f)


@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("answer", [None, (400, '{"error": "invalid_grant"}')])
def test_a_refresh_that_finishes_after_the_delete_is_not_kept(people, monkeypatch, tmp_path, again, answer):
    def during(app):
        people.remove_app("acme_expense", actor=MEMBER)
        if again:
            people.add_app(dict(app), created_by=CO)
        return answer
    f, (blob, state) = _expiring(people, monkeypatch, tmp_path, during)
    assert not f.exists() and blob is None


def test_a_refresh_while_the_database_is_busy_is_used_but_not_saved(people, monkeypatch, tmp_path):
    """What keeps it busy can be the delete of this app."""
    held = []

    def during(app):
        _short_wait(people, monkeypatch)
        held.append(people._conn())
        held[0].execute("BEGIN IMMEDIATE")
    f, (blob, state) = _expiring(people, monkeypatch, tmp_path, during)
    held[0].close()
    assert state == "refreshed_unsaved" and blob["access_token"] == "NEW" and "NEW" not in f.read_text()


def _busy_once(people, monkeypatch):
    """The database is held until the first wait for it has run out."""
    _short_wait(people, monkeypatch)
    other, real, waits = people._conn(), people._hold_registration, []
    other.execute("BEGIN IMMEDIATE")

    def hold(*a):
        try:
            return real(*a)
        except sqlite3.OperationalError:
            waits.append(1)
            other.close()
            raise
    monkeypatch.setattr(people, "_hold_registration", hold)
    return waits


def test_a_refreshed_token_waits_for_a_busy_database(people, monkeypatch, tmp_path):
    """The provider may have ended the old one: giving up would end the sign-in."""
    waits = []
    f, (blob, state) = _expiring(people, monkeypatch, tmp_path,
                                 lambda app: waits.append(_busy_once(people, monkeypatch)))
    assert waits == [[1]] and state == "refreshed" and "NEW" in f.read_text()


def test_a_sign_in_begun_for_a_deleted_app_does_not_count_for_the_next(people, monkeypatch, tmp_path):
    from urllib.parse import parse_qs, urlparse
    from neo.web import oauth_state
    consume = oauth_state.consume
    routes, app_auth, _ = _callback(people, monkeypatch)
    monkeypatch.setattr(oauth_state, "consume", consume)
    sent = []
    monkeypatch.setattr(app_auth, "exchange_code", lambda *a: sent.append(a) or {"access_token": "SECRET"})
    session = {"user": {"email": MEMBER}}

    def begin():
        r = routes.start(NS(session=session, base_url="https://neo.example/"), "acme_expense")
        return parse_qs(urlparse(r.headers["location"]).query)["state"][0]

    def finish(state):
        return asyncio.run(routes.callback(NS(session=session, app=_server(), base_url="https://neo.example/",
                                              query_params={"code": "c", "state": state}), "acme_expense"))
    state = begin()
    people.remove_app("acme_expense", actor=MEMBER)
    people.add_app(_kind("oauth"), created_by=CO)
    people.share_app("acme_expense", MEMBER, actor=CO)
    with pytest.raises(routes.HTTPException):
        finish(state)
    assert not sent and not [*(tmp_path / "creds").rglob("acme_expense*")]
    assert finish(begin()).status_code == 200


def test_the_first_sign_in_to_a_shipped_app_works(people, monkeypatch, tmp_path):
    """Its record is only made when somebody first asks for it."""
    from neo.domain import app_seed
    from neo.web import oauth_state
    routes, app_auth, _ = _callback(people, monkeypatch)
    people.remove_app("acme_expense", actor=MEMBER)
    made = []
    monkeypatch.setattr(app_seed, "ensure_once", lambda: made or made.append(
        people.add_app(_kind("oauth"), created_by=MEMBER)))
    kept = []
    monkeypatch.setattr(oauth_state, "issue", lambda session, key: kept.append(key) or "s")
    routes.start(NS(session={"user": {"email": MEMBER}}, base_url="https://neo.example/"), "acme_expense")
    assert kept == [routes._flow("acme_expense", people.record_stamp("acme_expense"),
                                 people.get_spec("acme_expense"))]


@pytest.mark.parametrize("again", [False, True])
def test_a_key_checked_while_the_app_is_deleted_is_not_kept(people, monkeypatch, tmp_path, again):
    from neo.core import integrations_registry as ir
    people.add_app(_spec(api_base_url="https://x.example"), created_by=MEMBER)

    def check(key):
        people.remove_app("acme_expense", actor=MEMBER)
        if again:
            people.add_app(_spec(), created_by=CO)
        return True, "ok"
    ig = ir.get_integration("acme_expense")
    monkeypatch.setattr(ir, "_row_validator", lambda ig, own=None: check)
    with pytest.raises(ir.KeyRotationError, match="deleted meanwhile"):
        ir.rotate_api_key(ig, "KEY-OLD", MEMBER)
    assert not [*(tmp_path / "creds").rglob("acme_expense*")]


def test_a_key_for_an_app_deleted_before_it_is_checked_is_not_kept(people, monkeypatch, tmp_path):
    from neo.core import integrations_registry as ir
    people.add_app(_spec(api_base_url="https://x.example"), created_by=MEMBER)
    ig = ir.get_integration("acme_expense")
    people.remove_app("acme_expense", actor=MEMBER)

    def check(key):
        people.add_app(_spec(), created_by=CO)
        return True, "ok"
    monkeypatch.setattr(ir, "_row_validator", lambda ig, own=None: check)
    with pytest.raises(ir.KeyRotationError, match="deleted meanwhile"):
        ir.rotate_api_key(ig, "KEY-OLD", MEMBER)
    assert not [*(tmp_path / "creds").rglob("acme_expense*")]


def test_a_shipped_apps_row_knows_its_app_when_the_list_cannot_be_read(people, monkeypatch):
    from neo.core import integrations_registry as ir
    from neo.domain import app_seed
    people.add_app(_spec(), created_by=MEMBER)
    monkeypatch.setattr(app_seed, "seeds", lambda: {
        "acme_expense": {"visibility": "org", "spec": _spec()}})
    monkeypatch.setattr(app_seed, "ensure", lambda slug=None: {})

    def busy(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(people, "custom_integrations", busy)
    ig = ir.get_integration("acme_expense")
    assert ig.registration == people.record_stamp("acme_expense") is not None


def test_a_change_elsewhere_while_the_apps_are_listed_is_seen(people, monkeypatch):
    """Else saving for the new app is refused until the old list runs out."""
    from neo.core import integrations_registry as ir
    people.add_app(_spec(), created_by=MEMBER)
    real, done, versions = people.spec_to_integration, [], [1]
    monkeypatch.setattr(people, "_registry_version", lambda: versions[0])

    def slow(spec):
        row = real(spec)
        if not done:
            done.append(1)
            c = people._conn()
            c.execute("UPDATE org_apps SET created_by = ? WHERE slug = 'acme_expense'", (CO,))
            c.commit()
            c.close()
            versions[0] = 2         # as the other process leaves it
        return row
    monkeypatch.setattr(people, "spec_to_integration", slow)
    ir.get_integration("acme_expense")
    assert ir.get_integration("acme_expense").registration == people.record_stamp("acme_expense")


def test_a_key_for_an_app_that_is_still_there_is_kept(people, monkeypatch, tmp_path):
    from neo.core import integrations_registry as ir
    people.add_app(_spec(api_base_url="https://x.example"), created_by=MEMBER)
    monkeypatch.setattr(ir, "_row_validator", lambda ig, own=None: lambda key: (True, "ok"))
    ir.rotate_api_key(ir.get_integration("acme_expense"), "KEY", MEMBER)
    names = {p.name for p in (tmp_path / "creds").rglob("acme_expense*")}
    assert {"acme_expense_token.json", "acme_expense_enabled.flag"} <= names


@pytest.mark.parametrize("status", [200, 400])
def test_a_refresh_from_the_page_while_the_database_is_busy(people, monkeypatch, status):
    import json
    from neo.core import integrations_registry as ir
    people.add_app(_kind("oauth"), created_by=MEMBER)
    ig = ir.get_integration("acme_expense")
    f = ir._user_token_path(ig, MEMBER)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"access_token": "OLD", "refresh_token": "R", "client_id": "c",
                             "token_uri": "https://x.example/t", "expires_at": 1}))

    def post(url, form, headers=None):
        _busy_once(people, monkeypatch)
        return status, json.dumps({"access_token": "NEW"})
    monkeypatch.setattr(ir, "_http_post_form", post)
    if status == 200:
        ir.refresh_oauth_token(ig, MEMBER)
        assert "NEW" in f.read_text()
    else:
        with pytest.raises(ir.RefreshError, match="HTTP 400"):
            ir.refresh_oauth_token(ig, MEMBER)


@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("status", [200, 400])
def test_a_refresh_from_the_page_is_not_kept_after_the_delete(people, monkeypatch, tmp_path, again, status):
    """The Refresh button, for an app that has not asked for refreshes by itself."""
    import json
    from neo.core import integrations_registry as ir
    people.add_app(_kind("oauth"), created_by=MEMBER)
    ig = ir.get_integration("acme_expense")
    f = ir._user_token_path(ig, MEMBER)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"access_token": "OLD", "refresh_token": "R", "client_id": "c",
                             "token_uri": "https://x.example/t", "expires_at": 1}))

    def post(url, form, headers=None):
        people.remove_app("acme_expense", actor=MEMBER)
        if again:
            people.add_app(_kind("oauth"), created_by=CO)
        return status, json.dumps({"access_token": "NEW"})
    monkeypatch.setattr(ir, "_http_post_form", post)
    with pytest.raises(ir.RefreshError):
        ir.refresh_oauth_token(ig, MEMBER)
    assert not [*(tmp_path / "creds").rglob("acme_expense_token.json")]


def test_only_a_caller_that_asks_sees_who_made_an_app(people):
    """The stamp holds an email address, and list_specs feeds pages and lists."""
    people.add_app(_spec(slug="mine_one"), created_by=MEMBER)
    for rows in (people.list_specs(), people.list_specs(), people._list_specs_uncached()):
        assert rows and not [r for r in rows if "_stamp" in r]
    row = next(r for r in people.list_specs(stamped=True) if r["slug"] == "mine_one")
    assert row["_stamp"] == people.record_stamp("mine_one")
    assert not [r for r in people.list_specs() if "_stamp" in r]


# --- a yes that was given for the app that is gone ------------------------------

def _next_one(people, monkeypatch, spec):
    """The app changes hands right after ``can_manage`` was asked about it."""
    real, done = people.can_manage, []

    def can(slug, actor):
        ok = real(slug, actor)
        if not done:
            done.append(1)
            people.remove_app(slug, actor=BOSS)
            people.add_app(dict(spec), created_by=CO)
        return ok
    monkeypatch.setattr(people, "can_manage", can)
    return done


@pytest.mark.parametrize("what", ["permission", "person", "owner"])
def test_a_yes_for_the_old_app_does_not_count_for_the_next(people, monkeypatch, what):
    spec = _spec(kind="browser_session", permissions=["device_browser"], **LOGIN)
    people.add_app(dict(spec), created_by=MEMBER)
    third = "third@example.com"
    if what == "owner":
        real, done = people._require_owner_or_super, []

        def owner(slug, actor):
            out = real(slug, actor)
            done.append(1)
            people.remove_app(slug, actor=BOSS)
            people.add_app(dict(spec), created_by=CO)
            return out
        monkeypatch.setattr(people, "_require_owner_or_super", owner)
    else:
        done = _next_one(people, monkeypatch, spec)
    with pytest.raises(ValueError, match="deleted meanwhile"):
        if what == "permission":
            people.grant_permission("acme_expense", "device_browser", actor=MEMBER)
        elif what == "person":
            people.share_app("acme_expense", third, actor=MEMBER)
        else:
            people.add_owner("acme_expense", third, actor=MEMBER)
    assert done
    assert not [p for p in people.permission_state("acme_expense") if p.get("granted")]
    assert not people.list_shares("acme_expense")
    assert people._owner_of("acme_expense") == CO and third not in people.list_owners("acme_expense")


@pytest.mark.parametrize("what", ["archive", "visibility"])
def test_a_change_for_the_old_app_does_not_reach_the_next(people, monkeypatch, what):
    people.add_app(_spec(), created_by=MEMBER)
    done = _next_one(people, monkeypatch, _spec())
    with pytest.raises(ValueError, match="deleted meanwhile"):
        if what == "archive":
            people.set_archived("acme_expense", True, actor=MEMBER)
        else:
            people.set_visibility("acme_expense", "org", actor=MEMBER)
    row = people._conn().execute("SELECT * FROM org_apps WHERE slug = 'acme_expense'").fetchone()
    assert done and not row["archived_at"] and row["visibility"] == "private"


@pytest.mark.parametrize("again", [False, True])
def test_a_slow_second_delete_leaves_the_next_app_alone(people, monkeypatch, tmp_path, again):
    """Two taps: the second is still busy when the first is done and the name is taken."""
    people.add_app(_spec(), created_by=MEMBER)
    from neo.domain import app_leftovers
    real, done, key = app_leftovers.retire_service, [], []

    def slow(slug, spec):
        if not done:
            done.append(1)
            assert people.remove_app(slug, actor=MEMBER) is True
            if again:
                people.add_app(_spec(), created_by=CO)
                key.extend(_files(tmp_path, "acme_expense_token.json"))
        return real(slug, spec)
    monkeypatch.setattr(app_leftovers, "retire_service", slow)
    assert people.remove_app("acme_expense", actor=MEMBER) is False
    assert done and people._owner_of("acme_expense") == (CO if again else None)
    assert all(k.exists() for k in key)


@pytest.mark.parametrize("again", [False, True])
def test_switching_on_a_deleted_app_does_not_switch_on_the_next(people, tmp_path, again):
    from neo.core import integrations_registry as reg
    people.add_app(_spec(flag_file="acme_expense_enabled.flag"), created_by=MEMBER)
    row = reg.get_integration("acme_expense")
    flag = reg._user_flag_path(row, None)
    assert flag is not None
    reg.enable(row)
    assert flag.exists()
    people.remove_app("acme_expense", actor=MEMBER)
    flag.unlink(missing_ok=True)
    if again:
        people.add_app(_spec(flag_file="acme_expense_enabled.flag"), created_by=CO)
    with pytest.raises(ValueError, match="deleted meanwhile"):
        reg.enable(row)
    assert not flag.exists()


def test_a_yes_for_an_app_that_is_still_there_counts(people):
    people.add_app(_spec(kind="browser_session", permissions=["device_browser"], **LOGIN), created_by=MEMBER)
    people.grant_permission("acme_expense", "device_browser", actor=MEMBER)
    people.share_app("acme_expense", CO, actor=MEMBER)
    people.add_owner("acme_expense", CO, actor=MEMBER)
    assert [p for p in people.permission_state("acme_expense") if p.get("granted")]
    assert people.list_shares("acme_expense") and CO in people.list_owners("acme_expense")


@pytest.mark.parametrize("again", [False, True])
def test_a_card_for_the_old_app_shares_nothing_of_the_next(people, monkeypatch, again):
    """Made for the first app, tapped by somebody who by then owns another one."""
    from neo.domain import draft_send, share_cards
    clock = [1_800_000_000]
    monkeypatch.setattr(people.time, "time", lambda: clock[0])
    people.add_app(_spec(), created_by=MEMBER)
    card = share_cards.marked({"type": "share", "resource": "app", "id": "acme_expense", "grantee": CO})
    row = {"draft_id": "d1", "created_at": clock[0] + 5, "draft_meta_json": __import__("json").dumps(card)}
    monkeypatch.setattr(draft_send, "assert_can_send", lambda *a: None, raising=False)
    monkeypatch.setattr(draft_send, "_viewer_body", lambda *a: None)
    if again:
        people.remove_app("acme_expense", actor=MEMBER)
        clock[0] += 60
        people.add_app(_spec(), created_by=MEMBER)
        with pytest.raises(draft_send.DraftSendError, match="earlier app"):
            draft_send.send_draft(task={"task_number": 1}, draft=row, sender_email=MEMBER)
    else:
        draft_send.send_draft(task={"task_number": 1}, draft=row, sender_email=MEMBER)
    assert people.list_shares("acme_expense") == ([] if again else [CO])


@pytest.mark.parametrize("what", ["app", "app_owner"])
@pytest.mark.parametrize("again", [False, True])
def test_an_access_request_for_the_old_app_gives_nothing_of_the_next(people, monkeypatch, what, again):
    from neo.domain import access_requests as ar
    clock = [1_800_000_000]
    monkeypatch.setattr(people.time, "time", lambda: clock[0])
    people.add_app(_spec(), created_by=MEMBER)
    row = {"id": "ar_1", "requester": CO, "task_number": 1, "resource": what, "rid": "acme_expense",
           "label": "Acme", "owner": MEMBER, "scope_requested": "standing", "status": "pending",
           "created_at": clock[0] + 5,
           "app_marks": __import__("json").dumps({"acme_expense": people._stamp_mark("acme_expense")})}
    conn = ar._conn()
    conn.execute(f"INSERT INTO access_requests ({','.join(row)}) VALUES ({','.join('?' * len(row))})", [*row.values()])
    conn.commit()
    conn.close()
    if again:
        people.remove_app("acme_expense", actor=MEMBER)
        clock[0] += 60
        people.add_app(_spec(), created_by=MEMBER)
        with pytest.raises(ar.AccessRequestError, match="earlier app"):
            ar.decide("ar_1", clicker=MEMBER, decision="approve", scope="standing")
        assert ar.decide("ar_1", clicker=MEMBER, decision="deny")["status"] == "denied"
    else:
        assert ar.decide("ar_1", clicker=MEMBER, decision="approve", scope="standing")["status"] == "approved"
        assert people.list_shares("acme_expense") == [CO]
    assert not again or not people.list_shares("acme_expense")


@pytest.mark.parametrize("used", [None, "sent", "dismissed"])
@pytest.mark.parametrize("again", [False, True])
def test_a_share_card_shown_again_for_a_new_app_can_be_approved(people, monkeypatch, tmp_path, again, used):
    """An approval is checked against the card's time: the same card shown
    again after the app was replaced is a new question with its own time."""
    import json
    from neo.core.storage import Store
    from neo.web.routes import tasks
    clock = [1_800_000_000]
    monkeypatch.setattr(people.time, "time", lambda: clock[0])
    monkeypatch.setattr(tasks, "mirror_to_channels", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(tasks, "_hold_group_posts", lambda *a, **k: set(), raising=False)
    store = Store(tmp_path / "state.db")
    n, _ = store.get_or_create_task(thread_ts="t-1", owner_email=MEMBER, now=clock[0], session_uuid="s-1",
                                    conversation_id="c-1", local_task_id="l-1", user_message="hi")
    task = dict(store.get_task(n))
    people.add_app(_spec(), created_by=MEMBER)
    card = {"type": "share", "resource": "app", "id": "acme_expense", "grantee": CO,
            "draft_id": "share-acme"}

    def show():
        clock[0] += 60
        assert tasks._deliver_neo_reply(store, dict(task), f"Here.\n\n[DRAFT_CARD: {json.dumps(card)}]\n")
        clock[0] += 60
        return store.get_vulcan_draft(n, "share-acme")
    first = show()
    if used:         # what happened to the old question is no answer to the new one
        meta = {**json.loads(first["draft_meta_json"]), used: True}
        store.update_vulcan_draft(n, "share-acme", draft_meta_json=json.dumps(meta), now=clock[0])
    if again:
        people.remove_app("acme_expense", actor=MEMBER)
        clock[0] += 60
        people.add_app(_spec(), created_by=MEMBER)
    if used:         # a short marker keeps what the card asks for
        card = {"type": "share", "draft_id": "share-acme"}
    second = show()
    assert json.loads(second["draft_meta_json"])["grantee"] == CO
    assert (second["id"] != first["id"]) is again
    assert used is None or bool(json.loads(second["draft_meta_json"]).get(used)) is not again
    assert not people.registered_after("acme_expense", second["created_at"])
