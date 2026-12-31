"""iMessage contact names.

Neo's iMessage store keyed every text by its raw handle ("+14155550123") and
had no names, so "what did Sam text me?" could not be answered. The owner's
Mac now reads its Contacts db (desktop/imessage_contacts.js) and posts
handle -> name pairs, ONLY for handles in chat.db, to
/api/desktop/imessage/contacts. These tests pin the server half: same device
auth as /inbound, owner-scoped rows, snapshot replace per device, names on
every read helper, and no names in the log. The JS half (normalization, the
6 h cadence, upload only chat.db handles) is desktop/test/
imessage_contacts.test.js, run below under this gate.
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("fastapi")

OWNER = "alex@example.com"
MEMBER = "member@example.com"
NODE = shutil.which("node")


@pytest.fixture
def store(monkeypatch, tmp_path):
    from neo.domain import imessages

    monkeypatch.setattr(imessages, "DB_PATH", tmp_path / "imessage.db")
    imessages.record_messages([
        {"guid": "g1", "chat_guid": "c-sam", "chat_identifier": "+14155550123",
         "handle": "+14155550123", "text": "umbrella is in the drawer", "ts": 100},
        {"guid": "g2", "chat_guid": "c-alex", "chat_identifier": "Alex@Example.com",
         "handle": "Alex@Example.com", "text": "lunch?", "ts": 200},
        {"guid": "g3", "chat_guid": "c-anon", "chat_identifier": "+12125550199",
         "handle": "+12125550199", "text": "who dis", "ts": 300},
    ])
    return imessages


@pytest.fixture
def im(monkeypatch, store):
    import neo.core.device_control as device_control
    import neo.web.org_settings as org_settings
    import neo.web.routes.browser_session as bs
    import neo.web.routes.imessage as im_mod

    devices = {
        "owner-air": {"device_id": "d-air", "owner": OWNER.upper()},
        "owner-mini": {"device_id": "d-mini", "owner": OWNER},
        "member-token": {"device_id": "d-member", "owner": MEMBER},
    }
    monkeypatch.setattr(bs, "_auth_device", lambda s: devices.get(s))
    monkeypatch.setattr(org_settings, "primary_user_email", lambda **k: OWNER)
    monkeypatch.setattr(device_control, "allowed", lambda dev, cap: dev != "d-off")
    return im_mod


def _post(im, secret, contacts, full=True):
    return im._contacts_sync({"secret": secret, "full": full, "contacts": contacts})


def test_owner_device_upserts_and_reads_carry_names(im, store):
    r = _post(im, "owner-air", [
        {"handle": "+14155550123", "name": "Sam Lee"},
        {"handle": "alex@example.com", "name": "Alex Rivera"},
    ])
    assert r.status_code == 200
    rows = {m["guid"]: m["contact_name"] for m in store.recent_messages()}
    assert rows == {"g1": "Sam Lee", "g2": "Alex Rivera", "g3": None}, \
        "email handles join case-insensitively; unnamed handles are None"
    chats = {c["chat_guid"]: c["contact_name"] for c in store.list_chats()}
    assert chats["c-sam"] == "Sam Lee" and chats["c-anon"] is None
    assert store.contact_name("+14155550123", owner=OWNER) == "Sam Lee"
    with sqlite_rows(store) as rows:
        assert {r["owner"] for r in rows} == {OWNER}, "owner stored lowercased"


def test_search_finds_texts_by_contact_name(im, store):
    _post(im, "owner-air", [{"handle": "+14155550123", "name": "Sam Lee"}])
    hits = store.search_messages("sam")
    assert [h["guid"] for h in hits] == ["g1"]
    assert hits[0]["contact_name"] == "Sam Lee"
    # Owner-scoped reads: another owner's names neither match nor show.
    assert store.search_messages("sam", owner=MEMBER) == []
    assert store.recent_messages(chat_guid="c-sam", owner=MEMBER)[0]["contact_name"] is None


def test_unauthorized_devices_are_refused(im, store):
    for secret in ("member-token", "nope", ""):
        r = _post(im, secret, [{"handle": "+14155550123", "name": "Evil"}])
        assert r.status_code == 401
    assert store.contact_name("+14155550123") is None
    assert im._contacts_sync(["not", "a", "dict"]).status_code == 401


def test_bad_payload_is_400(im):
    r = im._contacts_sync({"secret": "owner-air", "contacts": "nope"})
    assert r.status_code == 400


def test_full_snapshot_replaces_only_that_devices_rows(im, store):
    _post(im, "owner-air", [{"handle": "+14155550123", "name": "Sam Lee"},
                            {"handle": "+12125550199", "name": "Old Contact"}])
    _post(im, "owner-mini", [{"handle": "alex@example.com", "name": "Alex Rivera"}])
    r = _post(im, "owner-air", [{"handle": "+14155550123", "name": "Samantha Lee"}])
    assert r.status_code == 200
    body = r.body.decode()
    assert '"removed":1' in body
    assert store.contact_name("+14155550123") == "Samantha Lee"
    assert store.contact_name("+12125550199") is None, "deleted contact dropped"
    assert store.contact_name("alex@example.com") == "Alex Rivera", \
        "the other Mac's rows are untouched"


def test_partial_update_does_not_delete(im, store):
    _post(im, "owner-air", [{"handle": "+14155550123", "name": "Sam Lee"}])
    _post(im, "owner-air", [{"handle": "+12125550199", "name": "New"}], full=False)
    assert store.contact_name("+14155550123") == "Sam Lee"


def test_junk_rows_are_skipped(im, store):
    r = _post(im, "owner-air", [
        {"handle": "", "name": "x"}, {"handle": "+1", "name": "  "}, "junk", None,
        {"handle": "+14155550123", "name": "  Sam \n Lee "},
    ])
    assert '"upserted":1' in r.body.decode()
    assert store.contact_name("+14155550123") == "Sam Lee"


def test_names_never_reach_the_log(im, caplog):
    caplog.set_level(logging.DEBUG)
    _post(im, "owner-air", [{"handle": "+14155550123", "name": "Zebulon Quux"}])
    assert "Zebulon" not in caplog.text
    assert "+14155550123" not in caplog.text


def test_route_is_registered():
    src = (_REPO_ROOT / "neo/web/routes/imessage.py").read_text()
    assert '@router.post("/api/desktop/imessage/contacts")' in src
    assert "run_in_threadpool(_contacts_sync" in src, "SQLite stays off the loop"


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_desktop_contacts_node_suite():
    r = subprocess.run(
        [NODE, "--test", str(_REPO_ROOT / "desktop/test/imessage_contacts.test.js")],
        capture_output=True, text=True, timeout=120, cwd=str(_REPO_ROOT / "desktop"),
    )
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-4000:]
    m = re.search(r"# pass (\d+)", r.stdout)
    assert m and int(m.group(1)) >= 12
    assert "# fail 0" in r.stdout


def test_contacts_module_is_packaged():
    import json

    pkg = json.loads((_REPO_ROOT / "desktop/package.json").read_text())
    assert "imessage_contacts.js" in pkg["build"]["files"]


class sqlite_rows:
    def __init__(self, store):
        self.store = store

    def __enter__(self):
        self.conn = self.store._conn()
        return [dict(r) for r in self.conn.execute("SELECT * FROM contacts")]

    def __exit__(self, *a):
        self.conn.close()


# --- over HTTP: reachable with the device token alone, like /inbound ---------

from .test_api_chat import app, client, vulcan_env  # noqa: E402,F401  (fixtures)


def test_http_route_answers_device_auth_not_a_login_wall(client, monkeypatch, tmp_path):
    from neo.domain import imessages
    import neo.web.routes.browser_session as bs

    monkeypatch.setattr(imessages, "DB_PATH", tmp_path / "im-http.db")
    monkeypatch.setattr(bs, "_auth_device", lambda s: None)
    client.cookies.clear()
    r = client.post("/api/desktop/imessage/contacts",
                    json={"secret": "bad", "contacts": []})
    assert r.status_code == 401
    assert r.json() == {"ok": False, "error": "unauthorized"}
