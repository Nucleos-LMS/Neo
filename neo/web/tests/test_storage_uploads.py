"""A file that does not fit makes Neo clean first; it is refused only when there
is still no room, and the refusal says what is free, what is needed and where to
change it. Through the real send route; the cleaner is real, the disk is faked."""
import threading
import time
from types import SimpleNamespace

import pytest

from neo.core import storage_clean as sc, storage_settings as ss
from neo.web.routes import api
from neo.web.tests.storage_box import (GB, MB, aged, box, lanes, left, old, save,  # noqa: F401
                                       store, thread)

pytest.importorskip("authlib")


@pytest.fixture
def client(box, store, monkeypatch):
    from fastapi.testclient import TestClient
    from neo.web.tests.test_api_chat import _FakeOAuth, _seed_task
    for k, v in {"VULCAN_ALLOWED_EMAILS": "alex@example.com", "GOOGLE_CLIENT_ID": "g",
                 "VULCAN_SESSION_SECRET": "test-secret-do-not-use-in-prod",
                 "GOOGLE_CLIENT_SECRET": "g"}.items():
        monkeypatch.setenv(k, v)
    import neo.web.app as app_mod
    import neo.web.routes.tasks as tasks_mod
    monkeypatch.setattr(tasks_mod, "_runner_module", lambda: SimpleNamespace(
        run=lambda **k: SimpleNamespace(final_text="ok", error=None)))
    monkeypatch.setattr(tasks_mod, "_COMPOSER_RUN_SYNC", True)
    app = app_mod.create_app()
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": "alex@example.com", "name": "Alex"})
    assert c.get("/auth/google/callback?code=x", follow_redirects=False).status_code == 302
    n = _seed_task(app.state.store)
    monkeypatch.setattr(api, "_resolve_workspace", lambda task: box.wss / "thread-9")

    def send(size=3 * MB):
        r = c.post(f"/api/tasks/{n}/messages", data={"body": "look", "force_new": "true"},
                   files={"files": ("clip.bin", b"x" * size, "video/mp4")},
                   headers={"accept": "application/json"})
        saved = [p.name for p in (box.wss / "thread-9").rglob("clip.bin")]
        rows = [m for m in app.state.store.list_vulcan_messages(n, since_id=0)
                if "clip.bin" in (m["body"] or "")]
        assert len(saved) == len(rows) == (r.status_code == 200)    # never half a send
        return r.status_code, r.json()
    return send


@pytest.fixture
def cleaner(box, store, aged, monkeypatch):
    """A real cleaning in a thread, on a disk that gets back what it deletes."""
    ws = thread(box, store, "1", 0)
    for n in "abc":
        lanes(ws, n, days=0)
        (ws / n / "node_modules/a/f").write_bytes(b"x" * 2 * MB)
    old(ws, 9)
    monkeypatch.setitem(ss.SHIPPED, "keep_free", "5 GB")     # the suite's default keeps none
    keep = ss.policy(fresh=True).keep_free(box.total)
    lead = SimpleNamespace(ws=ws, keep=keep, runs=[], hold=threading.Event(), threads=[])
    lead.hold.set()
    base = 3
    monkeypatch.setattr(ss, "disk", lambda path=None: (
        box.total, 0, box.free + (base - len(left(ws))) * 2 * MB))

    def spawn(mode, need=0):
        lead.runs.append((mode, need))

        def go():
            lead.hold.wait(20)
            sc.run(mode, need=need)
        t = threading.Thread(target=go)
        lead.threads.append(t)
        t.start()
    monkeypatch.setattr(sc, "spawn", spawn)
    yield lead
    lead.hold.set()
    for t in lead.threads:
        t.join(20)


def test_a_file_that_fits_cleans_nothing(box, client, cleaner):
    got = client()
    assert got[0] == 200, got
    assert cleaner.runs == [] and left(cleaner.ws) == {"a", "b", "c"}


def test_accepted_after_clearing_and_only_as_much_as_needed(box, client, cleaner):
    box.free = cleaner.keep                              # 3 MB short: two leftovers of 2 MB
    code, _ = client()
    assert code == 200
    assert [m for m, _n in cleaner.runs] == ["upload"] and cleaner.runs[0][1] >= 3 * MB
    assert len(left(cleaner.ws)) == 1


def test_refused_with_the_reason_and_not_cleaned_again_in_vain(box, client, cleaner):
    box.free = cleaner.keep - GB
    for _ in range(3):
        code, out = client()
        assert code == 507 and out["error"] == "server_low_on_space"
    free, keep = ss.gb(ss.disk()[2]), ss.gb(cleaner.keep)
    assert f"{free} is free" in out["detail"] and "this needs 3 MB" in out["detail"]
    assert f"{keep} always stays free" in out["detail"]
    assert "Settings > Storage" in out["detail"]
    assert len(cleaner.runs) == 1


def test_the_switch_off_refuses_and_cleans_nothing(box, store, client, cleaner):
    save(store, clean_for_uploads=False)
    box.free = cleaner.keep
    code, out = client()
    assert code == 507 and out["error"] == "server_low_on_space"
    assert cleaner.runs == [] and left(cleaner.ws) == {"a", "b", "c"}


def test_a_long_cleaning_answers_making_room_and_the_next_try_is_accepted(
        box, store, client, cleaner, monkeypatch):
    save(store, upload_wait_seconds=1)
    box.free = cleaner.keep
    cleaner.hold.clear()
    busy = [True]
    real = sc.running
    monkeypatch.setattr(sc, "running", lambda: bool(cleaner.runs and busy[0]) or real())
    t0 = time.monotonic()
    code, out = client()
    assert (code, out["error"]) == (507, "making_room") and time.monotonic() - t0 < 8
    assert "making room" in out["detail"]
    assert client()[1]["error"] == "making_room" and len(cleaner.runs) == 1   # one cleaning
    busy[0] = False
    cleaner.hold.set()
    cleaner.threads[0].join(20)
    assert client()[0] == 200 and len(cleaner.runs) == 1


def test_a_changed_setting_lets_the_same_file_in(box, store, client, cleaner):
    box.free = cleaner.keep - GB
    assert client()[0] == 507
    save(store, keep_free="1 GB")
    got = client()
    assert got[0] == 200, got


def test_an_unreadable_setting_deletes_nothing_and_still_keeps_the_floor(
        box, client, cleaner, monkeypatch):
    monkeypatch.setenv("NEO_STORAGE_BUDGET", "lots")
    ss.forget()
    box.free = cleaner.keep
    code, out = client()
    assert code == 507 and out["error"] == "server_low_on_space"
    assert cleaner.runs == [] and left(cleaner.ws) == {"a", "b", "c"}
