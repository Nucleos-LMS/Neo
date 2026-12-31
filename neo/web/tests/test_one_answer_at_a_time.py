"""One request, one answer, whichever process it comes in by, and nothing left
behind by an answer that failed or died half way (domain/access_requests.py)."""
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from neo.domain import access_requests as ar
from neo.web.tests.test_access_requests import (  # noqa: F401 - fixtures
    ASKER, OWNER, THREAD, _bundle, _xfile, env, xenv)
from neo.web.tests.test_grants_borrow import (  # noqa: F401 - fixtures
    ALEX, APP, KIT, _ask, _usable, app)

REPO = Path(__file__).resolve().parents[3]

# Another server process answering the same request.
_OTHER = textwrap.dedent("""
    import os, signal, sys, time
    from pathlib import Path
    from neo.core import live_db_guard
    live_db_guard.arm()
    from neo.core.storage import Store
    from neo.domain import access_requests as ar
    rid, clicker, what, slow = sys.argv[1:5]
    store = Store(Path(os.environ["NEO_STATE_DB"]))
    real = ar._grant
    def grant(*a):
        n = real(*a)
        if slow == "die":
            os.kill(os.getpid(), signal.SIGKILL)
        print("granted", flush=True)
        time.sleep(float(slow))
        return n
    ar._grant = grant
    try:
        print(ar.decide(rid, clicker=clicker, decision=what, store=store)["status"], flush=True)
    except ar.AccessRequestError as e:
        print(e.code, flush=True)
""")


def _other(rid, what, slow):
    # A server process is no turn: like the app fixture, without the token of
    # the turn that may be running this suite, and on the test's database only.
    e = {k: v for k, v in os.environ.items() if not k.endswith("_TURN_TOKEN")}
    e |= {"PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.Popen([sys.executable, "-c", _OTHER, rid, ALEX, what, slow],
                            cwd=REPO, env=e, stdout=subprocess.PIPE, text=True)


def _end(p):
    if p.poll() is None:
        p.kill()
    p.stdout.close()
    p.wait()


def test_a_yes_in_one_process_and_a_no_in_another(app):  # noqa: F811
    base = app.state.t_base
    rid = _ask(app)
    p = _other(rid, "approve", "1.5")
    try:
        assert p.stdout.readline().strip() == "granted"      # half way through its yes
        with pytest.raises(ar.AccessRequestError) as e:
            ar.decide(rid, clicker=ALEX, decision="deny", store=base)
        assert e.value.code == "already_decided"
        assert p.stdout.readline().strip() == "approved"
    finally:
        _end(p)
    assert ar.get(rid)["status"] == "approved" and _usable()


def test_a_no_after_a_yes_that_died_leaves_nothing_open(app):  # noqa: F811
    base = app.state.t_base
    rid = _ask(app)
    p = _other(rid, "approve", "die")
    try:
        assert p.wait(timeout=60) == -signal.SIGKILL
    finally:
        _end(p)
    assert ar.get(rid)["status"] == "pending"
    assert ar.decide(rid, clicker=ALEX, decision="deny", store=base)["status"] == "denied"
    assert not _usable()


def test_removing_the_person_waits_for_the_answer_and_takes_it_back(app):  # noqa: F811
    from neo.web import cut_access
    base = app.state.t_base
    rid = _ask(app)
    p = _other(rid, "approve", "1.5")
    try:
        assert p.stdout.readline().strip() == "granted"
        base.remove_user(KIT)
        cut_access.stop_work(base, KIT, grace=0)
        assert p.stdout.readline().strip() == "approved"
    finally:
        _end(p)
    base.add_invited_user(KIT, role="member", readmit=True)  # invited back
    assert not _usable()


def test_an_answer_that_never_ends_is_busy_not_a_second_answer(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ar, "DECIDE_WAIT_SECS", 0.3, raising=False)
    rid = _ask(app)
    p = _other(rid, "approve", "4")
    try:
        assert p.stdout.readline().strip() == "granted"
        t = time.monotonic()
        with pytest.raises(ar.AccessRequestError) as e:
            ar.decide(rid, clicker=ALEX, decision="deny", store=app.state.t_base)
        assert e.value.code == "busy" and e.value.status == 503
        assert time.monotonic() - t < 3
    finally:
        _end(p)


@pytest.mark.parametrize("broken", ["save", "last item"])
def test_a_bundle_that_fails_half_way_opens_nothing(xenv, monkeypatch, broken):  # noqa: F811
    oa, _dv, ar_, store = xenv
    monkeypatch.setattr(store, "unshare_task",
                        lambda n, e, **k: store.shares.discard((int(n), e)), raising=False)
    row, _ = _bundle(ar_, store)
    if broken == "save":
        real = ar_._update
        monkeypatch.setattr(ar_, "_update", lambda rid, **k: (_ for _ in ()).throw(
            RuntimeError("disk full")) if k.get("status") == "approved" else real(rid, **k))
    else:
        real_g = ar_._grant
        monkeypatch.setattr(ar_, "_grant", lambda st, it, *a: (_ for _ in ()).throw(
            RuntimeError("gone")) if it["resource"] == "decision" else real_g(st, it, *a))
    with pytest.raises(RuntimeError):
        ar_.decide(row["id"], clicker=OWNER, decision="approve", scope="standing", store=store)
    assert ar_.get(row["id"])["status"] == "pending"
    assert ASKER not in oa.list_shares("money_reader")
    assert (THREAD, ASKER) not in store.shares


@pytest.mark.parametrize("could_see", [True, False])
def test_co_ownership_that_fails_leaves_what_there_was(xenv, monkeypatch, could_see):  # noqa: F811
    oa, _dv, ar_, store = xenv
    if could_see:
        oa.share_app("money_reader", ASKER, actor=OWNER)
    row, _ = _xfile(ar_, store, resource="app_owner", rid="money_reader")
    real = ar_._update
    monkeypatch.setattr(ar_, "_update", lambda rid, **k: (_ for _ in ()).throw(
        RuntimeError("disk full")) if k.get("status") == "approved" else real(rid, **k))
    with pytest.raises(RuntimeError):
        ar_.decide(row["id"], clicker=OWNER, decision="approve", store=store)
    assert ASKER not in oa.list_owners("money_reader")
    assert (ASKER in oa.list_shares("money_reader")) is could_see
    monkeypatch.setattr(ar_, "_update", real)
    out = ar_.decide(row["id"], clicker=OWNER, decision="approve", store=store)
    assert out["status"] == "approved" and "_viewed" not in (out.get("items_json") or "")


class _Died(BaseException):
    """The process ends here: nothing after it runs, no clean-up either."""


def _dies(monkeypatch, ar_, after):
    real, n = ar_._grant, []

    def grant(*a):
        out = real(*a)
        n.append(1)
        if len(n) == after:
            raise _Died
        return out
    monkeypatch.setattr(ar_, "_grant", grant)
    return lambda: monkeypatch.setattr(ar_, "_grant", real)


def _shares(oa, store):
    return ASKER in oa.list_shares("money_reader"), (THREAD, ASKER) in store.shares


@pytest.mark.parametrize("then", ["deny", "part", "sweep", "gone", "again"])
def test_whatever_a_yes_that_died_had_opened_is_taken_back(xenv, monkeypatch, then):  # noqa: F811
    oa, _dv, ar_, store = xenv
    monkeypatch.setattr(store, "unshare_task",
                        lambda n, e, **k: store.shares.discard((int(n), e)), raising=False)
    row, _ = _bundle(ar_, store)
    rid = row["id"]
    its = [i["resource"] for i in ar_.items_of(ar_.get(rid))]
    alive = _dies(monkeypatch, ar_, len(its))
    with pytest.raises(_Died):
        ar_.decide(rid, clicker=OWNER, decision="approve", scope="run", store=store)
    alive()
    assert _shares(oa, store) == (True, True) and ar_.get(rid)["status"] == "pending"
    kw = {"clicker": OWNER, "store": store}
    if then == "deny":
        ar_.decide(rid, decision="deny", **kw)
    elif then == "part":
        ar_.decide(rid, decision="approve", items=[its.index("decision")], **kw)
    elif then == "sweep":
        ar_.sweep(store, wake=lambda r: True)
        assert ar_.get(rid)["status"] == "pending"
    elif then == "gone":
        ar_.close_pending(store, ASKER)
    else:
        out = ar_.decide(rid, decision="approve", scope="run", **kw)
        assert out["granted_new"] == 1          # so "this run only" still ends
        ar_.sweep(store, wake=lambda r: True, now=out["expires_at"] + 1)
        assert _shares(oa, store) == (False, True)
        return
    assert _shares(oa, store) == (False, False)


def test_a_no_leaves_a_yes_given_another_way(app):  # noqa: F811
    base = app.state.t_base
    rid = _ask(app)
    base.grant_connection(ALEX, KIT, APP, granted_by=ALEX)      # on the sharing page
    assert _usable()
    assert ar.decide(rid, clicker=ALEX, decision="deny", store=base)["status"] == "denied"
    assert _usable()


def test_what_could_not_be_taken_back_is_tried_again(xenv, monkeypatch):  # noqa: F811
    oa, _dv, ar_, store = xenv
    row, _ = _xfile(ar_, store, resource="app", rid="money_reader")
    real_u, real_undo = ar_._update, ar_._undo
    monkeypatch.setattr(ar_, "_update", lambda rid, **k: (_ for _ in ()).throw(
        RuntimeError("disk full")) if k.get("status") == "approved" else real_u(rid, **k))
    monkeypatch.setattr(ar_, "_undo", lambda *a: 1 / 0)
    with pytest.raises(RuntimeError, match="disk full"):
        ar_.decide(row["id"], clicker=OWNER, decision="approve", store=store)
    monkeypatch.setattr(ar_, "_update", real_u)
    with pytest.raises(ar_.AccessRequestError) as e:
        ar_.decide(row["id"], clicker=OWNER, decision="deny", store=store)
    assert e.value.code == "not_taken_back" and e.value.status == 503
    monkeypatch.setattr(ar_, "_undo", real_undo)
    ar_.sweep(store, wake=lambda r: True)
    assert ASKER not in oa.list_shares("money_reader")


def test_a_lock_that_cannot_be_opened_is_not_called_somebody_elses(app, monkeypatch):  # noqa: F811
    rid = _ask(app)
    real = os.open

    def refuse(p, *a, **k):
        if str(p).endswith(".answers.lock"):
            raise PermissionError(p)
        return real(p, *a, **k)
    monkeypatch.setattr(os, "open", refuse)
    with pytest.raises(ar.AccessRequestError) as e:
        ar.decide(rid, clicker=ALEX, decision="deny", store=app.state.t_base)
    assert e.value.code == "not_saved" and e.value.status == 503


def test_an_unfinished_yes_does_not_undo_a_later_one(xenv, monkeypatch):  # noqa: F811
    oa, _dv, ar_, store = xenv
    monkeypatch.setattr(store, "unshare_task",
                        lambda n, e, **k: store.shares.discard((int(n), e)), raising=False)
    one, _ = _xfile(ar_, store, resource="app", rid="money_reader")
    alive = _dies(monkeypatch, ar_, 1)
    with pytest.raises(_Died):
        ar_.decide(one["id"], clicker=OWNER, decision="approve", scope="standing", store=store)
    alive()
    conn = ar_._conn()      # the second is asked before the first was answered
    conn.execute("UPDATE access_requests SET requester = 'x' WHERE id = ?", (one["id"],))
    conn.commit()
    oa.revoke_share("money_reader", ASKER, actor=OWNER)
    two, _ = _bundle(ar_, store)
    oa.share_app("money_reader", ASKER, actor=OWNER)
    conn.execute("UPDATE access_requests SET requester = ? WHERE id = ?", (ASKER, one["id"]))
    conn.commit()
    conn.close()
    ar_.decide(two["id"], clicker=OWNER, decision="approve", scope="standing", store=store)
    ar_.sweep(store, wake=lambda r: True)
    assert _shares(oa, store) == (True, True)


def test_what_changed_hands_is_still_taken_back(xenv, monkeypatch):  # noqa: F811
    oa, _dv, ar_, store = xenv
    row, _ = _xfile(ar_, store, resource="app_owner", rid="money_reader")
    alive = _dies(monkeypatch, ar_, 1)
    with pytest.raises(_Died):
        ar_.decide(row["id"], clicker=OWNER, decision="approve", store=store)
    alive()
    conn = oa._conn()
    conn.execute("UPDATE org_apps SET owner_email = 'new@corp.example' WHERE slug = 'money_reader'")
    conn.commit()
    conn.close()
    assert ASKER in oa.list_owners("money_reader")
    ar_.close_pending(store, ASKER)
    assert ASKER not in oa.list_owners("money_reader")


def _half(ar_, store, monkeypatch, row=None):
    row = row or _xfile(ar_, store, resource="app_owner", rid="money_reader")[0]
    alive = _dies(monkeypatch, ar_, 1)
    with pytest.raises(_Died):
        ar_.decide(row["id"], clicker=OWNER, decision="approve", store=store)
    alive()
    return row


def test_a_yes_waits_while_an_earlier_one_cannot_be_undone(xenv, monkeypatch):  # noqa: F811
    oa, _dv, ar_, store = xenv
    monkeypatch.setattr(store, "unshare_task",
                        lambda n, e, **k: store.shares.discard((int(n), e)), raising=False)
    two, _ = _bundle(ar_, store)        # both are asked before either is answered
    one, _ = _xfile(ar_, store, resource="app_owner", rid="money_reader")
    assert one["id"] != two["id"]
    _half(ar_, store, monkeypatch, one)
    real = ar_._undo
    monkeypatch.setattr(ar_, "_undo", lambda *a: 1 / 0)
    kw = {"clicker": OWNER, "decision": "approve", "scope": "standing", "store": store}
    with pytest.raises(ar_.AccessRequestError) as e:
        ar_.decide(two["id"], **kw)
    assert e.value.code == "not_taken_back" and ar_.get(two["id"])["status"] == "pending"
    monkeypatch.setattr(ar_, "_undo", real)
    ar_.decide(two["id"], **kw)
    ar_.sweep(store, wake=lambda r: True)
    assert ASKER in oa.list_shares("money_reader")


def test_a_note_about_a_deleted_app_is_done_with(xenv, monkeypatch):  # noqa: F811
    oa, _dv, ar_, store = xenv
    row = _half(ar_, store, monkeypatch)
    conn = oa._conn()
    for t in ("org_apps", "org_app_shares", "org_app_owners"):
        conn.execute(f"DELETE FROM {t} WHERE slug = 'money_reader'")
    conn.commit()
    conn.close()
    ar_.close_pending(store, ASKER)     # raises when something is still open
    assert ar_.get(row["id"])["status"] == "denied"
