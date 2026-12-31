"""The storage cleaner (neo/core/storage_clean.py): what it may and may not
delete, when it starts and where it stops. Temp folders and invented rows only."""
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from neo.core import (paths, storage_clean as sc, storage_files, storage_settings as ss,
                      storage_use)
from neo.web.tests.storage_box import (DAY, GB, MB, Usage, add_row, aged, box,  # noqa: F401
                                       everything, git, lanes, left, old, raw_policy, save,
                                       store, thread)


def clean(**kw):
    """Everything that may go, whatever the total is."""
    run = sc.Clean("now", **kw)
    run.find()
    run.remove(run.removable(), lambda: False)
    assert run.errors == []
    return run


# ---- what may go ------------------------------------------------------------

def test_in_use_or_linked_folders_stay(box, store, aged):
    ws = thread(box, store, "1", 0)
    lanes(ws, "open", "linked", "job", "free")
    (ws / "link").symlink_to(ws / "linked/node_modules")
    (ws / "free/node_modules/own").symlink_to(ws / "free/node_modules/a/f")  # inside: no matter
    job = ws / ".echo-jobs/j1"
    job.mkdir(parents=True)
    (job / "job.json").write_text(json.dumps({"cmd": f"cd {ws} && node job/run.js"}))
    old(ws, 3)
    os.utime(job / "job.json")
    proc = subprocess.Popen(["sleep", "30"], cwd=ws / "open/node_modules")
    try:
        clean()
    finally:
        proc.kill()
        proc.wait()
    assert left(ws) == {"open", "linked", "job"}


def test_a_drive_that_notes_no_reads_waits_longer(box, store, aged, monkeypatch):
    for ts, days in (("1", 13), ("2", 15)):
        ws = thread(box, store, ts, 0)
        (ws / "a/node_modules").mkdir(parents=True)
        (ws / "a/node_modules/f").write_text("x")
        (ws / "a/package.json").write_text("{}")
        old(ws, days)
    monkeypatch.setattr(sc.os, "statvfs", lambda p: Usage(f_flag=os.ST_NOATIME))
    clean()
    assert [(box.wss / f"thread-{n}/a/node_modules").exists() for n in "12"] == [True, False]


@pytest.mark.parametrize("names,kept", [
    ("{ws}/runner/run.js", True), ("{ws}", True), ("{ws}/", True), ("{ws}0/run.js", False),
    ("/elsewhere/run.js", False)])
def test_a_thread_an_app_works_in_stays_whole(box, store, aged, monkeypatch, names, kept):
    """An app names runner/run.js, never the package folders that loads."""
    ws = thread(box, store, "1", 0)
    lanes(ws, "runner", "other")
    monkeypatch.setattr(storage_use.InUse, "_references",
                        lambda self, db: json.dumps({"argv": ["node", names.format(ws=ws)]}))
    clean()
    assert left(ws) == ({"runner", "other"} if kept else set())


@pytest.mark.parametrize("who", ["app", "automation", "app page", "scheduled job", "cron",
                                 "cron script", "app link", "nobody"])
def test_what_apps_jobs_and_services_use_is_never_removed(box, store, aged, monkeypatch, who):
    """Each place that can name a thread, with the real reading of it."""
    from neo.domain import app_automations, app_ui, org_apps
    ws, free = thread(box, store, "1", 0), thread(box, store, "2", 0)
    lanes(ws, "lane", "other")
    lanes(free, "lane")
    monkeypatch.setenv("NEO_APPS_ROOT", str(box.root / "apps"))
    (box.root / "apps/a").mkdir(parents=True)
    for m in (org_apps, app_automations, app_ui):
        m._conn().close()
    run, cron = f"{ws}/lane/run.js", ""
    if who == "app":
        add_row(box.db, "org_apps", slug="a", spec_json=json.dumps({"argv": ["node", run]}))
    elif who == "automation":
        add_row(box.db, "app_automations", slug="a", source=f"import x from '{run}'")
    elif who == "app page":
        add_row(box.db, "app_ui_files", slug="a", content=f"load('{run}')".encode())
    elif who == "scheduled job":
        store.list_scheduled_jobs()
        add_row(box.db, "scheduled_jobs", slug="j", argv_json=json.dumps(["node", run]), cwd=".")
    elif who == "cron":
        cron = f"* * * * * cd {ws}/lane && node run.js\n"
    elif who == "cron script":
        (box.root / "ops").mkdir()
        (box.root / "ops/run.sh").write_text(f"exec node {run}")
        cron = f"* * * * * {box.root}/ops/run.sh\n"
    elif who == "app link":
        (box.root / "apps/a/lib").symlink_to(ws / "lane")
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: Usage(stdout=cron, returncode=0)
                        if cmd[0] == "crontab" else real(cmd, *a, **k))
    r = clean()
    assert r.use.ok and left(free) == set()
    assert left(ws) == (set() if who == "nobody" else {"lane", "other"})


@pytest.mark.parametrize("how", ["works beside it", "named without a full path", "its python"])
def test_a_running_server_keeps_its_packages(box, store, aged, how):
    """It opened them once at the start; nothing in /proc shows that later."""
    ws = thread(box, store, "1", 0)
    lanes(ws, "lane", "other")
    (ws / "venv/bin").mkdir(parents=True)
    (ws / "venv/pyvenv.cfg").write_text("")
    (ws / "venv/bin/python").symlink_to(sys.executable)
    (ws / "requirements.txt").write_text("")
    (ws / "lane/serve.py").write_text("import time; time.sleep(30)")
    old(ws, 3)
    cmd, cwd = {"works beside it": ([sys.executable, "serve.py"], ws / "lane"),
                "named without a full path": ([sys.executable, "lane/serve.py"], ws),
                "its python": ([str(ws / "venv/bin/python"), "-c", "import time; time.sleep(30)"],
                               box.root)}[how]
    proc = subprocess.Popen(cmd, cwd=cwd)
    try:
        time.sleep(0.3)
        clean()
    finally:
        proc.kill()
        proc.wait()
    assert "other" not in left(ws)
    if how == "its python":
        assert (ws / "venv").exists()
    else:
        assert "lane" in left(ws)


def test_a_package_folder_nothing_can_rebuild_stays(box, store, aged):
    ws = thread(box, store, "1", 0)
    lanes(ws, "listed", "bare")
    (ws / "bare/package.json").unlink()
    (ws / "venv/lib/python3.12/site-packages/cffi-2.1.1.dist-info").mkdir(parents=True)
    (ws / "venv/pyvenv.cfg").write_text("")
    old(ws, 3)
    clean()
    assert left(ws) == {"bare"} and (ws / "venv").exists()


@pytest.mark.parametrize("case, stays", [
    ("scope from a private registry", True), ("everything from a private registry", True),
    ("lock names a private address", True), ("package file is gone", True),
    ("package file is there", False), ("public scope", False), ("private registry not used", False)])
def test_packages_that_need_a_sign_in_or_a_lost_file_stay(box, store, aged, case, stays):
    """Live, 2026-12-30: 822 MB of packages were listed whose own library comes
    from a registry that needs a sign-in."""
    ws = thread(box, store, "1", 0)
    lanes(ws, "lane")
    lane, own = ws / "lane", ws / "lane/node_modules/@own/lib"
    private = "https://npm.example.test/x/"
    if case != "private registry not used":
        own.mkdir(parents=True)
        (own / "package.json").write_text('{"name": "@own/lib", "version": "1.0.0"}')
    if case in ("scope from a private registry", "private registry not used"):
        (ws / ".npmrc").write_text(f"@own:registry={private}\n")
    elif case == "everything from a private registry":
        (lane / ".npmrc").write_text(f"registry = {private}\n")
    elif case == "public scope":
        (lane / ".npmrc").write_text("@own:registry=https://registry.npmjs.org/\n")
    elif case == "lock names a private address":
        (lane / "node_modules/.package-lock.json").write_text(json.dumps(
            {"packages": {"node_modules/@own/lib": {"resolved": private + "lib-1.0.0.tgz"}}}))
    else:
        (lane / "package.json").write_text('{"dependencies": {"@own/lib": "file:./lib.tgz"}}')
        if case == "package file is there":
            (lane / "lib.tgz").write_text("x")
    old(ws, 3)
    clean()
    assert (left(ws) == {"lane"}) is stays


def test_a_finished_build_never_loses_only_its_packages(box, store, aged):
    ws = thread(box, store, "1", 0)
    lanes(ws, "site/.next/standalone", "plain")
    clean()
    assert (ws / "site/.next/standalone/node_modules").exists() and "plain" not in left(ws)


def test_a_python_folder_leaves_its_exact_list_behind(box, store, aged):
    ws = thread(box, store, "1", 0)
    d = ws / "tool/venv/lib/python3.12/site-packages"
    for x in ("cffi-2.1.1", "private-1.0"):
        (d / f"{x}.dist-info").mkdir(parents=True)
    (ws / "tool/venv/pyvenv.cfg").write_text("version = 3.12.3\n")
    (ws / "tool/requirements.txt").write_text("cffi\n")
    url = d / "private-1.0.dist-info/direct_url.json"
    url.write_text(json.dumps({"url": f"file://{ws}/gone.whl"}))
    old(ws, 3)
    clean()
    assert (ws / "tool/venv").exists()  # one package came from a file that is gone
    url.unlink()
    old(ws, 3)
    clean()
    assert not (ws / "tool/venv").exists()
    assert "cffi==2.1.1" in (ws / "removed-packages.md").read_text()


def test_a_thread_an_app_file_names_stays(box, store, aged, monkeypatch):
    """Live, 2026-12-30: an app ran its jobs in a thread's folder and said so
    only in a file of its own."""
    used_ws, other = thread(box, store, "1", 0), thread(box, store, "2", 0)
    for ws in (used_ws, other):
        lanes(ws, "lane")
    monkeypatch.setenv("NEO_APPS_ROOT", str(box.root / "apps"))
    f = box.root / "apps/hub/git/ops/host_jobs.json"
    f.parent.mkdir(parents=True)
    f.write_text(json.dumps({"job": {"argv": ["python", "x/run.py"], "cwd": str(used_ws)}}))
    clean()
    assert left(used_ws) == {"lane"} and left(other) == set()


def test_a_linked_checkout_needs_a_real_branch_to_hold_its_commits(box):
    git(box.root, "init", "-q", "main")
    main, wt = box.root / "main", box.root / "wt"
    git(main, "commit", "-q", "--allow-empty", "-m", "a")
    git(main, "worktree", "add", "-q", "--detach", str(wt))
    assert sc.checkout_is_saved(wt)
    git(wt, "commit", "-q", "--allow-empty", "-m", "b")
    git(wt, "update-ref", "refs/hidden/x", "HEAD")
    assert not sc.checkout_is_saved(wt)
    git(wt, "branch", "keep")
    assert sc.checkout_is_saved(wt)


@pytest.mark.parametrize("lost", ["branch gone", "commit only left as rubbish"])
def test_a_clone_stays_when_its_source_no_longer_has_its_work(tmp_path, lost):
    """The source of a local clone is the only other copy. Every branch of the
    clone must still be on a branch there, not just the commit in use."""
    src, clone = tmp_path / "src", tmp_path / "clone"
    git(tmp_path, "init", "-q", "-b", "main", str(src))
    (src / "a").write_text("1")
    git(src, "add", "a"), git(src, "commit", "-qm", "1")
    git(src, "checkout", "-qb", "side")
    (src / "b").write_text("2")
    git(src, "add", "b"), git(src, "commit", "-qm", "2"), git(src, "checkout", "-q", "main")
    git(tmp_path, "clone", "-q", "--no-hardlinks", str(src), str(clone))
    git(clone, "checkout", "-q", "side")
    if lost == "branch gone":
        git(clone, "checkout", "-q", "main")
    assert sc.checkout_is_saved(clone)
    git(src, "branch", "-qD", "side")
    if lost == "branch gone":
        git(src, "reflog", "expire", "--expire=now", "--all"), git(src, "gc", "-q", "--prune=now")
    assert not sc.checkout_is_saved(clone)


def test_only_checkouts_with_nothing_unsaved_go(box, store, aged):
    ws = thread(box, store, "1", 0)
    remote = box.root / "remote.git"
    git(box.root, "init", "-q", "--bare", "-b", "main", str(remote))
    seed = box.root / "seed"
    git(box.root, "init", "-q", "-b", "main", str(seed))
    (seed / "a").write_text("1")
    (seed / ".gitignore").write_text(".env\nnode_modules\n")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "a")
    git(seed, "push", "-q", str(remote), "main")
    for n in ("saved", "dirty", "unpushed", "side", "stash", "secret", "gone"):
        git(ws, "clone", "-q", str(remote), n)
    (ws / "dirty/new.txt").write_text("x")
    for n in ("unpushed", "side"):
        if n == "side":
            git(ws / n, "checkout", "-qb", "other")
        (ws / n / "a").write_text("2")
        git(ws / n, "commit", "-qam", "b")
    git(ws / "side", "checkout", "-q", "main")
    (ws / "stash/a").write_text("3")
    git(ws / "stash", "stash", "-q")
    (ws / "secret/.env").write_text("K=v")
    (ws / "saved/node_modules").mkdir()
    (ws / "saved/node_modules/f").write_text("x")
    git(ws / "gone", "remote", "set-url", "origin", str(box.root / "nowhere.git"))
    old(ws, 3)
    clean()
    assert sorted(p.name for p in ws.iterdir()) == ["dirty", "gone", "secret", "side", "stash",
                                                    "unpushed"]


def test_leftovers_go_even_in_a_busy_thread(box, store, aged):
    ws = thread(box, store, "1", 0)
    for d in ("lane/node_modules/a", "lane/dist", "venv/lib", "attachments/node_modules",
              "fresh/node_modules", "photos/build"):
        (ws / d).mkdir(parents=True)
        (ws / d / "f").write_bytes(b"x" * 5000)
    (ws / "venv/pyvenv.cfg").write_text("version = 3.12.3\n")
    (ws / "venv/lib/python3.12/site-packages/six-1.16.0.dist-info").mkdir(parents=True)
    (ws / "lane/package.json").write_text("{}")
    (ws / "requirements.txt").write_text("six\n")
    (ws / "lane/work.py").write_text("mine")
    old(ws, 3)
    os.utime(ws / "fresh/node_modules/f")
    before = everything(box.wss)
    dry = clean(dry=True)
    assert everything(box.wss) == before and dry.freed > 0
    run = clean()
    assert not (ws / "lane/node_modules").exists() and not (ws / "venv").exists()
    # Kept: work, build output nothing proves rebuildable, attachments, too fresh.
    for keep in ("lane/work.py", "lane/dist/f", "photos/build/f", "attachments/node_modules/f",
                 "fresh/node_modules/f"):
        assert (ws / keep).exists(), keep
    assert run.by_kind["packages"]["count"] == 2
    note = (ws / "removed-packages.md").read_text()
    assert "## venv (Python 3.12.3)" in note and "- six==1.16.0" in note and "lane" not in note
    log = [json.loads(x) for x in (box.data / "logs/storage-removed.jsonl").read_text().split("\n")
           if x]
    assert len(log) == 2 and all(x["bytes"] and x["why"] for x in log)


def test_what_cannot_be_checked_keeps_everything_and_is_said(box, store, aged, monkeypatch):
    ws = thread(box, store, "1", 0)
    lanes(ws, "lane")
    monkeypatch.setenv("NEO_STATE_DB", str(box.root / "none.db"))
    r = clean(dry=True)                  # a preview still lists, and says what it missed
    assert r.freed > 0 and any("apps, automations" in x for x in r.use.unread)
    clean()                              # a real run keeps it all
    assert left(ws) == {"lane"}
    monkeypatch.setenv("NEO_STATE_DB", str(box.db))
    con = sqlite3.connect(box.db)        # a renamed column is not "an old database"
    con.execute("DROP TABLE IF EXISTS org_apps")
    con.execute("CREATE TABLE org_apps (slug TEXT, spec TEXT)")
    con.commit()
    con.close()
    assert clean().use.unread and left(ws) == {"lane"}


def test_a_closed_folder_never_stops_the_run(box, store):
    ws, hidden = box.wss / "thread-a", box.wss / "thread-b"
    shut = ws / ".home" / ".secrets"
    for d in (shut / "jobs", ws / "node_modules" / "x", hidden / ".echo-jobs" / "j",
              hidden / "node_modules"):
        d.mkdir(parents=True)
    for w in (ws, hidden):
        (w / "package.json").write_text("{}")
    for d in (shut, hidden / ".echo-jobs"):
        d.chmod(0)
    try:
        if os.access(shut, os.R_OK):
            pytest.skip("runs as root")
        out = sc.run("now", now=time.time() + 3 * DAY)
        assert not (ws / "node_modules").exists()
        assert (hidden / "node_modules").exists()   # its jobs cannot be read: in use
        assert out["freed_bytes"] >= 0 and ss.read_json(sc._f("last_clean.json"))["at"]
    finally:
        for d in (shut, hidden / ".echo-jobs"):
            d.chmod(0o700)


def test_a_job_that_starts_during_the_cleaning_keeps_its_folder(box, store, aged, monkeypatch):
    ws = thread(box, store, "1", 0)
    lanes(ws, "a", "b")
    run = sc.Clean("now")
    run.find()
    assert len(run.removable()) == 2
    monkeypatch.setattr(sc, "PROC_FRESH_S", 0)
    proc = subprocess.Popen(["sleep", "30"], cwd=ws / "b")
    try:
        run.remove(run.removable(), lambda: False)
    finally:
        proc.kill()
        proc.wait()
    assert left(ws) == {"b"}


# ---- start and target -------------------------------------------------------

def sized(ws, **days):
    """One package folder of 2 MB each, so many days unused."""
    for name, d in days.items():
        lanes(ws, name, days=0)
        (ws / name / "node_modules/a/f").write_bytes(b"x" * 2 * MB)
    for name, d in days.items():
        old(ws / name, d)


def budget(store, mb, **more):
    return save(store, budget=f"{mb} MB", **more)


def test_over_the_start_point_it_deletes_the_oldest_until_the_target(box, store, aged):
    ws = thread(box, store, "1", 0)
    sized(ws, a=9, b=8, c=7, d=6, e=5)          # 10 MB
    budget(store, 20, start_pct=60, target_pct=25)       # start 12, target 5
    out = sc.run("auto")
    assert left(ws) == set("abcde") and out["reached"] is None and out["freed_bytes"] == 0
    budget(store, 10, start_pct=70, target_pct=45)       # start 7, target 4.5
    out = sc.run("auto")
    assert left(ws) == {"d", "e"} and out["reached"] is True
    assert out["after_bytes"] <= out["target_bytes"] < out["before_bytes"]
    assert sc.run("auto")["freed_bytes"] == 0 and left(ws) == {"d", "e"}


def test_the_rule_switched_off_deletes_nothing(box, store, aged):
    ws = thread(box, store, "1", 0)
    sized(ws, a=9, b=8)
    budget(store, 2, clean_over_budget=False)
    for mode in ("auto", "daily"):
        assert sc.run(mode)["freed_bytes"] == 0 and left(ws) == {"a", "b"}
    save(store, clean_over_budget=True)
    assert sc.run("auto")["freed_bytes"] and left(ws) == set()


def test_target_out_of_reach_says_why_and_does_not_loop(box, store, aged, monkeypatch):
    ws = thread(box, store, "1", 0)
    sized(ws, fresh=0, old=9)
    budget(store, 2, retry_minutes=30, start_pct=70, target_pct=30)
    out = sc.run("daily")
    assert left(ws) == {"fresh"} and out["reached"] is False
    assert "used recently" in out["reason"] and "target" in out["reason"]
    now = time.time()
    assert sc.due(now) == "" and sc.due(now + 29 * 60) == ""      # it waits
    assert sc.due(now + 31 * 60) == "auto"
    waits = [out["again_at"] - now]
    for _ in range(8):
        waits.append(sc.run("auto")["again_at"] - time.time())
    assert all(b > a - 5 for a, b in zip(waits, waits[1:])) and waits[1] > 1.9 * waits[0] and waits[-1] <= DAY + 5
    # Saved settings count at once.
    save(store, budget="100 GB")
    sc.settings_changed()
    assert "again_at" not in ss.read_json(sc._f("last_clean.json"))
    assert box.started[-1][0] == "daily"


def test_the_minute_check_walks_nothing(box, store, aged, monkeypatch):
    save(store, budget="100 GB", start_pct=70)
    assert sc.tick() == "daily" and box.started == [("daily", 0)]   # nothing measured yet
    sc.run("daily")
    box.started.clear()
    monkeypatch.setattr(sc.os, "walk", lambda *a, **k: pytest.fail("walked"))
    monkeypatch.setattr(sc, "scan", lambda *a: pytest.fail("walked"))
    assert sc.tick() == "" and box.started == []
    box.free -= 71 * GB                       # the disk grew by more than the start point
    assert sc.estimate() >= 71 * GB
    monkeypatch.setattr(ss, "SHIPPED", {**ss.SHIPPED, "retry_minutes": 1})
    ss.forget()
    later = time.time() + 120
    assert sc.due(later) == "auto"
    save(store, start_pct=80)
    assert sc.due(later) == ""
    assert sc.due(later + DAY) == "daily"


def test_one_cleaning_at_a_time(box, store):
    held = sc._lock()
    assert sc.running() and sc.run("now")["busy"]
    held.close()
    assert not sc.running() and "busy" not in sc.run("now")


def test_a_cleaning_somebody_asked_for_waits_its_turn(box, store, monkeypatch):
    """A save starts its own check. "Clean now" right after it must not get lost."""
    import threading
    monkeypatch.syspath_prepend(str(Path(sc.__file__).resolve().parents[2] / "tools"))
    import neo_storage
    held, ran = sc._lock(), []
    monkeypatch.setattr(sc.Clean, "run", lambda self: ran.append(self.mode) or {})
    t = threading.Thread(target=neo_storage.main, args=(["_work", "now", "0"],))
    t.start()
    t.join(0.5)
    assert t.is_alive() and ran == []
    held.close()
    t.join(10)
    assert ran == ["now"]
    held = sc._lock()                        # one nobody asked for does not queue up
    neo_storage.main(["_work", "daily", "0"])
    held.close()
    assert ran == ["now"]


def test_root_never_cleans(box, monkeypatch):
    monkeypatch.setattr(sc.os, "geteuid", lambda: 0)
    with pytest.raises(SystemExit):
        sc.run("now")


# ---- what is saved ----------------------------------------------------------

@pytest.mark.parametrize("how", ["locked", "broken", "garbage", "a list", "impossible",
                                 "bad config"])
def test_an_unreadable_setting_deletes_nothing(box, store, aged, monkeypatch, how):
    ws = thread(box, store, "1", 40)
    sized(ws, a=39, b=38)
    (ws / "work.bin").write_text("x")
    old(ws, 39)
    budget(store, 1)
    before, con = everything(box.wss), sqlite3.connect(box.db, isolation_level=None)
    if how == "locked":
        real = sqlite3.connect
        monkeypatch.setattr(ss.sqlite3, "connect", lambda *a, **k: real(*a, **{**k, "timeout": 0}))
        con.execute("PRAGMA journal_mode=DELETE")
        con.execute("BEGIN EXCLUSIVE")
    elif how == "broken":
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
        for f in box.root.glob("s.db-*"):
            f.unlink()
        box.db.write_bytes(b"not a database" * 500)
    elif how == "bad config":
        box.env.write_text("NEO_STORAGE_IDLE_DAYS=soon\n")
    else:
        con.execute("UPDATE org_settings SET storage_policy = ?",
                    ({"garbage": "{oops", "a list": "[1]",
                      "impossible": '{"start_pct": 20, "target_pct": 60}'}[how],))
    ss.forget()
    p = ss.policy(fresh=True)
    assert p.state == "unreadable" and p.reason
    for mode in ("auto", "daily", "now", "upload"):
        out = sc.run(mode, need=600 * GB)
        assert out["freed_bytes"] == 0 and "Nothing was deleted" in out["reason"]
    assert everything(box.wss) == before
    assert sc.due() == "" and not sc.can_make_room(p)
    assert "deletes nothing" in ss.explain(p, box.total)[0]


def quiet(box, store):
    ws = thread(box, store, "1", 40, chat="here is report.pdf for you")
    names = ["work.bin", "report.pdf", "NOTES.md", "x.db", "run.log", "call.mp4", "api_token.txt",
             "db-backup.tar", ".env", "attachments/a.bin", "recordings/r.bin", "repo/w.bin"]
    return ws, names


def test_quiet_threads_lose_working_files_and_keep_the_rest(box, store, aged):
    idle, names = quiet(box, store)
    busy = thread(box, store, "2", 5)
    silent = thread(box, store, "3", 40, chat="")
    stray = box.wss / "thread-9"
    stray.mkdir()
    later = time.time() + 39 * DAY           # files made now are 39 days old then
    for ws in (idle, busy, silent, stray):
        for n in names:
            (ws / n).parent.mkdir(exist_ok=True)
            (ws / n).write_text("x")
        (ws / "repo/.git").mkdir()
    (idle / "recent.bin").write_text("x")
    os.utime(idle / "recent.bin", (later, later))
    con = sqlite3.connect(box.db)
    con.execute("UPDATE tasks SET last_active_at = ? WHERE thread_ts = '2'", (int(later),))
    con.commit()
    con.close()
    save(store, idle_days=30)
    assert sc.run("auto", now=later)["freed_bytes"] == 0      # only once a day
    out = sc.run("daily", now=later)
    assert out["errors"] == [] and out["by_kind"]["quiet threads"]["count"] == 1
    kept = {str(p.relative_to(idle)) for p in idle.rglob("*") if p.is_file()}
    assert kept == set(names) - {"work.bin"} | {"recent.bin"}
    assert all((w / "work.bin").exists() for w in (busy, silent, stray))
    # Longer, or off: nothing goes.
    for change in ({"idle_days": 300}, {"idle_days": 30, "clean_idle": False}):
        (idle / "work.bin").write_text("x")
        save(store, **change)
        sc.run("daily", now=later)
        assert (idle / "work.bin").exists()


@pytest.mark.parametrize("fresh,saved,config,cleaned", [
    (1, False, "", True), (0, False, "", False), (0, True, "", True),
    (0, False, "NEO_STORAGE_IDLE_DAYS=30", True)])
def test_an_updated_server_waits_for_a_saved_setting(box, store, aged, fresh, saved, config,
                                                     cleaned):
    ws = thread(box, store, "1", 0)
    (ws / "work.bin").write_text("x")
    sized(ws, lane=9)
    raw_policy(box.db, None, fresh)
    box.env.write_text(config + "\n")
    if saved:
        save(store, warn_pct=90)
    said = " ".join(ss.explain(ss.policy(fresh=True), box.total))
    assert ("are not cleaned yet" in said) is (not cleaned)
    out = sc.run("now", now=time.time() + 60 * DAY)
    assert (ws / "work.bin").exists() is (not cleaned)
    assert left(ws) == set() and out["by_kind"]["packages"]   # leftovers go either way


def test_a_new_install_is_fresh_and_an_old_database_is_not(box):
    from neo.core.storage import Store
    Store.system(box.db, reason="t").get_org_settings()
    assert ss.policy(fresh=True).fresh
    # The same database as it was before this feature.
    con = sqlite3.connect(box.db)
    for c in ("storage_policy", "storage_fresh"):
        con.execute(f"ALTER TABLE org_settings DROP COLUMN {c}")
    con.commit()
    con.close()
    ss.forget()
    p = ss.policy(fresh=True)
    assert p.readable and p.state == "unset" and not p.idle_agreed
    Store.system(box.db, reason="t").get_org_settings()
    ss.forget()
    assert not ss.policy(fresh=True).fresh


# ---- uploads and the warning ------------------------------------------------

def test_an_upload_cleans_only_as_much_as_it_needs(box, store, aged, monkeypatch):
    ws = thread(box, store, "1", 0)
    sized(ws, a=9, b=8, c=7)
    save(store, keep_free="10 MB")
    sc.run("daily")
    monkeypatch.setattr(sc, "scan", lambda w: pytest.fail("a full walk while a file waits"))
    real = sc.remove_tree

    def remove(p):
        n = real(p)
        box.free += n
        return n
    monkeypatch.setattr(sc, "remove_tree", remove)
    box.free = 11 * MB
    assert not sc.fits(4 * MB)
    out = sc.run("upload", need=4 * MB)
    assert out["reached"] is True and left(ws) == {"c"} and sc.fits(4 * MB)
    out = sc.run("upload", need=900 * MB)
    assert out["reached"] is False and "is free and" in out["reason"]
    assert not sc.can_make_room()            # just tried in vain: refuse, do not loop
    said = sc.refusal(900 * MB)
    for x in (ss.gb(box.free), ss.gb(900 * MB), ss.gb(10 * MB), "Settings > Storage"):
        assert x in said


def test_one_warning_per_level_to_each_super_admin(box, store, monkeypatch):
    from neo.core import notify_user
    st = store
    for e, r in (("boss@example.com", "super_admin"), ("old@example.com", "owner"),
                 ("m@example.com", "member")):
        st.upsert_user(e, e, "microsoft")
        st.set_user_role(e, r)
    thread(box, store, "7.1", 0)
    ss.write_json(sc._f("index.json"), {"threads": [["thread-7_1", 9 * GB]], "at": 1, "total": 0,
                                        "items": [{"kind": "x", "bytes": 3 * GB, "stays": ""}]})
    sent = []
    monkeypatch.setattr(notify_user, "persist_inapp",
                        lambda s, **k: sent.append((k["to_email"], k["body"])))
    box.free = 210 * GB
    sc.warn(ss.policy(fresh=True))
    assert sent == []
    box.free = 190 * GB
    for _ in range(3):
        sc.warn(ss.policy(fresh=True))
    assert [x[0] for x in sent] == ["boss@example.com", "old@example.com"]
    assert "81% full" in sent[0][1] and "task 1" in sent[0][1] and "3 GB" in sent[0][1]
    save(store, warn_pct=75)                 # another level counts anew
    sc.warn(ss.policy(fresh=True))
    assert len(sent) == 4
    box.free = 900 * GB
    sc.warn(ss.policy(fresh=True))
    box.free = 100 * GB
    sc.warn(ss.policy(fresh=True))
    assert len(sent) == 6


# ---- its own looking is no use ----------------------------------------------

class _Stat:
    def __init__(self, st):
        self._st, self.st_ctime = st, 0.0

    def __getattr__(self, name):
        return getattr(self._st, name)


class _Os:
    """The real thing, only without the change time, which nobody can set back."""
    def __getattr__(self, name):
        return getattr(os, name)

    @staticmethod
    def lstat(p):
        return _Stat(os.lstat(p))


def _saved_copy(box, ws, name="copy"):
    src = box.root / "src"
    if not src.exists():
        src.mkdir()
        git(src, "init", "-qb", "main")
        (src / ".gitignore").write_text("*.log\n")
        (src / "a").write_text("a")
        git(src, "add", "."), git(src, "commit", "-qm", "1")
    subprocess.run(["git", "clone", "-q", str(src), str(ws / name)], check=True)
    return ws / name


def test_what_the_cleaner_reads_itself_does_not_count_as_used(box, store, monkeypatch):
    """Git reads .gitignore when asked whether a copy is saved, and that would
    keep every copy "used recently" for ever: a daily look renews it daily."""
    monkeypatch.setattr(storage_files, "os", _Os())
    ws = thread(box, store, "1", 0)
    copy, used = _saved_copy(box, ws), _saved_copy(box, ws, "used")
    venv = ws / "py/.venv"
    info = venv / "lib/python3.12/site-packages/x-1.dist-info"
    info.mkdir(parents=True)
    (info / "direct_url.json").write_text('{"url": "https://example.com/x"}')
    (venv / "pyvenv.cfg").write_text("version = 3.12.3\n")
    (ws / "py/requirements.txt").write_text("x\n")
    old(ws, 40)
    before = (copy / ".gitignore").stat().st_atime
    sc.run("preview")
    if (copy / ".gitignore").stat().st_atime == before:
        pytest.skip("this drive does not note reads")
    kinds = {Path(i["path"]).name for i in ss.read_json(ss.storage_dir() / "preview.json")["items"]}
    assert kinds == {"copy", "used", ".venv"}
    time.sleep(0.05)
    os.utime(used / "a", (time.time(), (used / "a").stat().st_mtime))     # somebody reads it
    clean()
    assert not copy.exists() and not venv.exists() and used.exists()


def test_a_look_does_not_hide_the_use_before_it(box, store, monkeypatch):
    """A drive notes one time per file: the look writes over the use before it."""
    monkeypatch.setattr(storage_files, "os", _Os())
    ws = thread(box, store, "1", 0)
    copy = _saved_copy(box, ws)
    old(ws, 40)
    t = time.time() - 1.5 * DAY
    os.utime(copy / ".gitignore", (t, time.time() - 40 * DAY))            # used 1.5 days ago
    clean()
    assert (copy / ".gitignore").stat().st_atime > t + 60 and copy.exists()
    clean()
    assert copy.exists()
    clean(now=time.time() + DAY)
    assert not copy.exists()


def test_a_damaged_name_does_not_stop_a_cleaning(box, store, aged):
    """Drives hold names that are no text; one of them must not end the look."""
    ws = thread(box, store, "1", 0)
    odd = "caf" + os.fsdecode(b"\xe9")
    lanes(ws, "linked", "free", odd)
    (ws / odd / "requirements.txt").write_text("x\n")
    (ws / odd / ".venv/lib/python3.12/site-packages/x-1.dist-info").mkdir(parents=True)
    (ws / odd / ".venv/pyvenv.cfg").write_text("version = 3.12.3\n")
    old(ws, 3)
    ss.write_json(ss.storage_dir() / "index.json", {"at": int(time.time()), "links": [], "items": [
        {"kind": "packages", "ws": str(ws), "path": str(ws / d / "node_modules")}
        for d in ("linked", "free", odd)]})
    os.symlink(ws / "linked/node_modules", ws / (odd + "-link"))
    run = sc.Clean("upload", need=1)
    run.find(ss.read_json(ss.storage_dir() / "index.json"))
    assert {Path(i["path"]).parent.name: i["stays"] for i in run.items} == {
        "linked": "in use", "free": "", odd: ""}
    out = sc.run("now")
    assert out["errors"] == [] and left(ws) == {"linked"}
    assert not (ws / odd / ".venv").exists()


@pytest.mark.parametrize("how", ["named node_modules", "old copy", "in a Neo work copy", "git"])
def test_a_link_made_since_the_last_look_protects_its_target(box, store, aged, how):
    ws = thread(box, store, "1", 0)
    lanes(ws, "linked", "free")
    old(ws, 3)
    index = {"at": int(time.time()) - DAY, "links": [], "items": [
        {"kind": "packages", "ws": str(ws), "path": str(ws / d / "node_modules")}
        for d in ("linked", "free")]}
    other = thread(box, store, "2", 0)
    if how == "in a Neo work copy":
        other = Path(paths.data()) / "selfmod" / "copy" / "web"
    other.mkdir(parents=True, exist_ok=True)
    target = ws / "linked/node_modules"
    if how == "git":
        (other / "c/.git/objects/info").mkdir(parents=True)
        (other / "c/.git/objects/info/alternates").write_text(f"{target}\n")
    else:
        os.symlink(target, other / "node_modules")
    if how == "old copy":           # copied with its old date
        os.utime(other / "node_modules", (1e9, 1e9), follow_symlinks=False)
    run = sc.Clean("upload", need=1)
    run.find(index)
    assert {Path(i["path"]).parent.name: i["stays"] for i in run.items} == {
        "linked": "in use", "free": ""}
