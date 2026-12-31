"""Per-device permissions + the remote terminal queue.

Pins the guards: terminal/admin default OFF, only the OWNER turns them on (a
super admin may only turn things off), admin needs terminal, a revoke stops
queued work at delivery, a device reports only on its own commands, and the
browser permission really gates the bridge runtime.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.core import device_control as ctl  # noqa: E402
from neo.core import devices as dv          # noqa: E402

OWNER = "owner@example.com"
OTHER = "other@example.com"


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    dv.upsert_device("dev1", label="Mac mini", owner_email=OWNER)
    dv.upsert_device("dev2", label="Other box", owner_email=OTHER)


def _grant(dev="dev1", *perms):
    for p in perms:
        ctl.set_permission(dev, p, True, actor=OWNER, actor_is_owner=True, actor_is_super=False)


def test_defaults():
    assert ctl.permissions("dev1") == {"browser": True, "imessage": True,
                                       "terminal": False, "admin": False}


def test_only_owner_turns_shell_on():
    with pytest.raises(ctl.PermissionRefused):
        ctl.set_permission("dev1", "terminal", True, actor=OTHER,
                           actor_is_owner=False, actor_is_super=False)
    with pytest.raises(ctl.PermissionRefused):
        ctl.set_permission("dev1", "terminal", True, actor=OTHER,
                           actor_is_owner=False, actor_is_super=True)
    assert not ctl.allowed("dev1", "terminal")
    _grant("dev1", "terminal")
    # a super admin may turn it OFF
    ctl.set_permission("dev1", "terminal", False, actor=OTHER,
                       actor_is_owner=False, actor_is_super=True)
    assert not ctl.allowed("dev1", "terminal")


def test_unknown_permission_refused():
    with pytest.raises(ctl.PermissionRefused):
        _grant("dev1", "root")


def test_admin_requires_terminal():
    with pytest.raises(ctl.PermissionRefused):
        _grant("dev1", "admin")
    _grant("dev1", "terminal", "admin")
    assert ctl.allowed("dev1", "admin")
    ctl.set_permission("dev1", "terminal", False, actor=OWNER,
                       actor_is_owner=True, actor_is_super=False)
    assert ctl.permissions("dev1")["admin"] is False
    # turning terminal back on does NOT resurrect admin
    _grant("dev1", "terminal")
    assert ctl.permissions("dev1")["admin"] is False


def test_enqueue_guards():
    with pytest.raises(ctl.PermissionRefused, match="terminal is off"):
        ctl.enqueue("dev1", "ls", requested_by=OWNER, is_owner=True)
    _grant("dev1", "terminal")
    with pytest.raises(ctl.PermissionRefused, match="owner"):
        ctl.enqueue("dev1", "ls", requested_by=OTHER, is_owner=False)
    with pytest.raises(ctl.PermissionRefused, match="sudo"):
        ctl.enqueue("dev1", "sudo ls", requested_by=OWNER, is_owner=True, as_admin=True)
    with pytest.raises(ctl.PermissionRefused):
        ctl.enqueue("dev1", "   ", requested_by=OWNER, is_owner=True)
    row = ctl.enqueue("dev1", "ls", requested_by=OWNER, is_owner=True, timeout_secs=99999)
    assert row["status"] == "queued" and row["timeout_secs"] == ctl.MAX_TIMEOUT_SECS


def test_claim_once_and_report_lifecycle():
    _grant("dev1", "terminal")
    row = ctl.enqueue("dev1", "echo hi", requested_by=OWNER, is_owner=True, task_number=3741)
    assert ctl.claim("dev2") == []
    got = ctl.claim("dev1")
    assert [c["id"] for c in got] == [row["id"]]
    assert ctl.claim("dev1") == []            # exactly once
    # another device cannot write into this command
    assert ctl.report("dev2", row["id"], chunk="evil") is False
    assert ctl.report("dev1", row["id"], chunk="hi\n") is True
    assert ctl.report("dev1", row["id"], done=True, exit_code=0) is True
    final = ctl.get(row["id"])
    assert final["status"] == "done" and final["output"] == "hi\n" and final["exit_code"] == 0
    assert ctl.report("dev1", row["id"], chunk="late") is False


def test_revoke_before_delivery_refuses_queue():
    _grant("dev1", "terminal")
    row = ctl.enqueue("dev1", "ls", requested_by=OWNER, is_owner=True)
    ctl.set_permission("dev1", "terminal", False, actor=OWNER,
                       actor_is_owner=True, actor_is_super=False)
    assert ctl.claim("dev1") == []
    assert ctl.get(row["id"])["status"] == "refused"


def test_claim_rechecks_grant_even_without_set_permission(monkeypatch):
    """Belt and braces: claim() itself re-reads the grant."""
    _grant("dev1", "terminal")
    row = ctl.enqueue("dev1", "ls", requested_by=OWNER, is_owner=True)
    monkeypatch.setattr(ctl, "permissions", lambda d: {"terminal": False, "admin": False})
    assert ctl.claim("dev1") == []
    assert ctl.get(row["id"])["status"] == "refused"


def test_admin_command_refused_when_admin_revoked():
    _grant("dev1", "terminal", "admin")
    plain = ctl.enqueue("dev1", "ls", requested_by=OWNER, is_owner=True)
    root = ctl.enqueue("dev1", "sudo ls", requested_by=OWNER, is_owner=True, as_admin=True)
    ctl.set_permission("dev1", "admin", False, actor=OWNER,
                       actor_is_owner=True, actor_is_super=False)
    assert [c["id"] for c in ctl.claim("dev1")] == [plain["id"]]
    assert ctl.get(root["id"])["status"] == "refused"


def test_queue_expires(monkeypatch):
    _grant("dev1", "terminal")
    row = ctl.enqueue("dev1", "ls", requested_by=OWNER, is_owner=True)
    real = time.time
    monkeypatch.setattr(ctl.time, "time", lambda: real() + ctl.QUEUE_TTL_SECS + 5)
    assert ctl.claim("dev1") == []
    assert ctl.get(row["id"])["status"] == "expired"


def test_output_clipped_keeps_head_and_tail():
    _grant("dev1", "terminal")
    row = ctl.enqueue("dev1", "yes", requested_by=OWNER, is_owner=True)
    ctl.claim("dev1")
    ctl.report("dev1", row["id"], chunk="HEAD" + "x" * ctl.OUTPUT_CAP)
    ctl.report("dev1", row["id"], chunk="TAIL", done=True, exit_code=1)
    out = ctl.get(row["id"])
    assert out["status"] == "failed"
    assert out["output"].startswith("HEAD") and out["output"].endswith("TAIL")
    assert "output clipped" in out["output"]
    assert len(out["output"]) <= ctl.OUTPUT_CAP + 100


# --- state.db churn ----------------------------------------------

class _Spy:
    """Counts the SQL each device_control connection runs."""

    def __init__(self, monkeypatch):
        self.sql: list[str] = []
        self.commits = 0
        real = ctl._conn
        spy = self

        class Wrap:
            def __init__(self, c):
                self._c = c

            def execute(self, q, *a):
                spy.sql.append(" ".join(q.split()))
                return self._c.execute(q, *a)

            def commit(self):
                spy.commits += 1
                return self._c.commit()

            def __getattr__(self, n):
                return getattr(self._c, n)

        monkeypatch.setattr(ctl, "_conn", lambda: Wrap(real()))

    def writes(self):
        return [q for q in self.sql if q.split()[0].upper() in ("UPDATE", "INSERT", "DELETE")]


def test_idle_claim_is_a_read(monkeypatch):
    _grant("dev1", "terminal")
    monkeypatch.setattr(ctl, "_maybe_prune", lambda: None)
    spy = _Spy(monkeypatch)
    for _ in range(5):
        assert ctl.claim("dev1") == []
    assert spy.writes() == [] and spy.commits == 0


def test_claim_still_delivers_after_idle_polls(monkeypatch):
    _grant("dev1", "terminal")
    assert ctl.claim("dev1") == []
    row = ctl.enqueue("dev1", "ls", requested_by=OWNER, is_owner=True)
    assert [c["id"] for c in ctl.claim("dev1")] == [row["id"]]
    assert ctl.claim("dev1") == []


def test_schema_created_on_fresh_db_path(tmp_path, monkeypatch):
    calls = []
    real = ctl._ensure_schema
    monkeypatch.setattr(ctl, "_ensure_schema", lambda c: (calls.append(1), real(c)))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "fresh.db"))
    for _ in range(4):
        ctl.permissions("devX")
    assert calls == [1]


def test_get_does_not_reap_on_every_read(monkeypatch):
    _grant("dev1", "terminal")
    row = ctl.enqueue("dev1", "ls", requested_by=OWNER, is_owner=True)
    ctl.claim("dev1")
    ctl.get(row["id"])  # may reap once
    spy = _Spy(monkeypatch)
    for _ in range(10):
        assert ctl.get(row["id"])["status"] == "running"
        ctl.recent("dev1")
    assert spy.writes() == [] and spy.commits == 0


def test_reap_still_fails_a_silent_device(monkeypatch):
    _grant("dev1", "terminal")
    row = ctl.enqueue("dev1", "ls", requested_by=OWNER, is_owner=True, timeout_secs=5)
    ctl.claim("dev1")
    real = time.time
    monkeypatch.setattr(ctl.time, "time", lambda: real() + 5 + 121 + ctl.REAP_EVERY_SECS)
    got = ctl.get(row["id"])
    assert got["status"] == "failed" and got["error"] == "device stopped reporting"


def _old_report_output(prev: str, chunk: str) -> str:
    """The pre-4262 Python clip, kept here as the reference semantics."""
    out = prev + chunk
    if len(out.encode("utf-8", "replace")) > ctl.OUTPUT_CAP:
        half = ctl.OUTPUT_CAP // 2
        out = out[:half] + "\n… [output clipped] …\n" + out[-half:]
    return out


@pytest.mark.parametrize("chunks", [
    ["hello\n", "world\n"],
    ["HEAD" + "x" * 300_000, "y" * 300_000, "z" * 100, "TAIL"],
    ["é" * 200_000, "ü" * 100_000, "end"],           # multi-byte: byte cap, char slices
    ["a" * (512 * 1024), "", "b"],
])
def test_report_append_matches_old_semantics(monkeypatch, chunks):
    _grant("dev1", "terminal")
    row = ctl.enqueue("dev1", "yes", requested_by=OWNER, is_owner=True)
    ctl.claim("dev1")
    expect = ""
    for i, ch in enumerate(chunks):
        last = i == len(chunks) - 1
        assert ctl.report("dev1", row["id"], chunk=ch, done=last, exit_code=0 if last else None)
        expect = _old_report_output(expect, ch)
        assert ctl.get(row["id"])["output"] == expect
    got = ctl.get(row["id"])
    assert got["status"] == "done" and got["exit_code"] == 0 and got["finished_at"]


def test_report_does_not_read_output_back(monkeypatch):
    _grant("dev1", "terminal")
    row = ctl.enqueue("dev1", "yes", requested_by=OWNER, is_owner=True)
    ctl.claim("dev1")
    spy = _Spy(monkeypatch)
    ctl.report("dev1", row["id"], chunk="x" * 1000)
    assert not any(q.upper().startswith("SELECT OUTPUT") for q in spy.sql)


def test_report_refuses_finished_or_foreign(monkeypatch):
    _grant("dev1", "terminal")
    row = ctl.enqueue("dev1", "ls", requested_by=OWNER, is_owner=True)
    ctl.claim("dev1")
    assert ctl.report("dev2", row["id"], chunk="nope") is False
    assert ctl.report("dev1", row["id"], chunk="ok", done=True, exit_code=0)
    assert ctl.report("dev1", row["id"], chunk="late") is False
    assert ctl.get(row["id"])["output"] == "ok"
    assert ctl.report("dev1", "cmd_missing", chunk="x") is False


def _backdate(cid, secs):
    conn = ctl._conn()
    try:
        conn.execute("UPDATE device_commands SET created_at = created_at - ? WHERE id = ?",
                     (secs, cid))
        conn.commit()
    finally:
        conn.close()


def _finished(output, exit_code=0):
    row = ctl.enqueue("dev1", "echo", requested_by=OWNER, is_owner=True)
    ctl.claim("dev1")
    ctl.report("dev1", row["id"], chunk=output, done=True, exit_code=exit_code)
    return row["id"]


def test_prune_clears_old_finished_output_only(monkeypatch):
    monkeypatch.setattr(ctl, "_maybe_prune", lambda: None)
    _grant("dev1", "terminal")
    old_done = _finished("old-done")
    old_failed = _finished("old-failed", exit_code=1)
    old_running = ctl.enqueue("dev1", "sleep", requested_by=OWNER, is_owner=True)["id"]
    ctl.claim("dev1")
    ctl.report("dev1", old_running, chunk="still going")
    for cid in (old_done, old_failed, old_running):
        _backdate(cid, ctl.PRUNE_AGE_SECS + 60)
    young = _finished("young")
    assert ctl.prune_finished(pause=0) == 2
    assert ctl.get(old_done)["output"] == "" and ctl.get(old_done)["status"] == "done"
    assert ctl.get(old_failed)["output"] == ""
    assert ctl.get(old_running)["output"] == "still going"
    assert ctl.get(young)["output"] == "young"
    assert ctl.prune_finished(pause=0) == 0  # idempotent


def test_prune_is_bounded_per_pass(monkeypatch):
    monkeypatch.setattr(ctl, "_maybe_prune", lambda: None)
    _grant("dev1", "terminal")
    ids = [_finished(f"out{i}") for i in range(7)]
    for cid in ids:
        _backdate(cid, ctl.PRUNE_AGE_SECS + 60)
    assert ctl.prune_finished(batch=2, max_rows=5, pause=0) == 5
    assert ctl.prune_finished(batch=2, max_rows=5, pause=0) == 2
    assert all(ctl.get(c)["output"] == "" for c in ids)


def test_maybe_prune_runs_at_most_hourly(monkeypatch):
    runs = []
    monkeypatch.setattr(ctl, "prune_finished", lambda **k: runs.append(1) or 0)

    class T:
        def __init__(self, target, **k):
            self.t = target

        def start(self):
            self.t()

    monkeypatch.setattr(ctl.threading, "Thread", T)
    monkeypatch.setattr(ctl, "_LAST_PRUNE", {})
    for _ in range(5):
        ctl._maybe_prune()
    assert runs == [1]
    real = time.time
    monkeypatch.setattr(ctl.time, "time", lambda: real() + ctl.PRUNE_EVERY_SECS + 1)
    ctl._maybe_prune()
    assert runs == [1, 1]


def test_prune_thread_stays_on_the_db_that_triggered_it(tmp_path, monkeypatch):
    """The pass runs later, on a daemon thread. It must prune the DB current
    when it was TRIGGERED, never re-read the env and land on whatever DB is
    current by then (another tenant root, or the next test's DB)."""
    real_maybe_prune = ctl._maybe_prune
    monkeypatch.setattr(ctl, "_maybe_prune", lambda: None)   # quiet setup
    _grant("dev1", "terminal")
    cid = _finished("bulk")
    _backdate(cid, ctl.PRUNE_AGE_SECS + 60)
    deferred = []

    class T:
        def __init__(self, target, **k):
            self.t = target

        def start(self):
            deferred.append(self.t)

    monkeypatch.setattr(ctl.threading, "Thread", T)
    monkeypatch.setattr(ctl, "_LAST_PRUNE", {})
    monkeypatch.setattr(ctl, "_PRUNE_WM", {})
    monkeypatch.setattr(ctl.time, "sleep", lambda s: None)
    real_maybe_prune()
    assert len(deferred) == 1
    other = tmp_path / "other.db"
    monkeypatch.setenv("NEO_STATE_DB", str(other))
    deferred[0]()                                  # the thread runs now
    assert not other.exists()                      # never touched the new DB
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    assert ctl.get(cid)["output"] == ""            # pruned the trigger's DB


def test_browser_permission_gates_runtime(monkeypatch):
    monkeypatch.setattr(dv, "pick_device", lambda who: {
        "device_id": "dev1", "label": "Mac mini", "cdp_url": "ws://x",
        "owner_email": OWNER})
    assert dv.runtime_for(OWNER) is not None
    ctl.set_permission("dev1", "browser", False, actor=OWNER,
                       actor_is_owner=True, actor_is_super=False)
    assert dv.runtime_for(OWNER) is None


# --- routes -------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from neo.web.routes import browser_session as bs
    from neo.web.routes import devices as routes

    who = {"email": OWNER}
    monkeypatch.setattr(routes, "_user_from_session", lambda req: dict(who))
    monkeypatch.setattr(routes, "_is_super", lambda req, email: False)
    tokens = {"tok1": {"device_id": "dev1", "owner": OWNER, "label": "Mac mini"},
              "tok2": {"device_id": "dev2", "owner": OTHER, "label": "Other box"}}
    monkeypatch.setattr(bs, "_auth_device", lambda s: tokens.get(s))
    monkeypatch.setattr(routes, "POLL_HOLD_SECS", 0)
    app = FastAPI()
    routes.register_router(app)
    c = TestClient(app)
    c.who = who
    return c


def test_routes_end_to_end(client):
    r = client.post("/api/devices/dev1/commands", json={"command": "ls"})
    assert r.status_code == 403 and "terminal" in r.json()["error"]
    assert client.post("/api/devices/dev1/permissions",
                       json={"permission": "terminal", "enabled": True}).status_code == 200
    r = client.post("/api/devices/dev1/commands", json={"command": "ls", "task_number": 3741})
    assert r.status_code == 200
    cid = r.json()["command"]["id"]

    assert client.post("/api/desktop/commands/poll", json={"secret": "nope"}).status_code == 401
    r = client.post("/api/desktop/commands/poll", json={"secret": "tok2", "wait": False})
    assert r.json()["commands"] == []
    r = client.post("/api/desktop/commands/poll", json={"secret": "tok1", "wait": False})
    body = r.json()
    assert [c["id"] for c in body["commands"]] == [cid] and body["permissions"]["terminal"]

    assert client.post("/api/desktop/commands/report",
                       json={"secret": "tok2", "id": cid, "chunk": "x"}).json()["ok"] is False
    assert client.post("/api/desktop/commands/report",
                       json={"secret": "tok1", "id": cid, "chunk": "out",
                             "done": True, "exit_code": 0}).json()["ok"] is True
    got = client.get(f"/api/devices/dev1/commands/{cid}").json()["command"]
    assert got["status"] == "done" and got["output"] == "out"


def test_routes_non_owner_cannot_grant_or_run(client):
    client.who["email"] = OTHER
    dv.share_device("dev1", OTHER, shared_by=OWNER)
    r = client.post("/api/devices/dev1/permissions",
                    json={"permission": "terminal", "enabled": True})
    assert r.status_code == 403
    _grant("dev1", "terminal")
    assert client.post("/api/devices/dev1/commands", json={"command": "ls"}).status_code == 403
    assert client.get("/api/devices/dev1/commands").status_code == 403
