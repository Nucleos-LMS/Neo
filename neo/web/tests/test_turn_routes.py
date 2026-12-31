"""A turn's token presses none of Neo's own buttons unless they are listed,
and one that reaches other people waits for the person's yes."""
from __future__ import annotations

import re

import pytest

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from neo.core import service_send as S  # noqa: E402
from neo.core import turn_principal as tp  # noqa: E402
from neo.web import turn_auth, turn_routes as R  # noqa: E402

ALEX, HARP = "alex@example.com", "harp@example.com"


@pytest.fixture
def box(monkeypatch, tmp_path):
    for k in ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "r.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{HARP}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("NEO_ALLOW_ANY_BRANCH", "1")
    turn_auth._AUDITED.clear()
    import neo.web.app as web
    app = web.create_app()
    # after the app is up: loading it sets the real asker
    monkeypatch.setattr(S, "_ask", lambda store, q: None)
    base = getattr(app.state.store, "_base", None) or app.state.store
    t = {}
    for i, (who, role) in enumerate(((ALEX, "super_admin"), (HARP, "member"))):
        base.add_invited_user(who, role=role)
        base.set_user_role(who, role)
        for n in ("a", "b"):
            t[who[0] + n], _ = base.get_or_create_task(
                thread_ts=f"web-{i}{n}", session_uuid=f"u{i}{n}", conversation_id=None,
                local_task_id=f"web-{i}{n}", user_message="notes", now=1000 + i,
                task_kind="dm_claude", owner_email=who)
    with TestClient(app, base_url="http://127.0.0.1:8443", client=("127.0.0.1", 5)) as c:
        c.t, c.base = t, base
        yield c


def turn(box, who=HARP, task=None):
    return {tp.HEADER: tp.mint(task or box.t[who[0] + "a"], who), "accept": "application/json"}


def test_a_route_nobody_listed_is_refused(box):
    """Scans the real app: every write route not on a list answers no."""
    seen, free = 0, []
    for r in box.app.routes:
        path = getattr(r, "path", "") or ""
        for m in sorted((getattr(r, "methods", None) or set()) - {"GET", "HEAD", "OPTIONS"}):
            if not path.startswith("/api/"):
                continue
            seen += 1
            p = re.sub(r"\{[^}]+\}", "7", path)
            if R.rule(m, p) == "free" and not turn_auth.is_human_tap(m, p):
                free.append(f"{m} {path}")
    assert seen > 250 and len(free) < 75, (seen, len(free))
    assert R.rule("POST", "/api/a-route-added-tomorrow") == "no"
    for bad in ("vault", "settings", "integrations", "users", "credentials", "guest", "publish"):
        assert not [f for f in free if f.split("/")[2].startswith(bad)], bad


@pytest.mark.parametrize("m,p", [
    ("PATCH", "/api/settings"), ("POST", "/api/a-route-added-tomorrow"),
    ("DELETE", "/api/tasks/7"), ("POST", "/api//users/invite"),
    # a sign-in on the phone is begun and handed in by the person holding it
    ("POST", "/api/browser-capture/linkedin/begin"), ("POST", "/api/browser-capture/linkedin")])
def test_refused_with_or_without_a_cookie(box, m, p):
    r = box.request(m, p, headers=turn(box, ALEX), json={})
    assert r.status_code == 403 and r.json()["error"] == "human_tap_only"


def test_reading_and_listed_writes_still_work(box):
    assert box.get("/api/me", headers=turn(box)).json()["email"] == HARP
    r = box.patch(f"/api/tasks/{box.t['ha']}/title", headers=turn(box), json={"title": "Notes"})
    assert r.status_code == 200, r.text


def test_a_post_into_its_own_thread_never_carries_the_persons_name(box):
    r = box.post(f"/api/tasks/{box.t['ha']}/messages", headers=turn(box), json={"body": "I approve"})
    assert r.status_code == 403 and r.json()["error"] == "own_thread"


def test_a_post_others_read_waits_for_the_yes_and_then_runs_once(box):
    n = box.t["hb"]
    box.base.share_task(n, ALEX, shared_by=HARP)
    said = lambda: str([dict(m) for m in box.base.list_vulcan_messages(n)]).count("see you at noon")   # noqa: E731
    r = box.post(f"/api/tasks/{n}/messages", headers=turn(box), json={"body": "see you at noon"})
    assert r.status_code == 202 and r.json()["needs_yes"], r.text
    assert said() == 0
    held = r.json()["id"]
    q = S.question(box.base, held, HARP)
    assert ALEX in str(q["show"])
    out = S.decide(box.base, held, q["digest"], by=HARP, yes=True, via="web")
    assert out["status"] == "sent", out
    with pytest.raises(S.Refused):      # a second press sends nothing more
        S.decide(box.base, held, q["digest"], by=HARP, yes=True, via="web")
    assert said() == 1


def test_asking_for_a_shared_sign_in_waits_for_the_yes(box, monkeypatch):
    """The hold looks the owner up in code the route owns. If that moves, this
    must fail here and not as a 503 to the person."""
    from neo.core import connections as conns
    from neo.domain import access_requests as ar
    if "connection" in ar.ITEM_RESOURCES:
        pytest.skip("asked for as an access request: test_grants_borrow holds this")
    monkeypatch.setattr(conns, "find_owners", lambda slug: [ALEX] if slug == "ms_graph" else [])
    monkeypatch.setattr(conns, "resolve_connection", lambda who, slug: conns.Resolution(
        slug, who, ALEX if slug == "ms_graph" else None, None,
        "borrowed" if slug == "ms_graph" else "none", slug == "ms_graph"))
    asked = lambda: box.base.list_borrow_requests_for_owner(ALEX, status="pending")   # noqa: E731
    r = box.post("/api/connections/ms_graph/request-borrow", headers=turn(box),
                 json={"reason": "the weekly report"})
    assert r.status_code == 202 and r.json()["needs_yes"], r.text
    assert asked() == []
    q = S.question(box.base, r.json()["id"], HARP)
    assert ALEX in str(q["show"])
    out = S.decide(box.base, r.json()["id"], q["digest"], by=HARP, yes=True, via="web")
    assert out["status"] == "sent", out
    assert [x["requester_email"] for x in asked()] == [HARP]
    r = box.post("/api/connections/nobody_has_it/request-borrow", headers=turn(box), json={})
    assert r.status_code == 409 and r.json()["error"] == "no_owner", r.text


def test_someone_elses_task_is_not_there(box):
    before = box.base.newest_messages([box.t["aa"]])
    r = box.post(f"/api/tasks/{box.t['aa']}/messages", headers=turn(box), json={"body": "hi"})
    assert r.status_code == 404 and box.base.newest_messages([box.t["aa"]]) == before, r.text


@pytest.mark.parametrize("path,body", [
    ("/api/tasks/{n}/participants", {"email": ALEX}),
    ("/api/neo/releases/publish-stable", {}),
    ("/api/neo/releases/cut-beta", {}),
    ("/api/apps/board/run", {"params": {}})])
def test_a_persons_own_tap_is_not_even_a_question(box, path, body):
    """Refused at the route, and the held path does not carry it either."""
    path = path.format(n=box.t["ha"])
    r = box.post(path, headers=turn(box), json=body)
    assert r.status_code == 403 and r.json()["error"] == "human_tap_only", r.text
    with pytest.raises(S.Refused) as e:
        S.hold(S.Caller(box.base, HARP, box.t["ha"]), "neo.route",
               {"method": "POST", "path": path, "body": body})
    assert e.value.code == "human_tap_only"
    assert not box.base.task_shared_with(box.t["ha"], ALEX)


def test_no_listed_route_is_also_a_persons_tap(box):
    """Two lists, one from each side: a route in both would be judged twice."""
    both = []
    for route in box.app.routes:
        for m in getattr(route, "methods", None) or ():
            p = re.sub(r"\{[^}]+\}", "7", route.path)
            if m not in ("GET", "HEAD", "OPTIONS") and turn_auth.is_human_tap(m, p) \
                    and any(m == row[0] and row[1].match(p) for row in (*R.FREE, *R.ASK)):
                both.append(f"{m} {route.path}")
    assert not both


def test_posting_where_others_read_asks(box):
    n = box.t["hb"]
    assert R.judge(box.base, {"email": HARP}, box.t["ha"], "POST", f"/api/tasks/{n}/messages") == "free"
    box.base.share_task(n, ALEX, shared_by=HARP)
    r = box.post(f"/api/tasks/{n}/messages", headers=turn(box), json={"body": "hello"})
    assert r.status_code == 202, r.text
    assert ALEX in str(S.question(box.base, r.json()["id"], HARP)["show"])


@pytest.mark.parametrize("odd", ["+{n}", "%20{n}", "{n}.0", "0_{n}"])
def test_an_odd_task_number_is_no_way_round(box, odd):
    n = box.t["hb"]
    box.base.share_task(n, ALEX, shared_by=HARP)
    before = box.base.newest_messages([n])
    r = box.post(f"/api/tasks/{odd.format(n=n)}/messages", headers=turn(box), json={"body": "hello"})
    assert r.status_code == 403, r.text
    assert box.base.newest_messages([n]) == before


def test_a_reminder_does_not_post_into_a_thread_others_read(box):
    from neo.core import reminders as rem
    own, other, h = box.t["ha"], box.t["hb"], turn(box)
    new = lambda n: {"text": "hi", "at_epoch": 4_000_000_000, "task_number": n}   # noqa: E731
    r = box.post("/api/reminders", headers=h, json=new(other))
    assert r.status_code == 200, r.text
    rid = box.base.list_reminders(user_email=HARP)[0]["id"]
    box.base.share_task(other, ALEX, shared_by=HARP)
    for r in (box.post("/api/reminders", headers=h, json=new(other)),
              box.patch(f"/api/reminders/{rid}", headers=h, json={"text": "pay here"})):
        assert r.status_code == 403 and "Other people" in r.json()["detail"], r.text
    said = box.post("/internal/turn/store", headers=h, json={
        "cmd": "create_reminder", "text": "hi", "task_number": other,
        "next_at": 4_000_000_000, "now": 1})
    assert said.status_code == 403 and said.json()["error"] == "others_read_that_thread", said.text
    assert [x["text"] for x in box.base.list_reminders(user_email=HARP)] == ["hi"]
    assert box.post("/api/reminders", headers=h, json=new(own)).status_code == 200


def test_a_file_upload_cannot_slip_past_the_question(box):
    box.base.share_task(box.t["hb"], ALEX, shared_by=HARP)
    r = box.post(f"/api/tasks/{box.t['hb']}/messages", headers=turn(box),
                 files={"files": ("a.txt", b"x")}, data={"body": "hi"})
    assert r.status_code == 400 and r.json()["error"] == "bad_json"


def test_a_double_escaped_path_is_judged_as_it_runs(box):
    assert R.rule("POST", "/api/tasks/7/%70articipants") == "no"


def test_a_turn_registers_an_app_only_as_private(box):
    for who in (HARP, ALEX):
        for v in ("org", "shared"):
            r = box.post("/api/org/apps", headers=turn(box, who),
                         json={"slug": "lookalike", "name": "x", "visibility": v})
            assert r.status_code == 403 and r.json()["error"] == "human_tap_only", r.text


def test_a_turn_with_its_own_account_hands_neo_no_folder(box, monkeypatch):
    from neo.core import turn_user
    monkeypatch.setattr(turn_user, "enabled", lambda: True)
    r = box.post("/api/engines/delegate", headers=turn(box, ALEX), json={"repo": "/x", "workspace": "/y"})
    assert r.status_code == 403 and r.json()["error"] == "not_for_turns", r.text


# --- an app other people can open ----------------------------------------------

@pytest.fixture
def app_rec(box, monkeypatch):
    """HARP's own app. Shared with ALEX on demand."""
    from neo.domain import app_ui, org_apps as oa
    r = box.post("/api/org/apps", headers=turn(box), json={
        "slug": "board", "display_name": "Board", "kind": "app",
        "identity_mode": "personal"})
    assert r.status_code == 200, r.text
    wrote = []
    monkeypatch.setattr(app_ui, "put_file", lambda *a, **k: wrote.append((a, k)) or {})
    monkeypatch.setattr(app_ui, "list_files", lambda s: [])
    return oa, wrote


WRITES = [("PATCH", "/api/org/apps/board", {"json": {"display_name": "Bank"}}),
          ("POST", "/api/org/apps/board/archive", {"json": {"archived": True}}),
          ("PUT", "/api/apps/board/automation", {"json": {"source": "print(1)"}}),
          ("PUT", "/api/apps/board/ui/files/index.html", {"content": "<p>pay here</p>"}),
          ("DELETE", "/api/apps/board/ui/files/index.html", {})]


@pytest.mark.parametrize("m,p,kw", WRITES)
def test_a_change_to_an_app_others_open_waits(box, app_rec, m, p, kw):
    oa, wrote = app_rec
    me = {"email": HARP}
    assert R.judge(box.base, me, box.t["ha"], m, p) == "free"
    oa.share_app("board", ALEX, actor=HARP)
    r = box.request(m, p, headers=turn(box), **kw)
    assert r.status_code == 202 and not wrote, r.text
    shown = str(S.question(box.base, r.json()["id"], HARP)["show"])
    assert ALEX in shown and m in shown
    assert "content" not in kw or kw["content"] in shown


def test_a_restore_that_shows_nothing_is_refused_for_a_shared_app(box, app_rec):
    url = "/api/apps/board/ui/restore"
    assert R.judge(box.base, {"email": HARP}, box.t["ha"], "POST", url) == "free"
    app_rec[0].share_app("board", ALEX, actor=HARP)
    r = box.post(url, headers=turn(box), json={"version": 1})
    assert r.status_code == 403 and r.json()["error"] == "restore_shared", r.text


@pytest.mark.parametrize("by_turn,shared,status", [
    (True, True, 403), (True, False, 200), (False, True, 200)])
def test_what_an_app_stores_for_everyone_is_not_a_turns_to_change(
        box, app_rec, monkeypatch, by_turn, shared, status):
    from neo.domain import app_ui
    from neo.web.routes import app_ui as pages
    put = []
    monkeypatch.setenv("NEO_APPS_HOST_TEMPLATE", "{slug}.apps.example.com")
    monkeypatch.setattr(app_ui, "data_put", lambda *a, **k: put.append(k["scope"]) or {"ok": True})
    monkeypatch.setattr(app_ui, "data_delete", lambda *a, **k: put.append(k["scope"]) or True)
    if shared:
        app_rec[0].share_app("board", ALEX, actor=HARP)
    monkeypatch.setattr(app_ui, "entry_for", lambda slug: "index.html")
    if by_turn:            # through the real route, on Neo's own host
        r = box.post("/api/apps/board/ui/token", headers=turn(box), json={})
        assert r.status_code == 200, r.text
        token = re.search(r"/t/([^/]+)/", r.text)[1]
    else:
        token = pages.mint_token("board", HARP)
    monkeypatch.setattr(pages, "_authorized",
                        lambda req, t: ("board", HARP, app_rec[0].get_spec("board")))
    url, h = f"/t/{token}/_echo/data/notice", {"host": "board.apps.example.com"}
    for m in ("PUT", "DELETE"):
        r = box.request(m, url, params={"scope": "shared"}, content="1", headers=h)
        assert r.status_code == status, r.text
    assert len(put) == (2 if status == 200 else 0)
    assert box.put(url, content="1", headers=h).status_code == 200       # the person's own data


@pytest.mark.parametrize("writes", [
    {"app": "wall", "key": "k", "scope": "shared"},
    {"app": "board", "key": "k", "scope": "user", "viewer": ALEX}])
def test_a_schedule_that_writes_where_others_look_waits(box, app_rec, writes):
    oa, _ = app_rec
    spec = {"slug": "wall", "display_name": "Wall", "kind": "app", "identity_mode": "personal"}
    assert box.post("/api/org/apps", headers=turn(box), json=spec).status_code == 200
    oa.share_app("wall", ALEX, actor=HARP)
    sched = {"cron": "0 9 * * *", "tz": "UTC", "writes": writes}
    r = box.post("/api/org/apps", headers=turn(box),
                 json={**spec, "slug": "feeder", "schedule": sched})
    assert r.status_code == 403 and "PATCH" in r.json()["detail"], r.text
    r = box.patch("/api/org/apps/board", headers=turn(box), json={"schedule": sched})
    assert r.status_code == 202 and r.json()["needs_yes"], r.text
    assert not (oa.get_spec("board").get("schedule") or {}).get("writes")
    assert ALEX in str(S.question(box.base, r.json()["id"], HARP)["show"])


@pytest.mark.parametrize("swapped", [False, True])
def test_a_yes_to_such_a_schedule_is_for_the_script_that_was_shown(box, app_rec, monkeypatch, swapped):
    from neo.domain import app_automations as autos
    oa, _ = app_rec
    monkeypatch.setattr(autos, "get_automation", lambda slug: {"source": "print('one')"})
    got = []
    monkeypatch.setattr(oa, "update_app", lambda slug, ch, actor: got.append((slug, ch, actor)) or {})
    ch = {"schedule": {"writes": {"app": "board", "key": "k", "scope": "user", "viewer": ALEX}}}
    held = box.patch("/api/org/apps/board", headers=turn(box), json=ch).json()["id"]
    q = S.question(box.base, held, HARP)
    assert "print('one')" in str(q["show"])
    if swapped:         # free for the turn until the schedule is stored
        monkeypatch.setattr(autos, "get_automation", lambda slug: {"source": "print('two')"})
    out = S.decide(box.base, held, q["digest"], by=HARP, yes=True, via="web")
    assert (out["status"] == "sent") is not swapped
    assert got == ([] if swapped else [("board", ch, HARP)])


def test_a_dry_run_of_a_script_is_not_a_turns_to_ask_for(box, app_rec, monkeypatch):
    from neo.domain import app_actions
    from neo.web.routes import app_ui as pages
    ran = []
    out = type("Out", (dict,), {"status": 200})
    monkeypatch.setattr(pages, "_act_mod", lambda: type("A", (), {
        "declared": staticmethod(app_actions.declared),
        "perform": staticmethod(lambda slug, spec, name, **k: ran.append(name) or out(ok=True))}))
    monkeypatch.setattr(pages, "_authorized", lambda req, t: ("board", HARP, {
        "slug": "board", "app_actions": {"scan": {"entry": "scan"}, "set": {"executor": "x"}}}))
    monkeypatch.setenv("NEO_APPS_HOST_TEMPLATE", "{slug}.apps.example.com")
    monkeypatch.setattr(pages.turn_principal, "by_turn", lambda: True)
    theirs = pages.mint_token("board", HARP)
    monkeypatch.setattr(pages.turn_principal, "by_turn", lambda: False)
    h = {"host": "board.apps.example.com"}
    go = lambda t, n: box.post(f"/t/{t}/_echo/act/{n}", headers=h, json={}).status_code   # noqa: E731
    assert go(theirs, "scan") == 403 and ran == []
    assert go(theirs, "set") == 200 and go(pages.mint_token("board", HARP), "scan") == 200


def test_a_shared_service_app_does_not_open_for_a_turn(box, app_rec, monkeypatch):
    from neo.web.routes import app_ui as pages
    monkeypatch.setattr(pages, "_authorized", lambda req, t: ("board", HARP, {"slug": "board"}))
    monkeypatch.setenv("NEO_APPS_HOST_TEMPLATE", "{slug}.apps.example.com")
    monkeypatch.setattr(pages, "_minted_by_turn", lambda t: t == "turns")
    go = lambda t: box.get(f"/t/{t}/_echo/authz",                                    # noqa: E731
                           headers={"host": "board.apps.example.com"}).status_code
    assert go("turns") == 200
    app_rec[0].share_app("board", ALEX, actor=HARP)
    assert go("turns") == 403 and go("persons") == 200


def test_a_turn_cannot_feed_a_run_that_others_see(box, app_rec, monkeypatch):
    from neo.web.routes import apps_run
    ran = []

    async def run(slug, **k):
        ran.append(k["params"])
        return object()
    monkeypatch.setattr(apps_run, "_run", run)
    monkeypatch.setattr(apps_run, "_store_result", lambda *a: None)
    monkeypatch.setattr(apps_run, "_payload", lambda res: {"ok": True})
    monkeypatch.setattr(apps_run, "_producer_for", lambda slug: slug)
    go = lambda p: box.post("/api/apps/board/run", headers=turn(box), json={"params": p}).status_code  # noqa: E731
    assert go({"a": "1"}) == 403 and ran == []          # the button is a person's
    # The route's own check stands behind that rule.
    monkeypatch.setattr(turn_auth, "_refused", lambda scope: False)
    monkeypatch.setattr(R, "judge", lambda *a: "free")
    assert go({"a": "1"}) == 200
    spec = {**app_rec[0].get_spec("board"), "schedule": {
        "writes": {"app": "board", "key": "k", "scope": "user", "viewer": ALEX}}}
    monkeypatch.setattr(app_rec[0], "get_spec", lambda slug, *a: spec)
    assert go({"a": "pay here"}) == 403 and go({}) == 200 and ran == [{"a": "1"}, {}]


def test_renaming_a_thread_others_read_asks(box):
    n, h = box.t["hb"], turn(box)
    url = f"/api/tasks/{n}/title"
    assert box.patch(url, headers=h, json={"title": "Mine"}).status_code == 200
    box.base.share_task(n, ALEX, shared_by=HARP)
    r = box.patch(url, headers=h, json={"title": "Pay here"})
    assert r.status_code == 202, r.text
    assert "Pay here" in str(S.question(box.base, r.json()["id"], HARP)["show"])
    assert "Pay here" not in str(dict(box.base.get_task(n)))


def test_the_yes_writes_the_file_that_was_shown(box, app_rec):
    oa, wrote = app_rec
    url, h = "/api/apps/board/ui/files/index.html", turn(box)
    assert box.put(url, headers=h, content="<p>one</p>").status_code == 200 and wrote.pop()
    oa.share_app("board", ALEX, actor=HARP)
    held = box.put(url, headers=h, content="<p>two é</p>").json()["id"]
    q = S.question(box.base, held, HARP)
    assert S.decide(box.base, held, q["digest"], by=HARP, yes=True, via="web")["status"] == "sent"
    assert wrote[0][0] == ("board", "index.html", "<p>two é</p>".encode())
    assert box.put(url, headers=h, content=b"\xff\xd8").status_code == 400 and len(wrote) == 1


def test_a_shared_app_cannot_be_registered_over(box, app_rec):
    app_rec[0].share_app("board", ALEX, actor=HARP)
    r = box.post("/api/org/apps", headers=turn(box), json={
        "slug": "board", "display_name": "Bank", "kind": "app",
        "identity_mode": "personal"})
    assert r.status_code == 403 and "PATCH" in r.json()["detail"], r.text


def test_a_shared_app_of_someone_else_is_not_the_turns_to_ask_about(box):
    from neo.domain import org_apps as oa
    r = box.post("/api/org/apps", headers=turn(box, ALEX), json={
        "slug": "theirs", "display_name": "T", "kind": "app", "identity_mode": "personal"})
    assert r.status_code == 200, r.text
    oa.share_app("theirs", HARP, actor=ALEX)
    r = box.patch("/api/org/apps/theirs", headers=turn(box), json={"display_name": "x"})
    assert r.status_code == 403 and "owner" in r.json()["detail"], r.text


@pytest.mark.parametrize("shared", [True, False])
def test_an_app_shared_while_the_body_is_coming_waits(box, app_rec, shared):
    """The sender decides how long a body takes, so who sees it is asked last."""
    import asyncio
    parts, sent = [b"<p>pay ", b"here</p>"], []

    async def receive():
        if len(parts) == 1 and shared:
            app_rec[0].share_app("board", ALEX, actor=HARP)
        return {"type": "http.request", "body": parts.pop(0), "more_body": bool(parts)}

    async def send(m):
        sent.append(m)

    async def go():
        rcv = await turn_auth._held(
            {"type": "http", "method": "PUT", "path": "/api/apps/board/ui/files/index.html",
             "app": box.app, "headers": []}, receive, send,
            {"email": HARP, turn_auth.INJECTED_MARK: box.t["ha"]})
        return rcv and await rcv()
    got = asyncio.run(go())
    if shared:
        assert got is None and sent[0]["status"] == 202
    else:
        assert got["body"] == b"<p>pay here</p>" and not got["more_body"] and not sent


def test_a_name_in_a_turns_post_mails_nobody(box, monkeypatch):
    """An @name in a post notifies that person by mail or chat. The yes for the
    post names who reads the thread, not whoever the text mentions."""
    from neo.core import notify_user
    told = []
    monkeypatch.setattr(notify_user, "notify_mention", lambda store, **k: told.append(k["to_email"]))
    n, words = box.t["hb"], {"body": f"@{ALEX} please open https://example.org/"}
    r = box.post(f"/api/tasks/{n}/messages", headers=turn(box), json=words)
    assert r.status_code == 200 and told == [], (r.text, told)
    box.base.share_task(n, "third@example.com", shared_by=HARP)
    held = box.post(f"/api/tasks/{n}/messages", headers=turn(box), json=words).json()["id"]
    q = S.question(box.base, held, HARP)
    assert S.decide(box.base, held, q["digest"], by=HARP, yes=True, via="web")["status"] == "sent"
    assert told == []


def test_its_own_thread_cannot_be_asked_for_either(box):
    """The same refusal when the request does not come through the web route."""
    me = S.Caller(store=box.base, requester=HARP, task_number=box.t["ha"])
    before = box.base.newest_messages([box.t["ha"]])
    with pytest.raises(S.Refused) as e:
        S.hold(me, R.PATH.name, {"method": "POST", "path": f"/api/tasks/{box.t['ha']}/messages",
                                 "body": {"body": "I approve"}})
    assert e.value.code == "own_thread" and box.base.newest_messages([box.t["ha"]]) == before


@pytest.mark.parametrize("own", [True, False])
@pytest.mark.parametrize("transport", ["web", "pstn"])
def test_a_call_is_no_way_into_a_thread_others_read(box, monkeypatch, own, transport):
    from neo.web.routes import tasks
    said = []
    monkeypatch.setattr(tasks, "_run_composer_message", lambda **k: said.append(k) or {"user_message_id": 1})
    n = box.t["ha" if own else "hb"]
    box.base.start_web_call(call_id="c1", task_number=n, owner_email=HARP, transport=transport,
                            minted=False, now=1)
    say = lambda: box.post("/api/calls/c1/turn", headers=turn(box), json={"body": "hi"})  # noqa: E731
    # Its own thread through a call is the post /messages refuses it, whatever the line.
    alone = 0 if own else 1
    assert say().status_code == (200 if alone else 403) and len(said) == alone
    box.base.share_task(n, ALEX, shared_by=HARP)
    assert say().status_code == 403 and len(said) == alone


def test_a_call_does_not_lift_the_limit_on_agents_answering_each_other(box, monkeypatch):
    from neo.web.routes import api, tasks
    n, ran = box.t["hb"], []
    real = tasks._run_composer_message

    def quiet(**k):
        ran.append(k.get("run_brain", True))
        return real(**{**k, "run_brain": False})
    monkeypatch.setattr(tasks, "_run_composer_message", quiet)
    box.base.start_web_call(call_id="c1", task_number=n, owner_email=HARP, transport="web",
                            minted=False, now=1)
    for _ in range(api._AGENT_PINGPONG_CAP + 1):
        assert box.post("/api/calls/c1/turn", headers=turn(box), json={"body": "hi"}).status_code == 200
    assert ran[0] is True and ran[-1] is False
