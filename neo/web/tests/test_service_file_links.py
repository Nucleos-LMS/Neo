"""The service reads and writes in folders a turn can change. A turn that puts
a link there must get neither a file only Neo can read nor a write outside.

Test links are made by the test's own account, which here plays the turn, so
``_neos`` (whose links count) is narrowed to root."""
from __future__ import annotations

import asyncio
import io
import os
from types import SimpleNamespace

import pytest

SECRET = "invented-secret-value"


@pytest.fixture()
def ws(tmp_path, monkeypatch):
    from neo.core import safe_files
    monkeypatch.setattr(safe_files, "_neos", lambda: {0}, raising=False)
    (tmp_path / "neo").mkdir()
    (tmp_path / "neo" / "settings").write_text(SECRET)
    w = tmp_path / "ws"
    (w / "attachments").mkdir(parents=True)
    for mod in ("api", "tasks"):
        m = __import__(f"neo.web.routes.{mod}", fromlist=["x"])
        monkeypatch.setattr(m, "_resolve_workspace", lambda task: w)
    return w


def _secret(ws):
    return ws.parent / "neo" / "settings"


def _body(resp, method="GET", headers=()):
    sent = []

    async def go():
        async def send(m):
            sent.append(m)
        async def receive():
            return {"type": "http.disconnect"}
        await resp({"type": "http", "asgi": {"spec_version": "2.4"}, "method": method, "headers": list(headers)}, receive, send)
    asyncio.run(go())
    return sent[0], b"".join(m.get("body", b"") for m in sent[1:])


# --- attachments --------------------------------------------------------------

def test_link_in_attachments_is_not_served(ws):
    from neo.web.routes import api
    (ws / "attachments" / "a.txt").symlink_to(_secret(ws))
    assert api._attachment_file({}, "a.txt") is None


def test_attachments_folder_as_a_link_is_not_served(ws):
    from neo.web.routes import api
    (ws / "attachments").rmdir()
    (ws / "attachments").symlink_to(_secret(ws).parent)
    assert api._attachment_file({}, "settings") is None


def test_second_name_of_a_neo_file_is_not_served(ws):
    from neo.web.routes import api
    os.link(_secret(ws), ws / "attachments" / "a.txt")
    assert api._attachment_file({}, "a.txt") is None


def test_swap_after_the_check_serves_the_checked_file(ws):
    from neo.web.routes import api
    f = ws / "attachments" / "a.txt"
    f.write_text("mine 0123456789")
    resp = api._attachment_file({}, "a.txt").response(media_type="text/plain")
    f.unlink()
    f.symlink_to(_secret(ws))
    start, body = _body(resp)
    assert start["status"] == 200 and body == b"mine 0123456789"
    start, body = _body(resp, headers=[(b"range", b"bytes=0-3")])
    assert start["status"] == 206 and body == b"mine"
    start, body = _body(resp, method="HEAD")
    assert dict(start["headers"])[b"content-length"] == b"15" and body == b""


def test_neos_own_link_to_another_disk_still_serves(ws, tmp_path, monkeypatch):
    from neo.core import safe_files
    from neo.web.routes import api
    (ws / "attachments" / "a.txt").write_text("x")
    other = tmp_path / "disk2"
    ws.rename(other)
    ws.symlink_to(other)
    assert api._attachment_file({}, "a.txt") is None
    monkeypatch.setattr(safe_files, "_neos", lambda: {0, os.geteuid()})
    assert api._attachment_file({}, "a.txt").name == "a.txt"


def test_upload_does_not_write_through_a_link(ws):
    from neo.web.routes import api
    up = SimpleNamespace(filename="settings", file=io.BytesIO(b"new"), size=3)
    (ws / "attachments").rmdir()
    (ws / "attachments").symlink_to(_secret(ws).parent)
    before = set(os.listdir(_secret(ws).parent))
    with pytest.raises(OSError):
        api._save_task_attachments({"task_number": 1}, [up])
    assert set(os.listdir(_secret(ws).parent)) == before


def test_upload_answers_with_the_real_path(ws):
    from neo.web.routes import api
    up = SimpleNamespace(filename="n.txt", file=io.BytesIO(b"new"), size=3)
    assert api._save_task_attachments({"task_number": 1}, [up]) == [
        str(ws / "attachments" / "n.txt")]
    assert (ws / "attachments" / "n.txt").read_text() == "new"


# --- pane download, Slack files, review pages ----------------------------------

def test_pane_download_does_not_write_through_a_link(ws):
    from neo.web import pane_download as pd
    (ws / "attachments" / ".a.txt.part").symlink_to(_secret(ws))
    out = pd.save(ws / "attachments", b"new", name="a.txt", mime="text/plain")
    assert out["path"] == str(ws / "attachments" / "a.txt")
    assert _secret(ws).read_text() == SECRET
    (ws / "attachments").rename(ws / "old")
    (ws / "attachments").symlink_to(_secret(ws).parent)
    with pytest.raises(OSError):
        pd.save(ws / "attachments", b"new", name="b.txt", mime="text/plain")
    assert not (_secret(ws).parent / "b.txt").exists()


def test_put_replaces_a_link_and_leaves_its_target(ws):
    from neo.core import safe_files
    (ws / "NOTES.md").symlink_to(_secret(ws))
    safe_files.put(ws, "NOTES.md", "notes")
    assert not (ws / "NOTES.md").is_symlink() and (ws / "NOTES.md").read_text() == "notes"
    assert _secret(ws).read_text() == SECRET
    for bad in ("../x", "", ".."):
        with pytest.raises(OSError):
            safe_files.put(ws, bad, "x")


# --- text the service puts into a prompt or on a card ---------------------------

def test_notes_link_does_not_reach_the_prompt(ws):
    from neo.web import session_worker
    (ws / "NOTES.md").symlink_to(_secret(ws))
    w = SimpleNamespace(_es=SimpleNamespace(_workspace_for=lambda t: ws))
    assert SECRET not in session_worker.SessionWorker._notes_block(w, {"task_number": 1})


def test_job_files_that_are_links_show_nothing(ws):
    from neo.core import job_liveness, task_workers
    log = ws / "log"
    log.symlink_to(_secret(ws))
    assert task_workers._tail_lines(log) == []
    assert task_workers._read_text(log, 100) == ""
    assert job_liveness._read(log) is None


def test_reply_link_does_not_copy_a_linked_file_in(ws):
    from neo.web import attachment_refs
    (ws / "attachments" / "a.png").symlink_to(_secret(ws))
    out = attachment_refs.resolve("![x](/api/tasks/7/attachments/a.png)", 7, ws)
    assert "missing" in out


def test_recorder_does_not_write_through_a_link(ws):
    from neo.domain.browser_recorder import BrowserRecorder
    r = BrowserRecorder(ws / "attachments", "r1")
    (ws / "attachments" / (r.manifest_name + ".tmp")).symlink_to(_secret(ws))
    r._write_manifest()
    assert _secret(ws).read_text() == SECRET
    assert (ws / "attachments" / r.manifest_name).is_file()


# --- files handed to an app -----------------------------------------------------

def test_app_gets_no_linked_file(ws, tmp_path):
    from neo.domain import app_runner
    from neo.web.routes import apps_run
    f = ws / "attachments" / "a.txt"
    f.write_text("mine")
    names = apps_run._approved_files({"task_number": 1}, ["a.txt"])
    assert names == [str(f)]
    f.unlink()
    f.symlink_to(_secret(ws))                     # after the check
    (tmp_path / "run").mkdir()
    with pytest.raises(FileNotFoundError):
        app_runner.stage_files(tmp_path / "run", names, "nobody-here")
    with pytest.raises(ValueError):
        apps_run._approved_files({"task_number": 1}, ["a.txt"])


def test_a_file_swapped_for_a_link_after_the_check_does_not_go_with_a_run(ws, monkeypatch):
    """The service reads the file for the question, so it looks again itself."""
    from neo.core import service_send as S
    from neo.web.routes import apps_run, broker, service_send
    f, held = ws / "attachments" / "a.txt", []
    f.write_text("mine")
    monkeypatch.setattr(apps_run, "_is_local", lambda request: True)
    monkeypatch.setattr(broker, "turn_principal", lambda *a: ({}, None))
    monkeypatch.setattr(service_send, "_caller", lambda request: S.Caller(None, "a@example.com", 1))
    monkeypatch.setattr(S, "hold", lambda caller, path, req, files: held.append(files) or {"status": "waiting"})

    async def body():
        return {"slug": "x", "task_number": 1, "files": ["a.txt"]}
    store = SimpleNamespace(get_task=lambda n: {"task_number": 1})
    req = SimpleNamespace(json=body, app=SimpleNamespace(state=SimpleNamespace(store=store)))
    assert asyncio.run(apps_run.internal_run(req))["ok"] and held[0][0]["data_b64"] == "bWluZQ=="
    real = apps_run._approved_files

    def then_swapped(*a):
        names = real(*a)
        f.unlink()
        f.symlink_to(_secret(ws))
        return names
    monkeypatch.setattr(apps_run, "_approved_files", then_swapped)
    r = asyncio.run(apps_run.internal_run(req))
    assert r.status_code == 400 and SECRET.encode() not in r.body and len(held) == 1


@pytest.mark.parametrize("user,task,ok", [
    ({"email": "a@example.com"}, 1, True),
    ({"email": "b@example.com"}, 1, False),
    ({"email": "a@example.com", "_turn_token": 1}, 1, True),
    ({"email": "a@example.com", "_turn_token": 2}, 1, False),
    ({"email": "a@example.com"}, 99, False),
])
def test_app_run_only_in_a_task_the_caller_can_open(ws, monkeypatch, user, task, ok):
    from neo.domain import org_apps
    from neo.web.routes import apps_run, tasks
    monkeypatch.setattr(tasks, "_scope_email", lambda r: r.session["user"]["email"])
    monkeypatch.setattr(org_apps, "record_stamp", lambda s: None)
    monkeypatch.setattr(apps_run, "_producer_for", lambda s: s)
    ran = []

    async def _run(*a, **k):
        ran.append(k["task_number"])
        return SimpleNamespace(ok=False, status="x", run_id="", result=None, cards=[], log=[],
                               error=None, denied_hosts=[], screenshot=None, run_dir="")
    monkeypatch.setattr(apps_run, "_run", _run)
    rows = {1: {"task_number": 1, "owner_email": "a@example.com"}}
    store = SimpleNamespace(get_task=rows.get, task_shared_with=lambda *a: False)

    async def js():
        return {"task_number": task}
    req = SimpleNamespace(session={"user": user}, json=js,
                          app=SimpleNamespace(state=SimpleNamespace(store=store)))
    asyncio.run(apps_run.api_run("s", req))
    assert bool(ran) is ok
