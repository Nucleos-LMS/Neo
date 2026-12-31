"""A finished job's credential is revoked even when the web service was down.

The service was restarting as the job ended.
The revoke of its credential was tried once, got "host unreachable", and was
dropped, so the credential stayed valid until it expired.

These run detach's own loopback client against a stand-in service on a real
port that refuses connections and then comes back. Every value is invented.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(ROOT / "tools"), str(Path(__file__).parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import detach  # noqa: E402
from test_job_credential import HARP, _client, _job, _mint, app  # noqa: E402,F401

TOKEN = "j1.invented-job-token-"


class _Server(HTTPServer):
    allow_reuse_address = True


class Service:
    """The web service: mints, and revokes each credential once."""

    def __init__(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.srv, self.n, self.expires_at = None, 0, int(time.time()) + 8 * 3600
        self.tries, self.revoked, self.answer = [], [], None

    def up(self):
        me = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                code, out = me.serve(self.path, self.headers.get("X-Neo-Job-Token"))
                raw = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.srv = _Server(("127.0.0.1", self.port), H)
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()

    def serve(self, path, tok):
        if path == detach.MINT_PATH:
            self.n += 1
            return 200, {"ok": True, "token": f"{TOKEN}{self.n}", "jti": f"{self.n:024x}",
                         "expires_at": self.expires_at}
        assert path == detach.REVOKE_PATH
        self.tries.append(tok)
        if self.answer:
            return self.answer
        if tok in self.revoked:
            return 403, {"ok": False, "error": "job_token_required"}
        self.revoked.append(tok)
        return 200, {"ok": True}

    def down(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None


@pytest.fixture
def svc(monkeypatch, tmp_path):
    s = Service()
    monkeypatch.setattr(detach, "_run_with_auth", lambda jd, job, **k: 0)
    monkeypatch.setattr(detach, "ensure_cron", lambda: True)
    for k in ("ECHO_DETACH_FAKE_WAKE", "ECHO_DETACH_SPOOL", "ECHO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_DETACH_FAKE_WAKE", str(tmp_path / "wakes.log"))
    monkeypatch.setenv("NEO_DETACH_WAKE_POLL", "0.2")
    monkeypatch.setenv("NEO_DETACH_SPOOL", str(tmp_path / "spool"))
    monkeypatch.setenv("NEO_TURN_TOKEN", "invented-turn-token")
    monkeypatch.setenv("NEO_TASK_NUMBER", "3695")
    monkeypatch.setenv("VULCAN_PORT", str(s.port))
    s.up()
    yield s
    s.down()


@pytest.fixture
def no_helper(monkeypatch):
    monkeypatch.setattr(detach, "_spawn_wakes", lambda jd: None)


def _launch(tmp_path, name="j", pid=None):
    out = detach.cmd_launch(name, ["/bin/true"], cwd=tmp_path, check_in_min=45)
    assert out["vault"] is True
    jd = Path(out["dir"])
    job = _jobfile(jd)
    job.update(state="running", started_at=int(time.time()), runner_pid=pid or os.getpid())
    detach._write_json(jd / "job.json", job)
    (jd / "pid").write_text(str(pid or os.getpid()))
    return jd


def _jobfile(jd):
    return json.loads((jd / "job.json").read_text())


def _until(cond, secs=15):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.03)
    return False


def _holders(jd):
    """The job files that contain a job credential."""
    return sorted(p.name for p in jd.rglob("*") if p.is_file()
                  and TOKEN in p.read_text(errors="replace"))


def _entries(tmp_path):
    return list((tmp_path / "spool").glob("*.json"))


# ------------------------------------------------------------ the outage

def test_a_revoke_missed_while_the_service_is_down_lands_once(svc, tmp_path):
    """The whole path, with the real helper process."""
    jd = _launch(tmp_path)
    svc.down()
    detach.cmd_run(jd)
    assert (jd / "DONE").exists() and not _jobfile(jd)["job_cred"].get("revoked_at")
    svc.up()
    assert _until(lambda: svc.revoked), "the revoke was never tried again"
    assert _until(lambda: _jobfile(jd)["job_cred"].get("revoked_at"))
    assert "revoke_error" not in _jobfile(jd)["job_cred"]
    for _ in range(2):
        detach.cmd_spool()
    assert svc.revoked == svc.tries == [f"{TOKEN}1"]
    assert _holders(jd) == []


def test_the_cron_tick_revokes_when_the_helper_is_gone(svc, tmp_path, no_helper):
    jd = _launch(tmp_path)
    svc.down()
    detach.cmd_run(jd)
    detach.cmd_spool()
    assert len(_entries(tmp_path)) == 1, "the entry stays while a revoke is due"
    svc.up()
    detach.cmd_spool()
    assert _jobfile(jd)["job_cred"].get("revoked_at")
    detach.cmd_spool()
    assert svc.tries == [f"{TOKEN}1"] and _entries(tmp_path) == []


def test_superseded_credentials_are_retried_too(svc, tmp_path, no_helper):
    jd = _launch(tmp_path)
    detach.cmd_rearm("j", tmp_path, 60)
    detach.cmd_rearm("j", tmp_path, 60)
    detach.cmd_spool()
    assert svc.tries == [], "a running job keeps the credential it holds"
    svc.down()
    detach.cmd_run(jd)
    detach.cmd_spool()
    svc.up()
    detach.cmd_spool()
    detach.cmd_spool()
    assert sorted(svc.tries) == sorted(svc.revoked) == [f"{TOKEN}{n}" for n in (1, 2, 3)]
    job = _jobfile(jd)
    assert job["job_cred"]["revoked_at"] and job["job_cred_prior_revoked"] == 2
    assert [c["jti"] for c in job["job_creds_prior"]] == [f"{n:024x}" for n in (1, 2)]
    assert all(c["revoked_at"] for c in job["job_creds_prior"])
    assert not (jd / detach.PRIOR_CREDS_FILE).exists() and _holders(jd) == []


def test_a_job_whose_runner_vanished_is_covered(svc, tmp_path, no_helper):
    jd = _launch(tmp_path)
    detach.cmd_rearm("j", tmp_path, 60)
    job = _jobfile(jd)
    job["runner_pid"] = 2 ** 22 + 1
    detach._write_json(jd / "job.json", job)
    svc.down()
    detach.cmd_spool()
    assert (jd / "DONE").exists() and _jobfile(jd)["state"] == "died"
    svc.up()
    detach.cmd_spool()
    assert sorted(svc.revoked) == [f"{TOKEN}1", f"{TOKEN}2"]
    assert _jobfile(jd)["job_cred"]["revoked_at"] and _holders(jd) == []


def test_a_rearm_before_the_start_retries_the_old_credential(svc, tmp_path, no_helper,
                                                            monkeypatch):
    jd = _launch(tmp_path, pid=2 ** 22 + 1)
    real = detach._loopback_post
    monkeypatch.setattr(detach, "_loopback_post", lambda path, *a, **k: (
        (0, {}) if path == detach.REVOKE_PATH else real(path, *a, **k)))
    detach.cmd_rearm("j", tmp_path, 60)
    monkeypatch.setattr(detach, "_loopback_post", real)
    job = _jobfile(jd)
    job["runner_pid"] = os.getpid()     # it has started since
    detach._write_json(jd / "job.json", job)
    detach.cmd_spool()
    assert svc.revoked == [f"{TOKEN}1"], "only the replaced one"
    assert not _jobfile(jd)["job_cred"].get("revoked_at")
    assert detach._read_env(jd)["NEO_JOB_TOKEN"] == f"{TOKEN}2"


def test_a_relaunch_under_the_same_name_still_revokes_the_old(svc, tmp_path, no_helper,
                                                             monkeypatch):
    jd = _launch(tmp_path)
    svc.down()
    detach.cmd_run(jd)
    monkeypatch.setattr(detach, "_owed", lambda jd: [])   # no wake left to carry it
    time.sleep(1.1)   # spool entries are named by second and pid
    svc.up()
    jd2 = _launch(tmp_path)
    detach.cmd_spool()
    assert svc.revoked == [f"{TOKEN}1"]
    assert not _jobfile(jd2)["job_cred"].get("revoked_at")
    old, = [d for d in jd.parent.iterdir() if d.name.startswith("j.")]
    assert _jobfile(old)["job_cred"]["revoked_at"] and _holders(old) == []


# ------------------------------------------------------------- the ends

@pytest.mark.parametrize("code,out", [(403, {"error": "job_token_required"}), (401, {}),
                                      (404, {})])
def test_a_refusal_is_final(svc, tmp_path, no_helper, code, out):
    jd = _launch(tmp_path)
    svc.answer = (code, out)
    detach.cmd_run(jd)
    svc.answer = None
    for _ in range(3):
        detach.cmd_spool()
    assert svc.tries == [f"{TOKEN}1"]
    cred = _jobfile(jd)["job_cred"]
    assert "revoked_at" not in cred and (out.get("error") or f"HTTP {code}") in cred["revoke_error"]
    assert _holders(jd) == [] and _entries(tmp_path) == []


@pytest.mark.parametrize("code", [500, 503, 429])
def test_a_server_error_is_tried_again(svc, tmp_path, no_helper, code):
    jd = _launch(tmp_path)
    svc.answer = (code, {})
    detach.cmd_run(jd)
    assert detach._revokes_due(jd) == 1
    svc.answer = None
    detach.cmd_spool()
    assert svc.revoked == [f"{TOKEN}1"] and _jobfile(jd)["job_cred"]["revoked_at"]


def test_retrying_stops_when_the_credential_has_expired(svc, tmp_path, no_helper, monkeypatch):
    jd = _launch(tmp_path)
    svc.down()
    detach.cmd_run(jd)
    real = detach._now
    monkeypatch.setattr(detach, "_now", lambda: real() + 7 * 3600)
    detach.cmd_spool()
    assert detach._revokes_due(jd) == 1, "still valid, so still due"
    monkeypatch.setattr(detach, "_now", lambda: real() + 8 * 3600 + 5)
    svc.up()
    detach.cmd_spool()
    assert svc.tries == []
    assert "expired" in _jobfile(jd)["job_cred"]["revoke_error"]
    assert _holders(jd) == [] and _entries(tmp_path) == []


def test_the_helper_outlives_the_wake_window_and_then_ends(svc, tmp_path, no_helper, monkeypatch):
    """No cron on this box: the helper is the only one left to retry."""
    jd = _launch(tmp_path)
    svc.down()
    detach.cmd_run(jd)
    monkeypatch.setattr(detach, "WAKE_RETRY_SECS", 0)
    t = threading.Thread(target=detach.cmd_wakes, args=(jd,), daemon=True)
    t.start()
    time.sleep(1)
    assert t.is_alive()
    svc.up()
    t.join(10)
    assert not t.is_alive() and svc.tries == [f"{TOKEN}1"]


def test_a_prior_entry_from_an_older_release_is_still_bounded(svc, tmp_path, no_helper,
                                                             monkeypatch):
    jd = _launch(tmp_path)
    detach._write_json(jd / detach.PRIOR_CREDS_FILE, [{"token": f"{TOKEN}old", "jti": "0" * 24}],
                       mode=0o600)   # no expiry was kept
    svc.down()
    detach.cmd_run(jd)
    assert detach._revokes_due(jd) == 2
    real = detach._now
    monkeypatch.setattr(detach, "_now", lambda: real() + detach.CRED_MAX_SECS + 5)
    detach.cmd_spool()
    assert detach._revokes_due(jd) == 0 and _holders(jd) == []


# ------------------------------------------------------ never in the way

def test_exit_and_done_never_wait_for_the_revoke(svc, tmp_path, no_helper, monkeypatch):
    jd = _launch(tmp_path)
    detach.cmd_rearm("j", tmp_path, 60)
    seen = []

    def hung(path, *a, **k):
        seen.append(((jd / "exit").exists(), (jd / "DONE").exists()))
        return 0, {}
    monkeypatch.setattr(detach, "_loopback_post", hung)
    detach.cmd_run(jd)
    assert seen == [(True, True)], "one try, after both files, and none for the rest"


def test_a_broken_revoke_queue_does_not_break_the_job(svc, tmp_path, no_helper):
    jd = _launch(tmp_path)
    (detach._sdir(jd) / (detach.PRIOR_CREDS_FILE + ".tmp")).mkdir()   # it cannot be written
    detach.cmd_run(jd)
    assert (jd / "DONE").exists() and _jobfile(jd)["state"] == "done"
    assert "finished OK" in (tmp_path / "wakes.log").read_text()
    assert svc.tries == [f"{TOKEN}1"], "nothing will retry it, so it is tried at once"
    assert _jobfile(jd)["job_cred"]["revoked_at"]


# --------------------------------------------------------- where it lives

def test_the_waiting_credential_is_only_in_one_private_file(svc, tmp_path, no_helper, capsys):
    old = os.umask(0)
    try:
        jd = _launch(tmp_path)
        detach.cmd_rearm("j", tmp_path, 60)
        svc.down()
        detach.cmd_run(jd)
        detach.cmd_spool()
        assert _holders(jd) == [], "nothing in the job folder"
        assert _holders(detach._sdir(jd)) == [detach.PRIOR_CREDS_FILE]
        p = detach._sdir(jd) / detach.PRIOR_CREDS_FILE
        assert p.stat().st_mode & 0o777 == 0o600
        p.chmod(0o644)          # what the web hand-off did to it before the fix
        detach.cmd_spool()
        assert p.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(old)
    st = detach.cmd_status("j", tmp_path)
    assert st[0]["revokes_due"] == 2
    assert TOKEN not in json.dumps(st) + (tmp_path / "wakes.log").read_text()
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err
    svc.up()
    detach.cmd_spool()
    assert "revokes_due" not in detach.cmd_status("j", tmp_path)[0]


def test_the_web_hand_off_leaves_the_waiting_credential_private(tmp_path):
    from neo.web.routes import tasks
    if not hasattr(tasks, "_is_job_secret"):
        pytest.skip("this tree lacks the hand-off fix (branch job-env)")
    d = tmp_path / detach.POOL_STORE / ".echo-jobs" / "j-0123456789abcdef"   # a pool account's
    d.mkdir(parents=True)
    p = d / detach.PRIOR_CREDS_FILE
    for f in (p, p.with_suffix(".json.tmp")):
        f.touch()
        assert tasks._handoff_mode(str(f), 0o644) == 0o600


def test_the_real_route_refuses_a_spent_credential_for_good(app, monkeypatch):  # noqa: F811
    """What detach counts as final is what the real service answers."""
    t = app.state._t["tasks"]
    with _client(app) as c:
        def post(path, body, headers, env=None, timeout=5.0):
            r = c.post(path, headers=headers, json=body)
            return r.status_code, r.json()
        tok = _mint(c, t[HARP], HARP)["token"]
        monkeypatch.setattr(detach, "_loopback_post", post)
        assert detach._revoke_job_cred(tok, {}) == ("revoked", None)
        assert detach._revoke_job_cred(tok, {})[0] == "refused"
