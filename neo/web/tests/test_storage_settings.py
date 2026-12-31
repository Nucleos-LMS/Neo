"""Every storage setting, changed on the page, with the command, in the server
config and as the shipped default: each time the real behaviour changes."""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from neo.core import job_scratch, storage_clean as sc, storage_settings as ss
from neo.web.routes import api, org
from neo.web.tests.storage_box import (DAY, GB, MB, Usage, aged, box, lanes, left,  # noqa: F401
                                       old, raw_policy, save, store, thread)

REPO = Path(__file__).resolve().parents[3]


def cli(*argv):
    sys.path.insert(0, str(REPO / "tools"))
    import neo_storage
    return neo_storage.main(list(argv))


@pytest.fixture
def page(box, store, monkeypatch):
    app = FastAPI()
    app.include_router(org.router)
    app.state.store = store
    monkeypatch.setattr(org, "_require_super", lambda r: ({"email": "boss@example.com"}, None))
    return TestClient(app)


# ---- what each setting does -------------------------------------------------

def _cleaning(box, store, **base):
    """Which of three 2 MB leftovers (9, 8 and 7 days unused) an automatic run leaves."""
    ws = thread(box, store, "1", 0)
    for n in "abc":
        lanes(ws, n, days=0)
        (ws / n / "node_modules/a/f").write_bytes(b"x" * 2 * MB)
    for n, d in (("a", 9), ("b", 8), ("c", 7)):
        old(ws / n, d)
    out = sc.run("auto")
    return "".join(sorted(left(ws))), out


def leftovers(box, store, mp):
    return _cleaning(box, store)[0]


def leftovers_noatime(box, store, mp):
    real = os.statvfs
    mp.setattr(sc.os, "statvfs", lambda p: Usage(f_flag=os.ST_NOATIME | real(p).f_flag))
    return leftovers(box, store, mp)


def waits_minutes(box, store, mp):
    out = _cleaning(box, store)[1]
    return round((out["again_at"] - time.time()) / 60)


def job_folder(box, store, mp):
    """What happens to the folder of a job that ended five minutes ago."""
    jd = box.root / "jd"
    jd.mkdir()
    (jd / "DONE").write_text("1")
    os.utime(jd / "DONE", (time.time() - 300,) * 2)
    d = box.scratch / (job_scratch.PREFIX + "x")
    d.mkdir()
    ss.write_json(d / job_scratch.MARKER, {"job": str(jd), "pid": 0, "at": time.time() - 900})
    sc.run("auto")
    return d.exists()


def quiet_thread(box, store, mp):
    ws = thread(box, store, "1", 0)
    (ws / "work.bin").write_text("x")
    sc.run("daily", now=time.time() + 40 * DAY)
    return (ws / "work.bin").exists()


def free_floor(box, store, mp):
    box.free = 50 * GB
    return sc.fits(20 * GB), api._upload_free_floor(box.total) // GB


def upload(box, store, mp):
    """(started a cleaning, answer) for a file that does not fit."""
    box.free = 0
    mp.setattr(sc, "running", lambda: False)
    mp.setattr(api, "_CLEAN_START_S", 0.1)
    got = asyncio.run(api._make_room(5 * GB))
    return bool(box.started), got["error"]


def upload_waits(box, store, mp):
    """Seconds a request waits while the cleaning goes on."""
    box.free, clock = 0, [0.0]
    mp.setattr(sc, "running", lambda: True)
    mp.setattr(api.time, "monotonic", lambda: clock[0])

    async def sleep(s):
        clock[0] += s
    mp.setattr(api.asyncio, "sleep", sleep)
    mp.setattr(api.asyncio, "to_thread", lambda f, *a: _now(f, *a))
    coro = api._make_room(5 * GB)
    try:
        while True:
            coro.send(None)
    except StopIteration as e:
        assert e.value["error"] == "making_room"
    return clock[0]


async def _now(f, *a):
    return f(*a)


def warned(box, store, mp):
    from neo.core import notify_user
    sent = []
    store.upsert_user("boss@example.com", "b", "microsoft")
    store.set_user_role("boss@example.com", "super_admin")
    mp.setattr(notify_user, "persist_inapp", lambda s, **k: sent.append(k["body"]))
    sc.warn(ss.policy(fresh=True))              # the disk is half full here
    return len(sent)


# key, new value, what is measured, base values, before, after
CASES = [
    ("budget", "6 MB", leftovers, {}, "abc", ""),
    ("start_pct", 50, leftovers, {"budget": "10 MB", "target_pct": 25}, "abc", "c"),
    ("target_pct", 60, leftovers, {"budget": "7 MB"}, "c", "bc"),
    ("clean_over_budget", False, leftovers, {"budget": "2 MB"}, "", "abc"),
    ("unused_days", 8.5, leftovers, {"budget": "2 MB"}, "", "bc"),
    ("unused_days_blind", 1, leftovers_noatime, {"budget": "2 MB"}, "abc", ""),
    ("retry_minutes", 90, waits_minutes, {"budget": "2 MB", "unused_days": 99,
                                          "retry_minutes": 5}, 5, 90),
    ("clean_jobs", False, job_folder, {}, False, True),
    ("job_delay_minutes", 10, job_folder, {}, False, True),
    ("clean_idle", False, quiet_thread, {}, False, True),
    ("idle_days", 50, quiet_thread, {}, False, True),
    ("keep_free", "15 GB", free_floor, {"keep_free": "40 GB"}, (False, 40), (True, 15)),
    ("clean_for_uploads", False, upload, {"keep_free": "1 GB"}, (True, "server_low_on_space"),
     (False, "server_low_on_space")),
    ("upload_wait_seconds", 3, upload_waits, {"keep_free": "1 GB", "upload_wait_seconds": 7}, 7, 3),
    ("warn_pct", 40, warned, {}, 0, 1),
]
KEYS = [c[0] for c in CASES]


def test_every_setting_has_a_case():
    assert sorted(KEYS) == sorted(s.key for s in ss.SPECS) == sorted(ss.SHIPPED)


@pytest.mark.parametrize("way", ["nobody", "page", "command", "server config", "shipped default"])
@pytest.mark.parametrize("key,value,probe,base,before,after", CASES, ids=KEYS)
def test_every_setting_from_every_place(box, store, page, aged, monkeypatch, capsys, way, key,
                                        value, probe, base, before, after):
    for k, v in base.items():
        monkeypatch.setitem(ss.SHIPPED, k, v)
    ss.forget()
    text = "on" if value is True else "off" if value is False else str(value)
    source = {"page": "saved", "command": "saved", "server config": "config"}.get(way, "default")
    if way == "page":
        r = page.put("/api/org/storage", json={"changes": {key: value}})
        assert r.status_code == 200, r.text
    elif way == "command":
        assert cli("set", f"{key}={text}") == 0
        assert text in capsys.readouterr().out
    elif way == "server config":
        box.env.write_text(f"NEO_STORAGE_{key.upper()}={text}\n")
    elif way == "shipped default":
        monkeypatch.setitem(ss.SHIPPED, key, value)
    ss.forget()
    box.started.clear()
    row = next(r for r in page.get("/api/org/storage").json()["rows"] if r["key"] == key)
    assert row["source"] == source
    if way != "nobody":
        assert row["value"] == value and row["text"].startswith(text)
    assert probe(box, store, monkeypatch) == (before if way == "nobody" else after)


# ---- which layer wins, and going back ---------------------------------------

def test_saved_wins_over_server_config_over_default_and_reset_goes_back(box, store, page):
    def now():
        r = next(r for r in page.get("/api/org/storage").json()["rows"] if r["key"] == "budget")
        return r["text"], r["source"], r["reset_to"]
    ship = ss.SHIPPED["budget"]
    assert now() == (ship, "default", ship)
    box.env.write_text("NEO_STORAGE_BUDGET='300 GB'\n")
    assert now() == ("300 GB", "config", "300 GB")
    assert page.put("/api/org/storage", json={"changes": {"budget": "50 GB"}}).status_code == 200
    assert now() == ("50 GB", "saved", "300 GB")
    assert page.put("/api/org/storage", json={"changes": {"budget": None}}).status_code == 200
    assert now() == ("300 GB", "config", "300 GB")
    cli("set", "budget=60 GB")
    assert now()[0] == "60 GB"
    cli("reset", "budget")
    box.env.write_text("")
    assert now() == (ship, "default", ship)


def test_the_environment_and_the_names_used_before(box, monkeypatch):
    monkeypatch.setenv("NEO_STORAGE_START_PCT", "66")
    monkeypatch.setenv("NEO_UPLOAD_MIN_FREE_GB", "7")
    p = ss.policy(fresh=True)
    assert p["start_pct"] == 66 and p.keep_free(1000 * GB) == 7 * GB
    monkeypatch.setenv("NEO_UPLOAD_MIN_FREE_PCT", "3")
    assert ss.policy(fresh=True).keep_free(1000 * GB) == 30 * GB
    monkeypatch.setenv("NEO_STORAGE_KEEP_FREE", "2 GB")
    assert ss.policy(fresh=True).keep_free(1000 * GB) == 2 * GB


def test_the_shipped_free_space(box, monkeypatch):
    monkeypatch.undo()                   # the suite's own zero (conftest) is not what ships
    keep = ss.SHIPPED["keep_free"]
    got = [round(ss.amount(keep, t * GB) / GB, 1) for t in (10, 100, 1000)]
    assert got == [1, 5, 10]


BAD = [({"start_pct": 30, "target_pct": 60}, "must be below"), ({"budget": "0 GB"}, "cannot be 0"),
       ({"budget": "0%"}, "cannot be 0"), ({"budget": "5000 GB"}, "more than this server's disk"),
       ({"budget": "lots"}, "not an amount"), ({"budget": "120%"}, "more than the whole disk"),
       ({"idle_days": 0}, "outside"), ({"idle_days": "soon"}, "not a number"),
       ({"warn_pct": "nan"}, "outside"), ({"keep_free": "100%"}, "no file could ever"),
       ({"clean_jobs": "maybe"}, "on or off"), ({"colour": 1}, "no storage setting")]


@pytest.mark.parametrize("changes,why", BAD, ids=[str(b[0]) for b in BAD])
def test_impossible_values_are_refused_with_a_reason(box, store, page, changes, why):
    r = page.put("/api/org/storage", json={"changes": changes})
    assert r.status_code == 400 and why in r.json()["detail"]
    with pytest.raises(SystemExit) as e:
        cli("set", *(f"{k}={v}" for k, v in changes.items()))
    assert why in str(e.value)
    assert store.get_storage_policy() is None


def test_a_damaged_saved_setting_can_be_saved_again(box, store, page):
    raw_policy(box.db, "{oops")
    st = page.get("/api/org/storage").json()
    assert st["state"] == "unreadable" and "deletes nothing" in st["explain"][0]
    assert page.post("/api/org/storage/clean").status_code == 409 and box.started == []
    assert page.put("/api/org/storage", json={"changes": {"idle_days": 40}}).json()["state"] == "saved"


# ---- one place for the numbers ----------------------------------------------

def test_no_text_repeats_a_shipped_number(box, store, page, monkeypatch):
    odd = {"budget": "123 GB", "start_pct": 61, "target_pct": 17, "warn_pct": 93, "idle_days": 47,
           "keep_free": "13 GB", "job_delay_minutes": 19, "unused_days": 5, "unused_days_blind": 23,
           "upload_wait_seconds": 37, "retry_minutes": 71}
    for k, v in odd.items():
        monkeypatch.setitem(ss.SHIPPED, k, v)
    ss.forget()
    raw_policy(box.db, None, 1)
    st = page.get("/api/org/storage").json()
    said = " ".join(st["explain"])
    for x in ("75 GB", "20.9 GB", "47 days", "13 GB", "19 minutes", "5 days"):
        assert x in said, (x, said)
    assert {r["key"]: r["text"] for r in st["rows"]}["retry_minutes"] == "71 minutes"
    assert all(r["text"] == r["shipped"] == r["reset_to"] for r in st["rows"])


# ---- the command and the page itself ----------------------------------------

def test_the_command_in_its_own_process(box, store):
    e = {k: v for k, v in os.environ.items() if k in (
        "PATH", "NEO_DATA", "NEO_STATE_DB", "WORKSPACE_BASE", "NEO_SCRATCH_DIR", "NEO_APPS_ROOT",
        "NEO_ENV_FILE")}
    e.update(PYTHONPATH=str(REPO), HOME=str(box.root), PYTHONDONTWRITEBYTECODE="1")

    def neo(*a):
        return subprocess.run([sys.executable, str(REPO / "tools/neo_storage.py"), *a], env=e,
                              capture_output=True, text=True, timeout=50)
    ws = thread(box, store, "1", 0)
    lanes(ws, "lane")
    r = neo("preview", "--only", str(ws))
    assert r.returncode == 0, r.stderr
    assert "Would free" in r.stdout and left(ws) == {"lane"}
    assert "Freed" in neo("clean", "--only", str(ws)).stdout
    assert left(ws) in (set(), {"lane"})        # fresh files stay: only age decides
    r = neo("set", "start_pct=20")
    assert r.returncode == 1 and "refused" in r.stderr
    assert "idle_days" in neo().stdout and json.loads(neo("status", "--json").stdout)["rows"]
    assert "storage:" in neo("check").stdout


def test_inside_a_turn_the_command_asks_as_that_person(box, monkeypatch, capsys):
    monkeypatch.setenv("NEO_TURN_TOKEN", "t")
    sys.path.insert(0, str(REPO / "tools"))
    import neo_device
    asked = []

    def call(method, path, body=None):
        asked.append((method, path, body))
        return (403, {"error": "forbidden"}) if method == "PUT" else (200, sc.status())
    monkeypatch.setattr(neo_device, "call", call)
    assert cli() == 0 and asked == [("GET", "/api/org/storage", None)]
    with pytest.raises(SystemExit, match="forbidden"):
        cli("set", "idle_days=9")
    assert asked[-1] == ("PUT", "/api/org/storage", {"changes": {"idle_days": "9"}})


def test_preview_and_clean_from_the_page(box, store, page, monkeypatch):
    assert page.post("/api/org/storage/preview").status_code == 202
    assert page.post("/api/org/storage/clean").status_code == 202
    assert [m for m, _ in box.started] == ["preview", "now"]
    held = sc._lock()
    r = page.post("/api/org/storage/clean")
    assert r.status_code == 409 and "Another cleaning" in r.json()["detail"]
    held.close()
    assert page.post("/api/org/storage/else").status_code == 404
    assert page.put("/api/org/storage", json={}).status_code == 400


@pytest.mark.parametrize("role,code", [("super_admin", 200), ("owner", 200), ("admin", 403),
                                       ("member", 403), (None, 401)])
def test_super_admins_only(box, store, monkeypatch, role, code):
    app = FastAPI()
    app.include_router(org.router)
    app.state.store = store
    if role:
        store.upsert_user("x@example.com", "x", "microsoft")
        store.set_user_role("x@example.com", role)
    monkeypatch.setattr(org, "_user_from_session",
                        lambda r: store.get_user("x@example.com") if role else None)
    c = TestClient(app)
    assert c.get("/api/org/storage").status_code == code
    if code != 200:
        assert c.put("/api/org/storage", json={"changes": {"idle_days": 9}}).status_code == code
        assert c.post("/api/org/storage/clean").status_code == code
        assert store.get_storage_policy() is None and box.started == []
