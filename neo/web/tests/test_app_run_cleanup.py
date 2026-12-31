"""App run folders: how a run ends, and what is cleaned up after it."""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import stat
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from neo.domain import app_launch, app_run_cleanup, app_runner

REPO = Path(__file__).resolve().parents[3]
DAY = 86400


def mode(p) -> int:
    return stat.S_IMODE(os.stat(p).st_mode)


# ------------------------------------------------------------ how a run ends

@pytest.fixture()
def app(monkeypatch, tmp_path):
    """app_runner.run() on a one-script app. ``app.result`` is what the script
    leaves as result.json; ``app.ended`` collects finish_run calls."""
    from neo.domain import app_automations as store
    from neo.domain import browser_broker, org_apps
    a = types.SimpleNamespace(ended=[], runs=tmp_path / "app-runs", result=b"{}", seen=[])
    monkeypatch.setattr(org_apps, "get_spec", lambda s: {"egress_domains": ["example.com"]})
    monkeypatch.setattr(org_apps, "granted_permissions", lambda s: set())
    monkeypatch.setattr(org_apps, "pending_permissions", lambda s, spec=None: set())
    monkeypatch.setattr(store, "get_automation",
                        lambda s: {"source": "x", "kind": "python", "version": 1})
    monkeypatch.setattr(store, "record_run", lambda *x, **k: 7)
    monkeypatch.setattr(store, "finish_run",
                        lambda rec, *, status, summary="": a.ended.append((rec, status, summary)))
    monkeypatch.setattr(browser_broker, "acquire", lambda **k: None)
    monkeypatch.setattr(app_runner, "RUNS_ROOT", a.runs)
    monkeypatch.setattr(app_runner, "run_user", lambda: ("neo-apps", True))
    monkeypatch.setattr(app_runner.os, "geteuid", lambda: 1000)
    launcher = tmp_path / "launcher"
    launcher.write_text("x")
    monkeypatch.setattr(app_launch, "LAUNCHER", launcher)

    def fake(run_dir, *, timeout_s, proxy_url):
        a.seen.append((run_dir / "identity.json").exists())
        if isinstance(a.result, BaseException):
            raise a.result
        (run_dir / "result.json").write_bytes(a.result)
        return subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(app_launch, "launch", fake)
    a.run = lambda: app_runner.run("demo_app", requester=None, timeout_s=30)
    a.left = lambda: list(a.runs.glob("*/identity.json"))
    return a


@pytest.mark.parametrize("readable", [False, True])
def test_no_browser_script_starts_while_the_settings_are_unreadable(app, monkeypatch, readable):
    """They hold Neo's own address, which the script has to be kept off."""
    from neo.core import org_config
    from neo.domain import app_automations as store, browser_broker
    leases = []

    def acquire(**k):
        leases.append(k["surface"])
        raise browser_broker.Refused("busy", "busy")
    monkeypatch.setattr(browser_broker, "acquire", acquire)
    monkeypatch.setattr(store, "get_automation", lambda s: {
        "source": "x", "kind": "playwright-python", "version": 1})
    monkeypatch.setattr(org_config, "readable", lambda db=None: readable)
    res = app.run()
    assert res.status == "refused" and app.seen == [] and app.ended == []
    assert leases == (["server"] if readable else [])
    assert ("settings cannot be read" in res.error) is not readable


def nested(n: int) -> bytes:
    return b'{"ok": true, "result": ' + b"[" * n + b"]" * n + b"}"


@pytest.mark.parametrize("raw,why", [
    (nested(200_000), "nested too deeply"),
    (nested(500), "nested too deeply"),
    (b"[1, 2]", "not an object"),
    (b'"text"', "not an object"),
    (b"7", "not an object"),
    (b'{"ok": true, "cards": 5}', "'cards'"),
    (b'{"ok": true, "cards": {"a": 1}}', "'cards'"),
    (b'{"ok": true, "cards": ["a"]}', "'cards'"),
    (b'{"ok": true, "log": 5}', "'log'"),
])
def test_a_bad_result_fails_the_run_cleanly(app, raw, why):
    app.result = raw
    r = app.run()
    assert (r.ok, r.status, r.cards) == (False, "script_error", []) and why in r.error
    assert [e[:2] for e in app.ended] == [(7, "script_error")]
    assert app.seen == [True] and not app.left()


@pytest.mark.parametrize("err", [{"a": 1}, ["x"], 5, "\ud800"])
def test_an_odd_error_value_still_ends_the_run(app, err):
    app.result = json.dumps({"ok": False, "error": err}).encode()
    r = app.run()
    assert r.status == "script_error" and isinstance(r.error, str)
    assert [e[:2] for e in app.ended] == [(7, "script_error")]
    app.ended[0][2].encode()  # the database can store it
    assert not app.left()


def test_a_good_result_is_unchanged(app):
    app.result = json.dumps({"ok": True, "result": {"n": [1]}, "cards": [{"type": "email"}],
                             "log": ["hi"], "error": None}).encode()
    r = app.run()
    assert (r.ok, r.result, r.cards, r.log) == (True, {"n": [1]}, [{"type": "email"}], ["hi"])
    assert app.ended == [(7, "ok", '{"n": [1]}')] and not app.left()


def test_null_cards_and_log_are_still_empty(app):
    app.result = b'{"ok": true, "cards": null, "log": null}'
    r = app.run()
    assert (r.status, r.cards, r.log) == ("ok", [], [])


@pytest.mark.parametrize("exc", [RuntimeError("boom"), KeyboardInterrupt()])
def test_an_error_inside_neo_ends_the_run_and_deletes_the_credential(app, exc):
    app.result = exc
    with pytest.raises(type(exc)):
        app.run()
    assert [e[:2] for e in app.ended] == [(7, "infra")] and not app.left()


def test_an_error_before_the_run_is_recorded_deletes_the_credential(app, monkeypatch):
    def no(*a, **k):
        raise FileNotFoundError("no such file to hand the app")
    monkeypatch.setattr(app_runner, "stage_files", no)
    with pytest.raises(FileNotFoundError):
        app.run()
    assert not app.ended and not app.left()


def test_a_run_holds_its_folder_until_it_ends(app, monkeypatch):
    real, during = app_launch.launch, []

    def fake(run_dir, **k):
        # A clean from "a month later", while this run is still going.
        during.append(app_run_cleanup.clean(app.runs, now=time.time() + 30 * DAY))
        return real(run_dir, **k)
    monkeypatch.setattr(app_launch, "launch", fake)
    app.result = b'{"ok": true}'
    assert app.run().ok
    assert during == [{"identities": 0, "removed": 0, "failed": 0}] and app.seen == [True]
    assert app_run_cleanup.clean(app.runs, now=time.time() + 30 * DAY)["removed"] == 1


# ------------------------------------------------------------- the clean pass

def folder(root: Path, days: float = 0, *, marked=True, slug="demo", n=0, identity=True) -> Path:
    d = root / f"{slug}-{int(time.time() - days * DAY)}-{n:08x}"
    (d / "scratch").mkdir(parents=True)
    (d / "script.py").write_text("x")
    if identity:
        (d / "identity.json").write_text("{}")
    if marked:
        os.setxattr(d, app_run_cleanup.HELD, b"1")
    return d


@pytest.fixture()
def root(tmp_path):
    r = tmp_path / "app-runs"
    r.mkdir()
    return r


def test_a_dead_runs_credential_is_deleted_and_its_folder_kept(root):
    d = folder(root)
    assert app_run_cleanup.clean(root)["identities"] == 1
    assert not (d / "identity.json").exists() and (d / "script.py").exists()


def test_a_live_run_in_another_process_is_left_alone_until_it_dies(root):
    d = folder(root, 30, marked=False)
    code = (f"import sys; sys.path.insert(0, {str(REPO)!r})\n"
            "from pathlib import Path\nfrom neo.domain import app_run_cleanup as c\n"
            f"fd = c.hold(Path({str(d)!r})); assert fd is not None\n"
            "print('held', flush=True); sys.stdin.read()")
    p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "held"
        assert app_run_cleanup.clean(root) == {"identities": 0, "removed": 0, "failed": 0}
        assert (d / "identity.json").exists()
    finally:
        p.kill()
        p.wait(10)
    assert app_run_cleanup.clean(root)["removed"] == 1 and not d.exists()


def test_a_folder_with_no_mark_counts_as_live_for_a_day(root):
    new, old = folder(root, 0.5, marked=False), folder(root, 2, marked=False)
    app_run_cleanup.clean(root)
    assert (new / "identity.json").exists() and not (old / "identity.json").exists()


def test_a_lock_that_cannot_be_taken_counts_as_live(root, monkeypatch):
    d = folder(root, 30)

    def no(*a):
        raise OSError("no locks here")
    monkeypatch.setattr(fcntl, "flock", no)
    assert app_run_cleanup.hold(d) is None
    assert app_run_cleanup.clean(root)["removed"] == 0 and (d / "identity.json").exists()


def test_only_run_folders_past_their_time_are_deleted(root):
    old, young = folder(root, 14.1), folder(root, 13.9)
    odd = [root / "notes", root / "demo-1-00000000", root / f"demo-{int(time.time()) - 90 * DAY}-zz"]
    for o in odd:
        o.mkdir()
        (o / "keep").write_text("x")
    plain = root / f"file-{int(time.time()) - 90 * DAY}-00000000"
    plain.write_text("x")
    assert app_run_cleanup.clean(root)["removed"] == 1
    assert not old.exists() and young.exists() and plain.exists()
    assert all((o / "keep").exists() for o in odd)


def test_a_pass_is_bounded_and_takes_the_oldest_first(root, monkeypatch):
    dirs = [folder(root, 20 + n, n=n) for n in range(5)]
    monkeypatch.setattr(app_run_cleanup, "MAX_REMOVED", 2)
    assert app_run_cleanup.clean(root)["removed"] == 2
    assert [d.exists() for d in dirs] == [True, True, True, False, False]
    monkeypatch.setattr(app_run_cleanup, "MAX_SECS", -1)
    assert app_run_cleanup.clean(root)["removed"] == 0


def test_links_are_never_followed(root, tmp_path):
    out = tmp_path / "outside"
    (out / "sub").mkdir(parents=True)
    out.chmod(0o755)
    for f in ("identity.json", "sub/x"):
        (out / f).write_text("x")
    link = root / f"link-{int(time.time()) - 90 * DAY}-00000000"
    link.symlink_to(out)
    d = folder(root, 90, identity=False)
    (d / "scratch" / "dir").symlink_to(out)
    (d / "identity.json").symlink_to(out / "identity.json")
    assert app_run_cleanup.clean(root)["removed"] == 1
    assert not d.exists() and link.is_symlink() and mode(out) == 0o755
    assert sorted(p.name for p in out.iterdir()) == ["identity.json", "sub"]
    assert (out / "sub" / "x").exists()
    # A root that is itself a link is not entered either.
    alias = tmp_path / "alias"
    alias.symlink_to(root)
    folder(root, 90, n=1)
    assert app_run_cleanup.clean(alias)["removed"] == 0


def test_a_folder_that_cannot_be_deleted_does_not_stop_the_rest(root, monkeypatch):
    bad, good = folder(root, 40, n=1), folder(root, 30, n=2)
    real = app_run_cleanup.shutil.rmtree

    def rm(name, **k):
        if name == bad.name:
            raise RecursionError
        real(name, **k)
    monkeypatch.setattr(app_run_cleanup.shutil, "rmtree", rm)
    out = app_run_cleanup.clean(root)
    assert (out["removed"], out["failed"]) == (1, 1) and bad.exists() and not good.exists()


# ------------------------------------------------------------ the startup hook

def hook():
    from neo.web.app import create_app
    return next((h for h in create_app().router.on_startup
                 if h.__name__ == "_start_app_run_cleanup"), None)


def wait(cond) -> bool:
    end = time.monotonic() + 10
    while time.monotonic() < end and not cond():
        time.sleep(0.02)
    return cond()


def test_startup_cleans_without_the_launcher(root, tmp_path, monkeypatch):
    monkeypatch.setattr(app_launch, "LAUNCHER", tmp_path / "missing")
    monkeypatch.setattr(app_runner, "RUNS_ROOT", root)
    d, old = folder(root), folder(root, 20)
    for p in (root, d, old):
        p.chmod(0o755)
    h = hook()
    assert h is not None, "nothing cleans the run folders at startup"
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    asyncio.run(h())
    assert wait(lambda: not old.exists())
    assert mode(d) == 0o700 and mode(root) == (0o711 if os.geteuid() == 0 else 0o700)
    assert not (d / "identity.json").exists()


def test_startup_neither_waits_nor_fails(root, monkeypatch):
    began = []

    def slow(r):
        began.append(r)
        time.sleep(3)
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(app_run_cleanup, "clean", slow)
    h = hook()
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    t = time.monotonic()
    asyncio.run(h())
    assert time.monotonic() - t < 1 and wait(lambda: bool(began))

    def no(r):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(app_run_cleanup, "start", no)
    asyncio.run(h())


def test_the_standby_copy_does_not_clean(monkeypatch):
    h = hook()
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("NEO_WEB_STANDBY", "1")
    monkeypatch.setattr(app_run_cleanup, "start", lambda r: pytest.fail("started"))
    asyncio.run(h())


def test_no_run_root_is_not_an_error_and_makes_none(tmp_path):
    assert app_run_cleanup.clean(tmp_path / "none")["removed"] == 0
    assert not (tmp_path / "none").exists()
