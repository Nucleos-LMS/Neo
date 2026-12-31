"""A member's change request must be fileable from an ISOLATED turn.

A member asked Neo for a change to Neo itself. The guard told the
turn to run ``neo/core/self_improve.py file ...``, which opened state.db
directly. A non-super-admin turn runs as its own OS user and cannot read that
file, so both attempts died with ``sqlite3.OperationalError: unable to open
database file`` and nothing reached a super admin.

The fix: inside a turn the CLI posts to ``POST /api/change-requests`` over
loopback with the turn token, and the route files AS the token's requester
(never a requester named in the body) on the token's own task.
"""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import storage  # noqa: E402

MEMBER = "member@example.com"
OTHER = "other@example.com"
OWNER = "owner@example.com"


# --------------------------------------------------------------------------- #
# The CLI: inside a turn it never touches state.db
# --------------------------------------------------------------------------- #

def _no_db_env(monkeypatch, tmp_path):
    # Exactly the isolated turn's situation: the DB path is not openable.
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "nope" / "deeper" / "state.db"))
    (tmp_path / "nope").mkdir()
    (tmp_path / "nope").chmod(0o500)


def test_cli_inside_a_turn_files_over_the_api_not_the_db(monkeypatch, tmp_path, capsys):
    from neo.core import self_improve

    _no_db_env(monkeypatch, tmp_path)
    monkeypatch.setenv("NEO_TURN_TOKEN", "turn-token-for-test")
    seen = {}

    def fake(token, *, task, summary, details):
        seen.update(token=token, task=task, summary=summary, details=details)
        return {"request_id": "chg_test", "notified": []}

    monkeypatch.setattr(self_improve, "_file_via_api", fake)
    rc = self_improve._cli(["file", "--requester", MEMBER, "--task", "12",
                            "--summary", "Quieter warning", "--details", "why"])
    assert rc == 0
    assert seen == {"token": "turn-token-for-test", "task": 12,
                    "summary": "Quieter warning", "details": "why"}
    assert json.loads(capsys.readouterr().out)["request_id"] == "chg_test"


def test_cli_inside_a_turn_reports_an_api_refusal_as_json(monkeypatch, tmp_path, capsys):
    from neo.core import self_improve

    _no_db_env(monkeypatch, tmp_path)
    monkeypatch.setenv("NEO_TURN_TOKEN", "t")

    def boom(*a, **k):
        raise RuntimeError("change-request API refused: http_401 (unauthenticated)")

    monkeypatch.setattr(self_improve, "_file_via_api", boom)
    rc = self_improve._cli(["file", "--requester", MEMBER, "--summary", "x"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["ok"] is False and "http_401" in out["error"]


def test_legacy_token_name_also_routes_over_the_api(monkeypatch, tmp_path):
    from neo.core import self_improve

    _no_db_env(monkeypatch, tmp_path)
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    monkeypatch.setenv("ECHO_TURN_TOKEN", "legacy")
    monkeypatch.setattr(self_improve, "_file_via_api",
                        lambda token, **k: {"request_id": "chg_l", "notified": []})
    assert self_improve._cli(["file", "--requester", MEMBER, "--summary", "x"]) == 0


class _Capture(BaseHTTPRequestHandler):
    hits: list = []

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        _Capture.hits.append({"path": self.path,
                              "token": self.headers.get("X-Neo-Turn-Token"),
                              "body": json.loads(self.rfile.read(n) or b"{}")})
        out = json.dumps({"ok": True, "request_id": "chg_wire", "notified": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


def test_wire_call_uses_the_turn_store_origin_and_the_token_header(monkeypatch):
    """An isolated turn has VULCAN_PORT blanked but keeps NEO_TURN_STORE_URL."""
    from neo.core import self_improve

    srv = HTTPServer(("127.0.0.1", 0), _Capture)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        _Capture.hits = []
        monkeypatch.setenv("VULCAN_PORT", "")
        monkeypatch.delenv("ECHO_TURN_STORE_URL", raising=False)
        monkeypatch.setenv("NEO_TURN_STORE_URL",
                           f"http://127.0.0.1:{srv.server_port}/internal/turn/store")
        out = self_improve._file_via_api("tok", task=5, summary="s", details="d")
    finally:
        srv.shutdown()
    assert out["request_id"] == "chg_wire"
    hit = _Capture.hits[0]
    assert hit["path"] == "/api/change-requests"
    assert hit["token"] == "tok"
    assert hit["body"] == {"summary": "s", "details": "d", "task": 5}


def test_a_non_loopback_turn_store_url_is_never_used(monkeypatch):
    from neo.core import self_improve

    monkeypatch.delenv("ECHO_TURN_STORE_URL", raising=False)
    monkeypatch.setenv("NEO_TURN_STORE_URL", "http://attacker.example.com:9/x")
    monkeypatch.setenv("VULCAN_PORT", "8123")
    assert self_improve._api_base() == "http://127.0.0.1:8123"


# --------------------------------------------------------------------------- #
# The route: files as the CALLER on the token's own task
# --------------------------------------------------------------------------- #

class _Req:
    def __init__(self, store, user, body=None):
        self.session = {"user": user} if user else {}
        self._body = body or {}
        self.app = type("A", (), {"state": type("S", (), {"store": store})()})()

    async def json(self):
        return self._body


@pytest.fixture()
def store(tmp_path):
    st = storage.Store(tmp_path / "state.db")
    st.add_invited_user(email=MEMBER, role="member")
    st.add_invited_user(email=OTHER, role="member")
    return st


@pytest.fixture()
def quiet(monkeypatch):
    from neo.core import self_improve
    monkeypatch.setattr(self_improve, "super_admin_emails", lambda s: [OWNER])
    told = []
    monkeypatch.setattr("neo.core.notify_user.notify_change_request_filed",
                        lambda s, **kw: told.append(kw) or "web")
    return told


@pytest.mark.asyncio
async def test_route_files_as_the_token_requester_and_ignores_a_spoofed_one(store, quiet):
    from neo.web.routes import selfmod as mod
    from neo.web.turn_auth import INJECTED_MARK

    user = {"email": MEMBER, "role": "member", INJECTED_MARK: 41}
    got = await mod.cr_file(_Req(store, user, {
        "summary": "Quieter turn-failed warning", "details": "it is spurious",
        "requester": OTHER, "requester_id": OTHER, "task": 999}))
    assert got["ok"] is True
    row = store.get_change_request(got["request_id"])
    assert row["requester_id"] == MEMBER          # never the body's OTHER
    assert row["status"] == "filed"
    assert quiet and quiet[0]["to_email"] == OWNER and quiet[0]["requester"] == MEMBER
    # visible on the member's own list afterwards
    mod_list = await mod.cr_list(_Req(store, {"email": MEMBER}))
    assert [r["request_id"] for r in mod_list["requests"]] == [got["request_id"]]


@pytest.mark.asyncio
async def test_route_binds_a_turn_to_its_own_task(store, quiet, monkeypatch):
    from neo.core import self_improve
    from neo.web.routes import selfmod as mod
    from neo.web.turn_auth import INJECTED_MARK

    seen = {}
    real = self_improve.file_and_notify

    def spy(st, **kw):
        seen.update(kw)
        return real(st, **kw)

    monkeypatch.setattr(self_improve, "file_and_notify", spy)
    await mod.cr_file(_Req(store, {"email": MEMBER, INJECTED_MARK: 41},
                           {"summary": "s", "task": 999}))
    assert seen["task_number"] == 41


@pytest.mark.asyncio
async def test_route_refuses_unauthenticated_and_empty(store, quiet):
    from neo.web.routes import selfmod as mod

    assert (await mod.cr_file(_Req(store, None, {"summary": "s"}))).status_code == 401
    assert (await mod.cr_file(_Req(store, {"email": MEMBER}, {"summary": " "}))).status_code == 400


def test_filing_is_open_to_a_turn_but_building_stays_a_human_tap():
    from neo.web import turn_auth

    assert turn_auth.is_human_tap("POST", "/api/change-requests") is False
    assert turn_auth.is_human_tap("POST", "/api/change-requests/chg_x/build") is True


@pytest.mark.asyncio
async def test_a_turns_words_do_not_go_out_in_the_notice(store, quiet):
    """Nobody said yes to the text, and the notice is a mail to another person."""
    from neo.core import self_improve
    from neo.web.routes import selfmod as mod
    from neo.web.turn_auth import INJECTED_MARK

    def said(who, **mark):
        return _Req(store, {"email": who, **mark}, {"summary": "open https://example.org/ now"})
    got = await mod.cr_file(said(MEMBER, **{INJECTED_MARK: 0}))
    assert quiet.pop()["summary"] == self_improve.TURN_NOTICE
    assert "example.org" in store.get_change_request(got["request_id"])["summary"]
    await mod.cr_file(said(MEMBER))                          # the person's own words
    assert "example.org" in quiet.pop()["summary"]
    await mod.cr_file(said(OWNER, **{INJECTED_MARK: 41}))    # to the requester themselves
    assert "example.org" in quiet.pop()["summary"]


@pytest.mark.asyncio
async def test_a_turn_cannot_flood_the_super_admins(store, quiet):
    from neo.core import self_improve
    from neo.web.routes import selfmod as mod
    from neo.web.turn_auth import INJECTED_MARK
    most = self_improve.TURN_NOTICES_AN_HOUR
    for i in range(most + 3):
        got = await mod.cr_file(_Req(store, {"email": MEMBER, INJECTED_MARK: 41}, {"summary": f"s{i}"}))
        assert store.get_change_request(got["request_id"])["status"] == "filed"
    assert len(quiet) == most
    await mod.cr_file(_Req(store, {"email": OTHER, INJECTED_MARK: 42}, {"summary": "s"}))
    assert len(quiet) == most + 1
