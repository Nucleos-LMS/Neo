"""The password-mail job runs as root. Everything in the data folder belongs to the
service user, who can put a link, a pipe or a made-up database under any name there.
So root opens nothing in it but the enrollment it signs with: the spool and the
settings are read by a child of the service user, and no answer means no mail.

There is no second user in a test: root is a patched ``geteuid``, and the child runs
under this account after the account it was asked for has been checked.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from neo.core import neo_feed_client as fc
from neo.core import org_config as oc
from neo.core import password_reset as pr
from neo.core import safe_files, setup_mail as sm

ADMIN = "boss@example.net"
LINK = "https://neo.example.org/reset?token=" + "g" * 43
REAL_RUN = subprocess.run

_seen: list | None = None


def _hook(event, args):
    if _seen is not None and event in ("open", "sqlite3.connect", "os.listdir", "os.scandir", "os.remove"):
        _seen.append((event, os.fspath(args[0]) if isinstance(args[0], (str, bytes, os.PathLike)) else ""))


sys.addaudithook(_hook)


@pytest.fixture
def data(tmp_path, monkeypatch):
    d = tmp_path / "data"
    (d / pr.SPOOL_DIRNAME).mkdir(parents=True)
    (d / "feed-client").mkdir()
    (d / "feed-client" / "instance.json").write_text(json.dumps(
        {"instance_id": "i-1", "feed_url": "https://pub.test/feed"}))
    (d / "feed-client" / "instance.key").write_text("made up")
    monkeypatch.setenv("NEO_DATA", str(d))
    for k in ("NEO_STATE_DB", "NEO_SMTP_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(oc, "_configured_db", None)
    oc._cache.clear()
    oc.ensure_table(d / "state.db")
    return d


@pytest.fixture
def root(monkeypatch, data):
    """This process is "root"; the child of the service user really runs."""
    children = []

    def run(cmd, **kw):
        children.append((kw.pop("user", None), kw.pop("group", None), kw.pop("extra_groups", None), kw))
        return REAL_RUN(cmd, **kw)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(subprocess, "run", run)
    return children


@pytest.fixture
def relayed(monkeypatch):
    sent = []
    monkeypatch.setattr(pr, "send_relay", lambda *a, **k: sent.append(a))
    return sent


def _spool(data, name="1-a", **over):
    msg = {"to": ADMIN, "kind": "reset", "link": LINK, "at": int(time.time())} | over
    (data / pr.SPOOL_DIRNAME / f"{name}.json").write_text(json.dumps(msg))


def _root_touched(data, fn):
    """What fn() opened, listed or removed in the data folder, in THIS process."""
    global _seen
    _seen = []
    try:
        fn()
    finally:
        got, _seen = _seen, None
    return [(e, p) for e, p in got if str(data) in str(p)]


def test_root_opens_neither_the_database_nor_the_spool(data, root, relayed):
    _spool(data)
    touched = _root_touched(data, lambda: pr.drain_spool())
    assert [t for t in touched if "feed-client" not in t[1]] == []
    assert relayed == [(ADMIN, "reset", LINK)]
    assert list((data / pr.SPOOL_DIRNAME).iterdir()) == []
    st = data.stat()
    [(uid, gid, groups, kw)] = root
    assert (uid, gid, groups) == (st.st_uid, st.st_gid, [])
    assert kw["start_new_session"] and kw["stdin"] == subprocess.DEVNULL and kw["timeout"] < 120


def test_is_this_server_enrolled_does_not_open_the_database(data, root):
    said = []
    touched = _root_touched(data, lambda: said.append(sm.relay_enrolled()))
    assert said == [True]
    assert [t for t in touched if "state.db" in t[1]] == []


@pytest.mark.parametrize("db", ["garbage", "gone", "folder"])
def test_settings_that_cannot_be_read_send_nothing(data, root, relayed, db, capsys):
    p = data / "state.db"
    p.unlink()
    if db == "garbage":
        p.write_bytes(b"not a database, " * 400)
    if db == "folder":
        p.mkdir()
    _spool(data)
    assert pr.main(["drain"]) == 2
    assert relayed == []
    assert "sent=0" in capsys.readouterr().out


@pytest.mark.parametrize("how", ["exit", "words", "shape", "slow", "no_such_user"])
def test_no_proper_answer_sends_nothing(data, monkeypatch, relayed, how):
    def run(cmd, **kw):
        if how == "slow":
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        if how == "no_such_user":
            raise PermissionError(1, "no")
        good = {"sent": 0, "dropped": 0, "failed": 0,
                "relay": [{"to": ADMIN, "kind": "reset", "link": LINK, "at": int(time.time())}]}
        kw["stdout"].write({"exit": json.dumps(good), "words": "hello",
                            "shape": json.dumps(good | {"sent": "1"})}[how].encode())
        kw["stdout"].flush()
        return subprocess.CompletedProcess(cmd, 1 if how == "exit" else 0)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(subprocess, "run", run)
    assert pr.drain_spool() == {"sent": 0, "dropped": 0, "failed": 1}
    assert relayed == []


def test_what_comes_back_is_checked_again(data, monkeypatch, relayed):
    ok = {"to": ADMIN, "kind": "reset", "link": LINK, "at": int(time.time())}
    bad = [ok | {"link": "https://evil.example/x"}, ok | {"to": "a@x.test, b@x.test"}, ok | {"kind": "other"},
           ok | {"at": 5}, ok | {"at": True}, ok | {"link": [LINK]}, "text", None]

    def run(cmd, **kw):
        kw["stdout"].write(json.dumps({"sent": 0, "dropped": 0, "failed": 0,
                                       "relay": bad + [ok] * 60}).encode())
        kw["stdout"].flush()
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(subprocess, "run", run)
    out = pr.drain_spool()
    assert out["sent"] == len(relayed) == pr.SPOOL_MAX - len(bad)
    assert out["sent"] + out["dropped"] == len(bad) + 60


def test_a_data_folder_of_root_is_refused(data, monkeypatch, relayed):
    real = os.stat
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: (
        os.stat_result((0o40711, 1, 1, 1, 0, 0, 0, 0, 0, 0)) if str(p) == str(data) else real(p, *a, **k)))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("ran as root"))
    _spool(data)
    assert pr.drain_spool()["failed"] == 1 and relayed == []


def test_the_publisher_sends_as_the_service_user(data, monkeypatch):
    """The other half, in the child: root gets nothing to do."""
    oc.set("publisher_enabled", True, db=data / "state.db")
    oc._cache.clear()
    sent = []
    monkeypatch.setattr(pr, "deliver", lambda *a, **k: sent.append((a, k)) or "relay")
    _spool(data)
    assert pr.take_spool() == {"sent": 1, "dropped": 0, "failed": 0, "relay": []}
    assert sent == [((ADMIN, "reset", LINK), {"allow_spool": False})]


def test_root_reads_only_plain_small_files(tmp_path):
    real = tmp_path / "real"
    real.write_text("x" * 100)
    assert safe_files.plain_text(real) == "x" * 100
    link, pipe = tmp_path / "link", tmp_path / "pipe"
    link.symlink_to(real)
    os.mkfifo(pipe)
    for p in (link, pipe, tmp_path):
        with pytest.raises(OSError):
            safe_files.plain_text(p)
    with pytest.raises(OSError):
        safe_files.plain_text(real, 99)


def test_the_feed_address_must_be_a_web_address(data):
    (data / "feed-client" / "instance.json").write_text(json.dumps(
        {"instance_id": "i-1", "feed_url": "file:///etc"}))
    with pytest.raises(fc.FeedClientError):
        fc.FeedClient()._url("/api/x")
