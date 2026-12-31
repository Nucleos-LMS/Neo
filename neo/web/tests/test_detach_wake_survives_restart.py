"""A detached job's wakes survive a restart of the web service.

A job finished 27 seconds before the service came back. Its one
wake attempt got "Connection refused", which was logged as "turn token refused
by the turn store", and nothing tried again: the thread never heard the job
was done. A launch in the same window lost both of its check-in reminders.

These run the REAL route on a REAL loopback port that refuses connections and
then comes back. Each wake must land exactly once; a real token refusal must
still be final at once.
"""
from __future__ import annotations

import importlib
import json
import socket
import sys
import threading
import time
from http.server import HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(ROOT / "tools"), str(Path(__file__).parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import detach  # noqa: E402
from neo.core import turn_principal as tp  # noqa: E402
from test_turn_store_reminders import HARP, _Handler, _store  # noqa: E402

ALL = ("pending", "done", "canceled", "paused")


class _Server(HTTPServer):
    allow_reuse_address = True


class Host:
    """The web service: one port, up or down, on one database."""

    def __init__(self):
        self.st, _, self.tn = _store()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/internal/turn/store"
        self.srv, self.calls, self.drop_after = None, [], None

    def up(self):
        host = self

        class H(_Handler):
            store = host.st

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                cmd = json.loads(raw)["cmd"]
                host.calls.append(cmd)
                import io
                self.rfile = io.BytesIO(raw)
                if host.drop_after == cmd:
                    # The request is served, the answer is lost (killed mid-reply).
                    host.drop_after = None
                    real, self.wfile = self.wfile, io.BytesIO()
                    super().do_POST()
                    self.wfile = real
                    self.close_connection = True
                    return
                super().do_POST()

        self.srv = _Server(("127.0.0.1", self.port), H)
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()

    def down(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None

    def rows(self, needle="", status=ALL):
        return [r for r in self.st.list_reminders(user_email=HARP, status=status, limit=200)
                if needle in r["text"]]


@pytest.fixture
def host(monkeypatch, tmp_path):
    h = Host()
    # A job's own process holds no session secret: the server is the verifier.
    monkeypatch.setattr(tp, "from_env", lambda *a, **k: None)
    import neo_turn_store
    importlib.reload(neo_turn_store)
    monkeypatch.setattr(detach, "_renew_turn_token", lambda env, job, *a, **k: (dict(env), None))
    monkeypatch.setattr(detach, "_mint_job_cred", lambda *a, **k: (None, "test"))
    monkeypatch.setattr(detach, "_revoke_job_cred", lambda *a, **k: None)
    monkeypatch.setattr(detach, "_run_with_auth", lambda jd, job, **k: 0)
    monkeypatch.setattr(detach, "ensure_cron", lambda: True)
    monkeypatch.setenv("NEO_DETACH_WAKE_POLL", "0.2")
    for k in ("NEO_DETACH_FAKE_WAKE", "ECHO_DETACH_FAKE_WAKE", "VULCAN_SESSION_SECRET",
              "ECHO_TURN_STORE_URL", "ECHO_TASK_NUMBER", "ECHO_TURN_TOKEN",
              "ECHO_DETACH_SPOOL", "ECHO_REQUESTER"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_DETACH_SPOOL", str(tmp_path / "spool"))
    monkeypatch.setenv("NEO_TURN_STORE_URL", h.url)
    monkeypatch.setenv("NEO_TURN_TOKEN", tp.mint(h.tn, HARP))
    monkeypatch.setenv("NEO_TASK_NUMBER", str(h.tn))
    monkeypatch.setenv("NEO_REQUESTER", HARP)
    yield h
    h.down()


def _launch(tmp_path, name="j"):
    out = detach.cmd_launch(name, ["/bin/true"], cwd=tmp_path, check_in_min=45)
    return Path(out["dir"]), out


def _mark_started(jd, pid):
    job = json.loads((jd / "job.json").read_text())
    job.update(state="running", started_at=int(time.time()), runner_pid=pid)
    detach._write_json(jd / "job.json", job)


def _until(cond, secs=15):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.03)
    return False


def _bg(fn, *a):
    t = threading.Thread(target=fn, args=a, daemon=True)
    t.start()
    return t


def test_a_job_that_finishes_while_the_service_is_down_wakes_its_thread_once(host, tmp_path):
    host.up()
    jd, out = _launch(tmp_path)
    assert out["check_in_reminder"] and out["start_check_reminder"]
    _mark_started(jd, detach.os.getpid())
    host.down()
    t0 = time.monotonic()
    t = _bg(detach.cmd_run, jd)
    assert _until((jd / "DONE").exists), "DONE must not wait for the service"
    assert (jd / "exit").read_text().strip() == "0"
    assert time.monotonic() - t0 < 5
    host.up()
    assert _until(lambda: host.rows("finished OK")), "the finish wake was lost"
    t.join(10)
    assert not t.is_alive()
    assert len(host.rows("finished OK")) == 1
    assert _until(lambda: [r["status"] for r in host.rows("Check-in on")] == ["canceled"])
    assert host.rows("has NOT started", "pending") == []
    rid = host.rows("finished OK")[0]["id"]
    assert _until(lambda: json.loads((jd / "job.json").read_text())
                  .get("done_reminder_id") == rid)


def test_a_launch_while_the_service_is_down_still_gets_its_check_in(host, tmp_path, monkeypatch):
    jd, out = _launch(tmp_path)
    assert out["check_in_reminder"] is None
    monkeypatch.setattr(detach, "_start", lambda d: _mark_started(d, detach.os.getpid()) or 1)
    detach.cmd_spool()                       # still down: the job starts anyway
    assert json.loads((jd / "job.json").read_text())["state"] == "running"
    host.up()
    for _ in range(3):                       # later ticks: booked once, not per tick
        detach.cmd_spool()
    due = host.rows("Check-in on", "pending")
    assert len(due) == 1
    assert abs(due[0]["next_at"] - (time.time() + 45 * 60)) < 30, "at its original time"


def _no_helper(monkeypatch):
    monkeypatch.setattr(detach, "_spawn_wakes", lambda jd: None)


def test_the_cron_tick_sends_the_wake_when_the_helper_is_gone(host, tmp_path, monkeypatch):
    _no_helper(monkeypatch)
    host.up()
    jd, _ = _launch(tmp_path)
    _mark_started(jd, detach.os.getpid())
    host.down()
    detach.cmd_run(jd)
    detach.cmd_spool()
    entries = lambda: list((tmp_path / "spool").glob("*.json"))  # noqa: E731
    assert len(entries()) == 1, "the entry stays while a wake is owed"
    assert detach._status_one(jd)["wakes_owed"] == ["done"]
    host.up()
    detach.cmd_spool()
    detach.cmd_spool()
    assert len(host.rows("finished OK")) == 1
    assert host.rows("Check-in on", "pending") == []
    assert entries() == [] and "wakes_owed" not in detach._status_one(jd)


def test_a_wake_that_landed_but_lost_its_answer_is_not_sent_twice(host, tmp_path, monkeypatch):
    """Killed between the insert and the reply, and the first copy has already
    FIRED by the time of the retry: the pending-only dedupe cannot see it."""
    _no_helper(monkeypatch)
    host.up()
    jd, _ = _launch(tmp_path)
    _mark_started(jd, detach.os.getpid())
    host.drop_after = "create_reminder"
    detach.cmd_run(jd)
    first = host.rows("finished OK")
    assert len(first) == 1 and detach._owed(jd) == ["done"]
    host.st.complete_reminder(first[0]["id"], fired_at=int(time.time()))
    detach.cmd_spool()
    assert [r["id"] for r in host.rows("finished OK")] == [first[0]["id"]]
    assert detach._owed(jd) == []
    assert host.rows("Check-in on", "pending") == []


def test_a_launch_whose_check_in_answer_was_lost_leaves_no_stray_check_in(host, tmp_path, monkeypatch):
    _no_helper(monkeypatch)
    host.up()
    host.drop_after = "create_reminder"
    jd, out = _launch(tmp_path)
    assert out["check_in_reminder"] is None and "checkin" in out["reminders_pending"]
    _mark_started(jd, detach.os.getpid())
    detach.cmd_run(jd)
    assert len(host.rows("finished OK")) == 1
    assert [r["status"] for r in host.rows("Check-in on")] == ["canceled"]
    assert host.rows("has NOT started", "pending") == []


def test_a_refused_token_is_final_at_once(host, tmp_path, monkeypatch):
    _no_helper(monkeypatch)
    monkeypatch.setenv("NEO_TURN_TOKEN", "v1.not.atoken")
    host.up()
    jd, out = _launch(tmp_path)
    assert host.calls == ["whoami", "whoami"], "one try per wake"
    assert detach._owed(jd) == [] and "reminders_pending" not in out
    errs = json.loads((jd / "job.json").read_text())["wake_errors"]
    assert len(errs) == 2 and all("turn_token_invalid" in e for e in errs)
    assert host.rows() == []


def test_a_token_refused_after_the_outage_is_final_too(host, tmp_path, monkeypatch):
    _no_helper(monkeypatch)
    monkeypatch.setenv("NEO_TURN_TOKEN", "v1.not.atoken")
    jd, _ = _launch(tmp_path)
    assert detach._owed(jd) == ["checkin", "startcheck"]
    host.up()
    detach._flush_later(jd)
    assert detach._owed(jd) == [] and host.rows() == []
    assert any("turn_token_invalid" in e for e in detach._status_one(jd)["wake_errors"])


def test_retrying_is_bounded_and_says_so_once(host, tmp_path, monkeypatch):
    _no_helper(monkeypatch)
    jd, _ = _launch(tmp_path)
    real = detach._now
    monkeypatch.setattr(detach, "_now", lambda: real() + detach.WAKE_RETRY_SECS + 5)
    detach._flush_later(jd)
    assert detach._owed(jd), "one try after a long power-off is not enough to give up"
    for _ in range(3 * detach.WAKE_MIN_TRIES):
        detach._flush_later(jd)
    monkeypatch.setattr(detach, "_now", lambda: real() + 3 * detach.WAKE_RETRY_SECS)
    for _ in range(3 * detach.WAKE_MIN_TRIES):
        detach._flush_later(jd)
    errs = detach._status_one(jd)["wake_errors"]
    assert detach._owed(jd) == [] and len(errs) == 2
    assert all("gave up" in e and "Connection refused" in e for e in errs)


def test_rearm_during_an_outage_leaves_exactly_one_check_in(host, tmp_path, monkeypatch):
    _no_helper(monkeypatch)
    host.up()
    jd, out = _launch(tmp_path)
    _mark_started(jd, detach.os.getpid())
    host.down()
    assert detach.cmd_rearm("j", tmp_path, 60)["check_in_reminder"] is None
    detach.cmd_rearm("j", tmp_path, 60)
    host.up()
    detach.cmd_spool()
    due = host.rows("Check-in on", "pending")
    assert len(due) == 1 and due[0]["id"] != out["check_in_reminder"]


def test_a_runner_killed_after_queueing_its_wake_is_not_reported_as_died(host, tmp_path, monkeypatch):
    _no_helper(monkeypatch)
    jd, _ = _launch(tmp_path)
    _mark_started(jd, 2 ** 22 + 1)
    with detach._edit_wakes(jd) as w:
        detach._owe_wake(w, "done", detach._done_text("j", jd, 0), 30)
    host.up()
    detach.cmd_spool()
    assert (jd / "DONE").exists()
    assert len(host.rows("Detached job 'j'")) == 1 and host.rows("finished OK")


def test_a_relaunch_under_the_same_name_keeps_the_old_wake(host, tmp_path, monkeypatch):
    _no_helper(monkeypatch)
    jd, _ = _launch(tmp_path)
    _mark_started(jd, detach.os.getpid())
    detach.cmd_run(jd)
    monkeypatch.setattr(detach, "_start", lambda d: _mark_started(d, detach.os.getpid()) or 1)
    time.sleep(1.1)  # a spool entry is named by second and pid; a real relaunch has its own
    _launch(tmp_path)
    host.up()
    detach.cmd_spool()
    done = host.rows("finished OK")
    old = [d for d in jd.parent.iterdir() if d.name.startswith("j.")]
    assert len(done) == 1 and len(old) == 1
    assert f"{old[0]}/log" in done[0]["text"], "it names the job it is about"
    assert not (jd / "DONE").exists()


def test_a_500_is_an_outage_and_a_403_is_a_refusal(monkeypatch):
    import io
    import urllib.error
    import neo_turn_store as nts

    def answer(code):
        def urlopen(req, timeout):
            raise urllib.error.HTTPError(req.full_url, code, "x", {},
                                         io.BytesIO(b'{"ok": false, "error": "e"}'))
        return urlopen
    s = nts.RemoteTurnStore("http://127.0.0.1:1/x", "t")
    monkeypatch.setattr("urllib.request.urlopen", answer(503))
    with pytest.raises(nts.TurnStoreUnreachable) as e:
        s.whoami()
    assert e.value.maybe_sent
    monkeypatch.setattr("urllib.request.urlopen", answer(403))
    with pytest.raises(PermissionError) as e:
        s.whoami()
    assert not isinstance(e.value, nts.TurnStoreUnreachable)
