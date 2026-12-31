"""Whose data a service app finds in the folder of its name.

Deleting an app leaves its data on the server, and anyone may register the name
again. Twice a fix for that failed on a real server by a route its tests had not
thought of, so these tests go through every state a name can be in, with the
real install, start, restart, remove and delete; only systemd is pretended."""
from __future__ import annotations

import contextlib
import io
import json
import os
import pwd
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from neo.web.tests.test_app_service_delete import (  # noqa: F401 — oa, svc: fixtures
    APP, EGRESS, NEW, OLD, SLUG, SPEC, Systemd, oa, svc)

ROOT = Path(__file__).resolve().parents[3]
NOW = int(time.time())
LONG_AGO, INSTALLED = NOW - 9000, NOW - 5000


class World(Systemd):
    """A server, seen by root, by Neo's own account ("neo"), or by that account
    where it may also write unit files ("neo+systemd")."""

    def __init__(self, oa, svc, tmp_path):
        super().__init__(tmp_path / "units")
        self.dir.mkdir()
        self.oa, self.svc = oa, svc
        self.who, self.loaded, self.up, self.starts = "root", {}, set(), 0
        self.link = svc.state_dir(SLUG)
        self.private = self.link.parent / "private"
        self.real = self.private / self.link.name
        self.lie = lambda shown: shown      # what goes wrong while systemd is asked

    # --- systemd, which is root whoever asks
    def _look(self, unit):
        got, ok = self.loaded.get(unit, {}), True
        mode = self.private.stat().st_mode if self.private.exists() else None
        if mode is not None:
            self.private.chmod(0o700)
        try:
            for ln in got.get("asserts", []):
                kind, path = ln.split("=", 1)
                want = not path.startswith("!")
                is_ = {"AssertPathExists": os.path.exists, "AssertPathIsDirectory": os.path.isdir,
                       "AssertPathIsSymbolicLink": os.path.islink}[kind](path.lstrip("!"))
                ok = ok and is_ is want
        finally:
            if mode is not None:
                self.private.chmod(mode)
        got["AssertResult"] = "yes" if ok else "no"
        got["AssertTimestampMonotonic"] = str(time.monotonic_ns())
        return ok

    def _sudo(self, argv, *, stdin=None):
        unit = Path(argv[-1]).name
        if self.who == "neo":
            self.calls.append(" ".join(argv[1:]))
            return subprocess.CompletedProcess(argv, 1, "", "sudo: a password is required")
        if argv[1] == "daemon-reload":
            for f in self.dir.glob("*look-for*"):
                body = f.read_text().splitlines()
                self.loaded[f.name] = {
                    "Description": next(x for x in body if x.startswith("Desc")).split("=", 1)[1],
                    "asserts": [x for x in body if x.startswith("Assert")],
                    "AssertResult": "no", "AssertTimestampMonotonic": "0"}
        if "look-for" in unit and argv[1] == "restart":
            if not self._look(unit):
                return subprocess.CompletedProcess(argv, 1, "", "")
            self.up.add(unit)
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "look-for" in unit and argv[1] == "stop":
            self.loaded.pop(unit, None)         # forgotten once it has ended
            self.up.discard(unit)
            return subprocess.CompletedProcess(argv, 0, "", "")
        # A running app is restarted with a sidecar it requires.
        if argv[1] == "restart" and unit == EGRESS and self.units.get(APP, {}).get(
                "ActiveState") == "active":
            self.starts += 1
        if argv[1] in ("start", "restart") and unit == APP:
            self.starts += 1
        return super()._sudo(argv, stdin=stdin)

    def _run(self, argv, **k):
        if "look-for" in argv[-1]:
            got = self.lie(dict(self.loaded.get(argv[-1], {})))
            return subprocess.CompletedProcess(
                argv, 0, "".join(f"{a}={b}\n" for a, b in got.items() if a != "asserts"), "")
        return super()._run(argv, **k)

    # --- what people and administrators do
    def as_(self, who):
        self.who = who
        if self.private.exists():
            self.private.chmod(0o700 if who == "root" else 0)

    def register(self, who, at):
        self.oa.add_app(dict(SPEC), created_by=who)
        self.sql("UPDATE org_apps SET created_at = ? WHERE slug = ?", at, SLUG)
        self.oa._bump_registry_cache()

    def install(self):
        """Installed by root, long ago, and it wrote data."""
        self.svc.install(SLUG)
        self.svc.start(SLUG, wait=False)
        self.real.mkdir(parents=True, exist_ok=True)
        (self.real / "data.db").write_text("blair's secret")
        if not self.link.is_symlink():
            self.link.symlink_to(self.real)
        for f in self.dir.iterdir():
            os.utime(f, (INSTALLED, INSTALLED))

    def before_claims(self, note_for=None):
        """As the release before this one left it."""
        self.sql("DROP TRIGGER IF EXISTS app_service_data_outdated_2")
        self.sql("DROP TABLE IF EXISTS app_service_data")
        if note_for:
            self.sql("CREATE TABLE IF NOT EXISTS app_service_state_left (slug TEXT PRIMARY KEY,"
                     " owner TEXT NOT NULL, removed_at INTEGER NOT NULL)")
            self.sql("INSERT OR REPLACE INTO app_service_state_left VALUES (?,?,1)",
                     SLUG, note_for)

    def wipe(self):
        shutil.rmtree(self.real)
        self.link.unlink()

    def sql(self, q, *a):
        conn = self.oa._conn()
        try:
            rows = [tuple(r) for r in conn.execute(q, a).fetchall()]
            conn.commit()
            self.oa._bump_registry_cache()
            return rows
        finally:
            conn.close()

    def everything(self):
        conn = self.oa._conn()
        try:
            dump = list(conn.iterdump())
        finally:
            conn.close()
        units = {f.name: f.read_text() for f in self.dir.iterdir() if "look-for" not in f.name}
        return dump, units, sorted(map(str, Path(self.svc.SERVICE_ROOT).rglob("*"))), \
            json.loads(json.dumps(self.units))

    def may(self, what):
        """Try it. A refusal must have changed nothing at all."""
        was = self.everything()
        try:
            done = what()
            if done.get("ok", True):
                return True
        except ValueError:
            pass
        assert self.everything() == was, "a refusal left something behind"
        return False


@pytest.fixture()
def w(oa, svc, monkeypatch, tmp_path):
    import types
    if os.geteuid() == 0:
        pytest.skip("root can always look")
    s = World(oa, svc, tmp_path)
    monkeypatch.setattr(svc, "UNIT_DIR", s.dir)
    monkeypatch.setattr(svc, "_sudo", s._sudo)
    monkeypatch.setattr(svc, "subprocess", types.SimpleNamespace(
        **{**vars(subprocess), "run": s._run}))
    monkeypatch.setattr(svc, "wait_healthy", lambda *a, **k: {"ok": True, "ms": 1})
    monkeypatch.setattr(svc, "export_files", lambda slug: svc.releases_root(slug).mkdir(
        parents=True, exist_ok=True))
    monkeypatch.setattr(svc, "ensure_image", lambda *a, **k: None)
    monkeypatch.setattr(os, "geteuid", lambda: 0 if s.who == "root" else 1000)
    # Root may work as Neo's account and be root again; whoever runs the tests may not.
    for call in ("setgroups", "setegid", "seteuid"):
        monkeypatch.setattr(os, call, lambda _: None)
    yield s
    s.as_("root")


# --- every state of a name ---------------------------------------------------


def _nothing(w):
    w.register(NEW, NOW)


def _nothing_but_other_apps(w):
    w.private.mkdir(parents=True)
    w.register(NEW, NOW)


def _installed(w):
    w.register(OLD, LONG_AGO)
    w.install()


def _handed_over(w):
    _installed(w)
    w.sql("UPDATE org_apps SET owner_email = ? WHERE slug = ?", NEW, SLUG)


def _stopped(w):
    _installed(w)
    for u in w.units.values():
        u.update(ActiveState="inactive", UnitFileState="disabled")


def _taken_down(w):
    _installed(w)
    w.svc.remove(SLUG)


def _link_missing(w):
    _installed(w)
    w.link.unlink()


def _deleted(w):
    _installed(w)
    assert w.oa.remove_app(SLUG)


def _deleted_by_its_new_owner(w):
    _handed_over(w)
    assert w.oa.remove_app(SLUG)


def _then(state, who, more=lambda w: None):
    def build(w):
        state(w)
        w.register(who, NOW)
        more(w)
    return build


def _early(state, note_for=None):
    def build(w):
        state(w)
        w.before_claims(note_for)
    return build


def _lost(w):
    """Deleted by a release that noted nothing, or by hand."""
    _installed(w)
    w.svc.take_down(SLUG, {})
    w.sql("DELETE FROM org_apps WHERE slug = ?", SLUG)
    shutil.rmtree(w.svc.releases_root(SLUG))


def _lost_early(note_for=None):
    return _early(_lost, note_for)


def _only_private(w):
    w.link.unlink()
    for f in w.dir.iterdir():
        f.unlink()


def _a_port(w):
    """An attempt that failed after it had been given a port: fault 1."""
    w.sql("UPDATE org_apps SET spec_json = json_set(spec_json, '$.port', 18555)")


def _nobodys(w):
    _installed(w)
    w.sql("UPDATE org_apps SET owner_email = '', created_by = ''")
    if w.sql("SELECT 1 FROM sqlite_master WHERE name = 'app_service_data'"):
        w.sql("UPDATE app_service_data SET registration = ?", f"|{LONG_AGO}")
    w.oa.remove_app(SLUG)


def _nobody_again(w):
    w.sql("UPDATE org_apps SET owner_email = '', created_by = ''")


YES, NO = (True, True, True), (False, False, False)
SEEN = (True, False, True)      # allowed for whoever can look
# name: (how it came about, may root / neo / neo+systemd install it,
#        may it be started and restarted without that)
STATES = {
    "1 nothing": (_nothing, YES, False),
    "2 nothing of this name": (_nothing_but_other_apps, SEEN, False),
    "3 installed": (_installed, YES, True),
    "3 handed over": (_handed_over, YES, True),
    "3 stopped": (_stopped, YES, True),
    "3 taken down": (_taken_down, YES, True),
    "3 link missing": (_link_missing, YES, True),
    "4 same person again": (_then(_deleted, OLD), YES, False),
    "4 handed over, deleted, the new owner again":
        (_then(_deleted_by_its_new_owner, NEW), YES, False),
    "5 handed over, deleted, the first owner again":
        (_then(_deleted_by_its_new_owner, OLD), NO, False),
    "5 another person": (_then(_deleted, NEW), NO, False),
    "5 another person, link gone": (_then(_deleted, NEW, lambda w: w.link.unlink()), NO, False),
    "5 another person, only private/ left": (_then(_deleted, NEW, _only_private), NO, False),
    "5 another person, with a port": (_then(_deleted, NEW, _a_port), NO, False),
    "5 another person, only the link left":
        (_then(_deleted, NEW, lambda w: shutil.rmtree(w.real)), NO, False),
    "6 another person, data deleted": (_then(_deleted, NEW, World.wipe), SEEN, False),
    "7 nobody's": (_then(_nobodys, NEW), NO, False),
    "7 nobody's, again nobody's": (_then(_nobodys, NEW, _nobody_again), NO, False),
    "8 record removed by hand": (_then(_lost, NEW), NO, False),
    "8 record removed by hand, same person": (_then(_lost, OLD), NO, False),
    "9 before claims": (_early(_installed), YES, True),
    "9 before claims, handed over": (_early(_handed_over), YES, True),
    "9 before claims, stopped": (_early(_stopped), YES, True),
    "9 before claims, taken down": (_early(_taken_down), YES, True),
    "9 before claims, link missing": (_early(_link_missing), YES, True),
    "9 before claims, note for someone else": (_early(_handed_over, OLD), YES, True),
    "10 deleted before claims": (_then(_lost_early(), NEW), NO, False),
    "10 deleted before claims, same person": (_then(_lost_early(), OLD), NO, False),
    "11 deleted before claims, only private/ left":
        (_then(_lost_early(), NEW, _only_private), NO, False),
    "12 deleted before claims, with a port": (_then(_lost_early(), NEW, _a_port), NO, False),
    "12 the same, only private/ left":
        (_then(_lost_early(), NEW, lambda w: (_a_port(w), _only_private(w))), NO, False),
    "13 deleted before claims, note for whoever asks":
        (_then(_lost_early(NEW), NEW, _a_port), NO, False),
    "14 only an old unit file": (_then(_lost_early(), NEW, World.wipe), SEEN, False),
}
WHO = ("root", "neo", "neo+systemd")


@pytest.mark.parametrize("who", WHO)
@pytest.mark.parametrize("state", STATES)
def test_who_may_use_the_data(w, state, who):
    build, install, runs = STATES[state]
    build(w)
    w.as_(who)
    acts = who != "neo"                     # without sudo nothing can be started
    port = w.oa.service_port(SLUG)
    if acts:
        if port:
            assert w.may(lambda: w.svc.restart(SLUG, wait=False)) is runs
        assert w.may(lambda: w.svc.start(SLUG, wait=False)) is (runs and bool(port))
        if port:
            assert w.may(lambda: w.svc._bounce(SLUG, w.oa.get_spec(SLUG), port=port)) is runs
    may = install[WHO.index(who)]
    from neo.domain import app_leftovers
    if acts:
        assert w.may(lambda: w.svc.install(SLUG)) is may
        assert w.may(lambda: w.svc.restart(SLUG, wait=False)) is may
        assert w.may(lambda: w.svc.start(SLUG, wait=False)) is may
    elif may:
        app_leftovers.claim_data(SLUG)      # it stops later, at the unit files
        app_leftovers.own_data(SLUG)
    else:
        assert not w.may(lambda: w.svc.install(SLUG))


BOB = "drew@example.com"


@pytest.mark.parametrize("who", WHO)
@pytest.mark.parametrize("state", STATES)
def test_who_may_use_it_after_the_next_deletion(w, state, who):
    """The way a refused person came to own the data (fault 1): be refused,
    delete the app, register it again. Nobody new may get in, the person whose
    data it is may, and never someone Neo does not know to be that person."""
    build, install, runs = STATES[state]
    build(w)
    w.as_(who)
    try:
        w.svc.install(SLUG)
    except (ValueError, RuntimeError):
        pass
    owner = w.oa._owner_of(SLUG)
    w.as_("root")
    had_data = w.real.exists()
    w.oa.remove_app(SLUG)
    whose = (owner if had_data and (runs or install == YES) else
             NEW if "first owner again" in state else
             # A port that came without a claim: an older release was here since.
             OLD if state[0] == "5" and "with a port" not in state else None)
    if state.startswith(("1 ", "2 ", "6 ", "14 ")) or "only the link" in state:
        return                              # nothing there to be reached
    for again in (BOB, NEW, OLD):
        w.register(again, NOW + 5)
        w.as_(who)
        may = w.may(lambda: w.svc.install(SLUG)) if who != "neo" else None
        assert may in (None, again == whose), again
        w.as_("root")
        w.oa.remove_app(SLUG)


def test_a_service_taken_down_may_be_deleted_and_stays_its_owners(w):
    """Before claims were kept, and its port already given back."""
    _early(_taken_down)(w)
    w.oa.remove_app(SLUG)
    w.register(NEW, NOW)
    assert not w.may(lambda: w.svc.install(SLUG))
    w.oa.remove_app(SLUG)
    w.register(OLD, NOW)
    assert w.may(lambda: w.svc.install(SLUG))


# --- the faults of the staging trial, as they happened ------------------------


def test_fault_1_a_refused_person_does_not_become_the_owner(w):
    _lost_early()(w)
    w.register(NEW, NOW)
    for _ in range(2):
        w.as_("neo")
        with pytest.raises((ValueError, RuntimeError)):
            w.svc.install(SLUG)
        w.as_("root")
        assert not w.may(lambda: w.svc.install(SLUG))
        w.oa.remove_app(SLUG)
        w.register(NEW, NOW)
    assert not w.may(lambda: w.svc.install(SLUG))


def test_fault_2_a_blind_install_leaves_nothing_for_root_to_believe(w):
    _lost_early()(w)
    _only_private(w)
    w.register(NEW, NOW)
    w.as_("neo")
    with pytest.raises((ValueError, RuntimeError)):
        w.svc.install(SLUG)
    assert w.oa.service_port(SLUG) is None
    w.as_("root")
    assert not w.may(lambda: w.svc.install(SLUG))


def test_fault_2_live_an_install_without_root_asks_systemd(w):
    _lost_early()(w)
    _only_private(w)
    w.register(NEW, NOW)
    w.as_("neo+systemd")
    assert not w.may(lambda: w.svc.install(SLUG))
    assert APP not in {f.name for f in w.dir.iterdir()}


def test_fault_3_an_app_removed_installed_and_handed_over_stays_healthy(w):
    _installed(w)
    w.svc.remove(SLUG)
    w.svc.install(SLUG)
    w.sql("UPDATE org_apps SET owner_email = ? WHERE slug = ?", NEW, SLUG)
    for who in ("root", "neo+systemd"):
        w.as_(who)
        assert w.may(lambda: w.svc.restart(SLUG, wait=False))
        assert w.may(lambda: w.svc.install(SLUG))


def test_a_handed_over_app_is_its_new_owners(w):
    _early(_handed_over)(w)
    w.oa.remove_app(SLUG)
    w.register(OLD, NOW)
    assert not w.may(lambda: w.svc.install(SLUG)), "the first owner got the data back"
    w.oa.remove_app(SLUG)
    w.register(NEW, NOW)
    assert w.may(lambda: w.svc.install(SLUG))


def test_fault_4_two_installs_at_once_get_two_ports(oa, monkeypatch):
    from neo.domain import app_ports
    names = [f"svc_{i}" for i in range(6)]
    for n in names:
        oa.add_app({**SPEC, "slug": n}, created_by=OLD)
    together = threading.Barrier(len(names), timeout=20)
    monkeypatch.setattr(app_ports, "listeners", lambda: together.wait() and [] or [])
    got = {}
    ts = [threading.Thread(target=lambda n=n: got.update({n: oa.assign_service_port(n)}))
          for n in names]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert len(got) == 6 and len(set(got.values())) == 6, got
    assert {n: oa.service_port(n) for n in names} == got


def test_fault_4_a_port_written_by_another_process_counts(oa, monkeypatch):
    """That write does not reach this process's cache at once."""
    import sqlite3
    from neo.domain import app_ports
    monkeypatch.setattr(app_ports, "listeners", lambda: [])
    for n in ("svc_a", "svc_b"):
        oa.add_app({**SPEC, "slug": n}, created_by=OLD)
    oa.list_specs()
    lo = oa.SERVICE_PORT_RANGE[0]
    other = sqlite3.connect(oa._db_path())
    other.execute("UPDATE org_apps SET spec_json = json_set(spec_json, '$.port', ?)"
                  " WHERE slug = 'svc_a'", (lo,))
    other.commit()
    other.close()
    assert oa.assign_service_port("svc_b") == lo + 1


@pytest.mark.parametrize("sudo,code", [("exit 1", 1), ("exit 0", 0)])
def test_fault_5_a_failed_command_says_so_with_its_exit_code(oa, svc, tmp_path, sudo, code):
    oa.add_app(dict(SPEC), created_by=OLD)
    oa.assign_service_port(SLUG)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name in ("sudo", "systemctl"):
        (bin_ / name).write_text(f"#!/bin/sh\n{sudo}\n")
        (bin_ / name).chmod(0o755)
    if hasattr(svc, "systemd_sees_nothing_at"):
        from neo.domain import app_leftovers
        app_leftovers.claim_data(SLUG)
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    # Health is not what is tested: it says yes as soon as systemd took the job.
    run = ("import sys, neo.domain.app_service as s\n"
           "sys.argv = ['app_service', '%s', 'start']\n"
           "src = open(s.__file__).read().replace(\n"
           "  'health = wait_healthy(', 'health = {\"ok\": True, \"ms\": 1, \"url\": \"x\"} or wait_healthy(')\n"
           "g = {'__name__': '__main__', '__file__': s.__file__, '__package__': 'neo.domain'}\n"
           "exec(compile(src, s.__file__, 'exec'), g)\n" % SLUG)
    r = subprocess.run([sys.executable, "-c", run], capture_output=True, text=True,
                       timeout=60, cwd=ROOT,
                       env={**env, "PATH": f"{bin_}:{env['PATH']}", "PYTHONPATH": str(ROOT)})
    assert r.returncode == code, (r.stdout, r.stderr[-1500:])
    assert json.loads(r.stdout)["ok"] is (code == 0)


def test_fault_5_a_restart_starts_the_app_once(w):
    _installed(w)
    w.starts = 0
    assert w.svc.restart(SLUG, wait=False)["ok"]
    assert w.starts == 1
    assert w.units[APP]["ActiveState"] == w.units[EGRESS]["ActiveState"] == "active"


# --- two at once --------------------------------------------------------------


@pytest.mark.parametrize("verb", ["install", "restart"])
def test_a_name_that_changes_hands_during_an_image_build(w, monkeypatch, verb):
    _installed(w)

    def build(*a, **k):
        if w.oa._owner_of(SLUG) == OLD:
            w.oa.remove_app(SLUG)
            w.register(NEW, NOW)
            for f in w.dir.iterdir():
                f.write_text("as it was")
    monkeypatch.setattr(w.svc, "ensure_image", build)
    with pytest.raises(ValueError, match="registered again"):
        getattr(w.svc, verb)(SLUG)
    assert {f.read_text() for f in w.dir.iterdir()} == {"as it was"}
    assert not w.may(lambda: w.svc.install(SLUG))


def test_a_name_that_changes_hands_while_neo_looks(w, monkeypatch):
    from neo.domain import app_leftovers
    _nothing(w)
    real, done = app_leftovers._gone, []

    def gone(p):
        if not done:
            done.append(1)
            w.oa.remove_app(SLUG)
            w.register(OLD, NOW + 3)
        return real(p)
    monkeypatch.setattr(app_leftovers, "_gone", gone)
    with pytest.raises(ValueError, match="changed meanwhile"):
        app_leftovers.claim_data(SLUG)
    assert app_leftovers.claim_data(SLUG) == w.oa._stamp_mark(SLUG)
    assert w.oa._owner_of(SLUG) == OLD


def test_two_installs_of_one_app_at_once(w):
    from neo.domain import app_leftovers
    _nothing(w)
    got = []
    ts = [threading.Thread(target=lambda: got.append(
        (app_leftovers.claim_data(SLUG), w.oa.assign_service_port(SLUG)))) for _ in range(5)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert len(got) == 5 and len(set(got)) == 1


def test_an_edit_does_not_lose_the_port_given_meanwhile(oa, monkeypatch):
    oa.add_app(dict(SPEC), created_by=OLD)
    real, port = oa.validate_spec, []

    def validate(spec, *old):
        if not port:
            port.append(0)
            port[0] = oa.assign_service_port(SLUG)
        return real(spec, *old)
    monkeypatch.setattr(oa, "validate_spec", validate)
    oa.update_app(SLUG, {"note": "n"}, actor=OLD)
    assert port[0] and oa.service_port(SLUG) == port[0]


def test_an_edit_does_not_land_on_the_next_app_of_that_name(w, monkeypatch):
    """Its start command would run on the next owner's data."""
    _installed(w)
    w.oa.remove_app(SLUG)
    w.register(NEW, NOW)
    real, done = w.oa.validate_spec, []

    def validate(spec, *old):
        if not done:
            done.append(1)
            w.oa.remove_app(SLUG)
            w.register(OLD, NOW + 3)
        return real(spec, *old)
    monkeypatch.setattr(w.oa, "validate_spec", validate)
    with pytest.raises(ValueError, match="deleted meanwhile"):
        w.oa.update_app(SLUG, {"start_command": "node evil.js"}, actor=NEW)
    assert "evil" not in json.dumps(w.oa.get_spec(SLUG))


def test_an_app_without_a_creator_can_be_edited(oa):
    oa.add_app(dict(SPEC), created_by=OLD)
    conn = oa._conn()
    conn.execute("UPDATE org_apps SET created_by = NULL, created_at = 0")
    conn.commit()
    conn.close()
    oa._bump_registry_cache()
    assert oa.update_app(SLUG, {"note": "n"}, actor=OLD)["note"] == "n"


# --- back to an older release, and forward again ------------------------------


def _older_release_installs(w, who, at):
    """It registers and installs, and knows nothing of claims."""
    w.register(who, at)
    _a_port(w)
    for f in (APP, EGRESS):
        (w.dir / f).write_text("x")
        os.utime(w.dir / f, (at + 5, at + 5))
    w.real.mkdir(parents=True, exist_ok=True)
    (w.real / "data.db").write_text(f"{who}'s")


def _older_release_deletes(w):
    w.svc.take_down(SLUG, {})
    w.sql("DELETE FROM org_apps WHERE slug = ?", SLUG)


def test_a_claim_from_before_a_rollback_opens_nobody_elses_data(w):
    w.register(NEW, LONG_AGO - 100)
    w.svc.install(SLUG)
    w.oa.remove_app(SLUG)
    _older_release_installs(w, OLD, LONG_AGO)
    _older_release_deletes(w)
    w.register(NEW, NOW)
    assert not w.may(lambda: w.svc.install(SLUG))


def test_an_app_from_a_rollback_stays_healthy(w):
    _deleted(w)
    _older_release_installs(w, OLD, NOW - 50)
    assert w.may(lambda: w.svc.restart(SLUG, wait=False))
    assert w.may(lambda: w.svc.install(SLUG))
    w.oa.remove_app(SLUG)
    w.register(NEW, NOW)
    assert not w.may(lambda: w.svc.install(SLUG))


def test_records_that_are_not_json_can_still_be_written(w):
    _installed(w)
    w.sql("UPDATE org_apps SET spec_json = 'broken'")
    w.sql("UPDATE org_apps SET spec_json = ?", json.dumps({**SPEC, "port": 18555}))
    assert w.sql("SELECT registration FROM app_service_data") == [(f"{OLD}|{LONG_AGO}",)]


@pytest.mark.parametrize("after", [0, 0.3, 1.2])
def test_installed_in_the_second_it_was_registered(w, after):
    _installed(w)
    w.before_claims()
    for f in w.dir.iterdir():
        os.utime(f, (LONG_AGO + after, LONG_AGO + after))
    assert w.may(lambda: w.svc.restart(SLUG, wait=False))
    assert w.may(lambda: w.svc.install(SLUG))


# --- asking systemd -----------------------------------------------------------


@pytest.mark.parametrize("lie,allowed", [
    (lambda s: s, True),
    (lambda s: {**s, "AssertResult": "no"}, False),
    (lambda s: {**s, "Description": "someone else's question"}, False),
    (lambda s: {**s, "AssertTimestampMonotonic": "7"}, False),
    (lambda s: {**s, "AssertTimestampMonotonic": ""}, False),
    (lambda s: {}, False)])
def test_only_a_clear_answer_to_this_question_counts(w, lie, allowed):
    _nothing_but_other_apps(w)
    w.as_("neo+systemd")
    w.lie = lie
    assert w.may(lambda: w.svc.install(SLUG)) is allowed


def test_another_apps_question_in_between_is_asked_again(w):
    _nothing_but_other_apps(w)
    w.as_("neo+systemd")
    seen = []

    def lie(shown):
        seen.append(1)
        return {**shown, "Description": "other"} if len(seen) <= 2 else shown
    w.lie = lie
    assert w.may(lambda: w.svc.install(SLUG)) and len(seen) > 2


def test_the_check_does_not_stay_up(w):
    """A restore of Neo refuses while any of its units is active."""
    _nothing_but_other_apps(w)
    w.as_("neo+systemd")
    assert w.may(lambda: w.svc.install(SLUG))
    assert not w.up
    body = next(w.dir.glob("*look-for*")).read_text()
    assert "RemainAfterExit=yes" in body and "[Install]" not in body


def test_the_check_does_not_stay_up_after_an_error(w, monkeypatch):
    _nothing_but_other_apps(w)
    w.as_("neo+systemd")
    real = w._sudo

    def sudo(argv, *, stdin=None):
        got = real(argv, stdin=stdin)
        if argv[1] == "restart":
            assert w.up
            raise subprocess.TimeoutExpired(argv, 1)
        return got
    monkeypatch.setattr(w.svc, "_sudo", sudo)
    assert not w.may(lambda: w.svc.install(SLUG))
    assert not w.up


def test_a_check_that_another_install_ended_is_asked_again(w, monkeypatch):
    _nothing_but_other_apps(w)
    w.as_("neo+systemd")
    real, ended = w._sudo, []

    def sudo(argv, *, stdin=None):
        got = real(argv, stdin=stdin)
        if argv[1] == "restart" and "look-for" in argv[-1] and not ended:
            ended.append(1)
            w.loaded[argv[-1]].update(AssertResult="no", AssertTimestampMonotonic="0")
        return got
    monkeypatch.setattr(w.svc, "_sudo", sudo)
    assert w.may(lambda: w.svc.install(SLUG)) and ended


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="no systemd here")
def test_real_systemd_reads_the_question_as_meant(w, tmp_path):
    """Its own evaluation of the very lines Neo writes, for each kind of trace."""
    _nothing_but_other_apps(w)
    w.as_("neo+systemd")
    w.svc.systemd_sees_nothing_at([w.link, w.real])
    lines = [ln for ln in next(w.dir.glob("*look-for*")).read_text().splitlines()
             if ln.startswith("Assert")]
    w.as_("root")

    def yes():
        r = subprocess.run(["systemd-analyze", "condition", *lines],
                           capture_output=True, text=True)
        if "Asserts" not in r.stdout + r.stderr:
            pytest.skip("this systemd cannot evaluate them here")
        return r.returncode == 0
    assert yes()
    w.real.mkdir()
    assert not yes()
    w.link.symlink_to(w.real)
    assert not yes()
    w.real.rmdir()
    assert not yes()                        # a link to nothing
    w.link.unlink()
    w.private.rmdir()
    assert not yes()                        # looked in the wrong place


def _notes(w):
    """What the release before claims decides by: whose data a name holds."""
    if not w.sql("SELECT 1 FROM sqlite_master WHERE name = 'app_service_state_left'"):
        return []
    return w.sql("SELECT slug, owner FROM app_service_state_left")


def test_the_older_release_is_told_whose_data_a_deleted_app_left(w):
    _installed(w)
    w.before_claims(NEW)                        # and an outdated note is corrected
    w.sql("UPDATE app_service_state_left SET removed_at = ?", NOW)
    w.oa.remove_app(SLUG)
    assert _notes(w) == [(SLUG, OLD)]


def test_the_older_release_is_told_nothing_false_about_a_healthy_app(w):
    w.register(OLD, LONG_AGO)
    w.before_claims(NEW)                        # deleted, and wiped since
    assert w.may(lambda: w.svc.install(SLUG))
    assert _notes(w) == []


def _unit_written_after_the_deletion(w):
    """An older release's restart was still busy when the app was deleted."""
    _installed(w)
    w.svc.take_down(SLUG, {})
    w.sql("DELETE FROM org_apps WHERE slug = ?", SLUG)
    w.before_claims(OLD)


@pytest.mark.parametrize("person", [NEW, OLD])
def test_a_deleted_apps_unit_file_is_not_the_next_apps(w, person):
    _unit_written_after_the_deletion(w)
    w.register(person, INSTALLED - 100)
    assert w.may(lambda: w.svc.install(SLUG)) is (person == OLD)


def test_an_outdated_note_does_not_stop_a_handed_over_app(w):
    _handed_over(w)
    w.before_claims(OLD)
    assert w.may(lambda: w.svc.restart(SLUG, wait=False))
    assert w.may(lambda: w.svc.install(SLUG))


# --- moved from an older account ----------------------------------------------


def _on_the_older_account(w, text, unit_at):
    data = w.private / f"older-app-{SLUG}"
    data.mkdir(parents=True)
    (data / "data.db").write_text(text)
    link = w.link.parent / data.name
    if not link.is_symlink():
        link.symlink_to(data)
    unit = w.dir / f"older-app-{SLUG}.service"
    unit.unlink(missing_ok=True)
    if unit_at:
        unit.write_text("x")
        os.utime(unit, (unit_at, unit_at))
    return data


@contextlib.contextmanager
def _started_by_root(w, monkeypatch, units):
    """A process of root's that may act as another account and be root again, as
    the kernel has it: only the real user id stays. The script gives NEO_USER.
    Acting as Neo it cannot look into root's folders, yet its ``sudo`` works."""
    def seteuid(uid):
        w.as_("neo+systemd" if uid else "root")
        units.chmod(0 if uid else 0o700)
    with monkeypatch.context() as m:
        m.setenv("NEO_USER", pwd.getpwuid(os.getuid()).pw_name)
        m.setattr(os, "getuid", lambda: 0)
        m.setattr(os, "setgroups", lambda ids: None)
        m.setattr(os, "setegid", lambda gid: None)
        m.setattr(os, "seteuid", seteuid)
        try:
            yield
        finally:
            seteuid(0)


def _cutover(w, monkeypatch, saved="/nonexistent"):
    """The script's own code of this step, in its order. ``saved``: where it put
    the older account's unit files that had one of this release's names."""
    script = (ROOT / "neo/install/legacy_cutover_root.sh").read_text()
    monkeypatch.setenv("NEO_CUTOVER_OLD_USER", "older")
    monkeypatch.setenv("NEO_CUTOVER_NO_APP_START", "0")
    units = Path(saved)
    if not (units / "own").is_dir():        # sort them as the script does
        units = Path(tempfile.mkdtemp(dir=w.dir.parent))
        for name, files in (("own", Path(saved).glob("neo-app-*.service")),
                            ("left", w.dir.glob("neo-app-*.service"))):
            (units / name).mkdir()
            for f in files:
                if not (units / "own" / f.name).exists():
                    shutil.copy2(f, units / name)
    monkeypatch.setenv("NEO_CUTOVER_UNITS", str(units))

    def python(name):
        if f"<<'{name}'\n" in script:
            code = script.split(f"<<'{name}'\n")[1].split(f"\n{name}\n")[0]
            with contextlib.redirect_stdout(io.StringIO()) as out, _started_by_root(
                    w, monkeypatch, units):
                exec(compile(code, name, "exec"), {"__name__": name})
            return out.getvalue()
    copy = script[script.index('for d in "$STATE_ROOT"/"$OLD_USER"-app-*'):]
    copy = copy[:copy.index("\ndone\n") + 6]
    if "<<'PYDATA'" in script:
        assert script.index("<<'PYDATA'") < script.index(copy) < script.index("<<'PY2'")
    theirs = python("PYDATA") or ""
    subprocess.run(["bash", "-euc", copy], check=True, capture_output=True, env={
        **os.environ, "STATE_ROOT": str(w.link.parent), "OLD_USER": "older",
        "MODE": "cutover", "THEIRS": theirs})
    return python("PY2")


@pytest.mark.parametrize("unit_at,allowed", [(INSTALLED, True), (LONG_AGO - 50, False),
                                             (None, False)])
def test_an_app_moved_from_an_older_account(w, monkeypatch, unit_at, allowed):
    w.register(OLD, LONG_AGO)
    _a_port(w)
    _on_the_older_account(w, "blair's", unit_at)
    _cutover(w, monkeypatch)
    assert (w.dir / APP).exists() is allowed
    assert (w.starts == 1) is allowed
    assert w.may(lambda: w.svc.restart(SLUG, wait=False)) is allowed
    assert (w.real / "data.db").read_text() == "blair's"
    if allowed:
        _cutover(w, monkeypatch)            # run again
        assert (w.real / "data.db").read_text() == "blair's"
        assert w.may(lambda: w.svc.restart(SLUG, wait=False))


def test_an_archived_app_is_moved_too(w, monkeypatch):
    w.register(OLD, LONG_AGO)
    _a_port(w)
    w.oa.set_archived(SLUG, True, actor=OLD)
    _on_the_older_account(w, "blair's", INSTALLED)
    _cutover(w, monkeypatch)
    assert not (w.dir / APP).exists()
    w.oa.set_archived(SLUG, False, actor=OLD)
    assert w.may(lambda: w.svc.install(SLUG))


def test_moved_back_and_moved_again_under_another_owner(w, monkeypatch):
    """The first move's copy is still there, and is not the new owner's."""
    w.register(OLD, LONG_AGO)
    _a_port(w)
    data = _on_the_older_account(w, "blair's", INSTALLED)
    _cutover(w, monkeypatch)
    for f in (APP, EGRESS):
        os.utime(w.dir / f, (INSTALLED + 10, INSTALLED + 10))
    # The database of the older account is the one that counts again.
    w.units.clear()
    w.before_claims()
    w.sql("DELETE FROM org_apps")
    shutil.rmtree(data)
    w.register(NEW, NOW - 500)
    _a_port(w)
    _on_the_older_account(w, "their own", NOW - 400)
    w.starts = 0
    _cutover(w, monkeypatch)
    assert w.starts == 1
    assert (w.real / "data.db").read_text() == "their own"
    aside = [f for f in w.private.glob("*set-aside*")]
    assert [(f / "data.db").read_text() for f in aside] == ["blair's"]


def test_moved_back_and_moved_again_brings_the_newer_data(w, monkeypatch):
    w.register(OLD, LONG_AGO)
    _a_port(w)
    data = _on_the_older_account(w, "first", INSTALLED)
    _cutover(w, monkeypatch)
    w.units.clear()
    w.before_claims()
    (data / "data.db").write_text("written since")
    _cutover(w, monkeypatch)
    assert (w.real / "data.db").read_text() == "written since"
    assert [(f / "data.db").read_text() for f in w.private.glob("*set-aside*")] == ["first"]
    assert w.may(lambda: w.svc.restart(SLUG, wait=False))


@pytest.mark.parametrize("unit_at,allowed", [(INSTALLED, True), (LONG_AGO - 50, False)])
@pytest.mark.parametrize("older_name_too", [False, True])
def test_an_older_account_that_used_this_name_already(w, monkeypatch, tmp_path, unit_at,
                                                      allowed, older_name_too):
    """The script removed that unit file and saved it. The data stays put."""
    w.register(OLD, LONG_AGO)
    w.install()
    w.before_claims()
    w.units.clear()
    saved = tmp_path / "saved"
    saved.mkdir()
    for f in w.dir.glob("neo-*"):
        shutil.move(f, saved / f.name)
    os.utime(saved / APP, (unit_at, unit_at))
    if older_name_too:
        _on_the_older_account(w, "outdated", LONG_AGO - 50)
    _cutover(w, monkeypatch, saved)
    assert (w.real / "data.db").read_text() == "blair's secret"
    assert w.may(lambda: w.svc.restart(SLUG, wait=False)) is allowed


@pytest.mark.parametrize("this_name_already", [False, True])
def test_the_move_heeds_the_older_accounts_note(w, monkeypatch, tmp_path, this_name_already):
    """There a restart wrote the unit file of an app that was deleted meanwhile."""
    w.register(NEW, INSTALLED - 100)
    w.before_claims(OLD)
    saved = tmp_path / "saved"
    saved.mkdir()
    if this_name_already:
        w.real.mkdir(parents=True)
        (w.real / "data.db").write_text("blair's")
        w.link.symlink_to(w.real)
        (saved / APP).write_text("x")
        os.utime(saved / APP, (INSTALLED, INSTALLED))
    else:
        _on_the_older_account(w, "blair's", INSTALLED)
    _cutover(w, monkeypatch, saved)
    assert w.starts == 0
    assert not w.may(lambda: w.svc.install(SLUG))


def test_what_a_first_move_installed_proves_nothing_in_the_second(w, monkeypatch):
    """The first was done by an older release, which gave a deleted app's data away."""
    w.register(NEW, LONG_AGO)
    _on_the_older_account(w, "blair's", LONG_AGO - 50)
    w.real.mkdir()
    (w.real / "data.db").write_text("blair's")
    for f in (APP, EGRESS):
        (w.dir / f).write_text("x")
        os.utime(w.dir / f, (INSTALLED, INSTALLED))
    _cutover(w, monkeypatch)
    assert w.starts == 0
    assert not w.may(lambda: w.svc.install(SLUG))


@pytest.mark.parametrize("archived", [True, False])
@pytest.mark.parametrize("kind", ["service", "app"])
def test_a_name_someone_else_used_between_two_moves(w, monkeypatch, archived, kind):
    """After the first move the app was deleted and the name taken. Then back:
    in the older account's database it is the first person's, never installed."""
    if kind == "app":
        w.oa.add_app({"slug": SLUG, "display_name": "Acme", "kind": "app",
                      "identity_mode": "org"}, created_by=OLD)
        w.sql("UPDATE org_apps SET created_at = ? WHERE slug = ?", LONG_AGO, SLUG)
    else:
        w.register(OLD, LONG_AGO)
    if archived:
        w.oa.set_archived(SLUG, True, actor=OLD)
    w.real.mkdir(parents=True)
    (w.real / "data.db").write_text("casey's")
    w.link.symlink_to(w.real)
    for f in (APP, EGRESS):
        (w.dir / f).write_text("x")
        os.utime(w.dir / f, (INSTALLED, INSTALLED))
    _cutover(w, monkeypatch)
    if archived:
        w.oa.set_archived(SLUG, False, actor=OLD)
    w.oa.add_app(dict(SPEC), created_by=OLD)    # now a service, if it was not
    assert w.may(lambda: w.svc.install(SLUG))
    assert w.may(lambda: w.svc.start(SLUG, wait=False))
    assert not (w.real / "data.db").exists()
    aside = list(w.private.glob("*set-aside*"))
    assert [(f / "data.db").read_text() for f in aside] == ["casey's"]


def test_an_app_without_data_yet_does_not_get_what_an_earlier_move_left(w, monkeypatch):
    w.register(NEW, LONG_AGO)
    _a_port(w)
    _on_the_older_account(w, "x", INSTALLED)
    shutil.rmtree(w.private / f"older-app-{SLUG}")
    (w.link.parent / f"older-app-{SLUG}").unlink()
    w.real.mkdir()
    (w.real / "data.db").write_text("blair's")
    _cutover(w, monkeypatch)
    assert w.starts == 1 and not (w.real / "data.db").exists()
    assert len(list(w.private.glob("*set-aside*"))) == 1


def test_the_same_persons_claim_does_not_open_a_strangers_older_folder(w, monkeypatch):
    w.register(NEW, LONG_AGO)
    w.svc.install(SLUG)
    w.oa.remove_app(SLUG)
    w.register(NEW, NOW - 100)
    _on_the_older_account(w, "blair's", None)
    _cutover(w, monkeypatch)
    assert not os.path.lexists(w.real)


def test_the_moved_link_leads_to_the_copy(w, monkeypatch):
    w.register(OLD, LONG_AGO)
    _on_the_older_account(w, "blair's", INSTALLED)
    link = w.link.parent / f"older-app-{SLUG}"
    link.unlink()
    link.symlink_to(f"private/older-app-{SLUG}")
    _cutover(w, monkeypatch)
    assert os.readlink(w.link) == f"private/{w.link.name}"


def test_data_on_another_disk_stays_there(w, monkeypatch, tmp_path):
    w.register(OLD, LONG_AGO)
    _a_port(w)
    data = _on_the_older_account(w, "blair's", INSTALLED)
    disk = tmp_path / "disk"
    disk.mkdir()
    shutil.move(data, disk / data.name)
    data.symlink_to(disk / data.name)
    _cutover(w, monkeypatch)
    assert w.starts == 1
    assert (w.real / "data.db").read_text() == "blair's"


def test_a_link_to_nothing_does_not_stop_the_move(w, monkeypatch):
    w.register(OLD, LONG_AGO)
    _a_port(w)
    _on_the_older_account(w, "blair's", INSTALLED)
    w.link.symlink_to(w.link.parent / "gone")
    _cutover(w, monkeypatch)
    assert (w.link / "data.db").read_text() == "blair's"


PREFIX = "/srv/the-release"


def _step_2(w, tmp_path, stamp, old_units, root="/srv/old", back=False):
    """What bash does with the unit files in step 2, or in a rollback."""
    script = (ROOT / "neo/install/legacy_cutover_root.sh").read_text()

    def part(start, end):
        return script[script.index(start):].split(end)[0]
    find = part("old_unit_files() {", "old_units_active()")
    save = part('  UDIR="$BACKUP_DIR/old-unit-files-$STAMP"', '  echo "saved $(ls')
    drop = next(x for x in script.splitlines() if x.startswith("  old_list | {"))
    restore = part('  for f in "$UDIR"/*; do', "\n  done\n") + "\n  done\n"
    fake = tmp_path / "fake"
    fake.mkdir(exist_ok=True)
    (fake / "systemctl").write_text(
        '#!/bin/bash\n[ "$1" = list-unit-files ] || exit 0\ncd "$SYSD"\n'
        'for f in ${@: -1}; do [ -f "$f" ] && echo "$f enabled"; done; true\n')
    (fake / "systemctl").chmod(0o755)
    saved = tmp_path / "saved"
    subprocess.run(["bash", "-euo", "pipefail", "-c",
                    restore + "true" if back else f"{find}{save}{drop}\ntrue"], check=True, env={
        **os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "SYSD": str(w.dir),
        "OLD_USER": "older", "OLD_ROOT": root, "OLD_HOME": "/home/older",
        "OLD_UNITS": old_units, "BACKUP_DIR": str(saved), "STAMP": stamp,
        "UDIR": str(saved / f"old-unit-files-{stamp}"), "NEO_PREFIX": PREFIX + "/" * (stamp == "2")})
    return saved / f"old-app-units-{stamp}"


def _rolled_back(w):
    w.before_claims()
    w.units.clear()
    w.starts = 0


@pytest.mark.parametrize("root", ["/srv/old", "/srv/a-link-to-it"])
@pytest.mark.parametrize("old_units", ["", "neo-*", "older*"])
def test_an_older_account_with_these_names_moves_twice(w, monkeypatch, tmp_path, old_units,
                                                       root):
    w.register(OLD, LONG_AGO)
    w.install()
    for f in w.dir.glob("neo-*"):
        f.write_text("BindReadOnlyPaths=/srv/old/run.py:/app/run.py\n")
        os.utime(f, (INSTALLED, INSTALLED))
    (w.dir / "older-web.service").write_text("ExecStart=/srv/old/x\n")
    for stamp in "12":
        _rolled_back(w)
        _cutover(w, monkeypatch, _step_2(w, tmp_path, stamp, old_units, root))
        assert w.starts == 1
        assert (w.real / "data.db").read_text() == "blair's secret"
        _step_2(w, tmp_path, stamp, old_units, root, back=True)
        assert "/srv/old/" in (w.dir / APP).read_text()


@pytest.mark.parametrize("old_units", ["", "neo-*", "older*"])
def test_an_earlier_moves_units_are_told_from_the_older_accounts(w, monkeypatch, tmp_path,
                                                                old_units):
    w.register(OLD, LONG_AGO)
    w.real.mkdir(parents=True)
    (w.real / "data.db").write_text("casey's")
    w.link.symlink_to(w.real)
    for f in (APP, EGRESS):
        (w.dir / f).write_text(f"BindReadOnlyPaths={PREFIX}/current/run.py:/app/run.py\n")
        os.utime(w.dir / f, (INSTALLED, INSTALLED))
    _cutover(w, monkeypatch, _step_2(w, tmp_path, "2", old_units))
    assert w.starts == 1
    assert not (w.real / "data.db").exists()


def test_every_unit_of_this_release_names_where_it_is_installed(w):
    w.register(OLD, LONG_AGO)
    w.install()
    code = str(Path(w.svc.__file__).resolve().parents[2])
    for f in w.dir.glob("neo-app-*.service"):
        assert code + "/" in f.read_text(), f.name


def test_the_move_stops_when_it_cannot_look(w, monkeypatch):
    from neo.domain import app_leftovers
    w.register(OLD, LONG_AGO)
    _a_port(w)
    _on_the_older_account(w, "blair's", INSTALLED)

    def locked(*a):
        raise sqlite3.OperationalError("database is locked")
    with monkeypatch.context() as m:
        m.setattr(app_leftovers, "claim_moved_data", locked)
        with pytest.raises(sqlite3.OperationalError):
            _cutover(w, monkeypatch)
    assert w.starts == 0 and not (w.dir / APP).exists()
    _cutover(w, monkeypatch)
    assert w.starts == 1 and (w.real / "data.db").read_text() == "blair's"


@pytest.mark.parametrize("unit_at,copied,looked", [
    (INSTALLED, True, True), (LONG_AGO - 50, False, True), (INSTALLED, False, False)])
def test_the_move_as_bash_runs_it(w, tmp_path, unit_at, copied, looked):
    w.register(NEW, LONG_AGO)
    w.svc.install(SLUG)                         # installed here, no data yet
    _on_the_older_account(w, "blair's", unit_at)
    script = (ROOT / "neo/install/legacy_cutover_root.sh").read_text()
    step = script[script.index('\nstep "5.'):]
    step = step[:step.index("\ndone\n") + 6]
    here = tmp_path / "opt/vendor"
    (here / ".venv/bin").mkdir(parents=True)
    # Only root may set its groups, and the test is not root.
    (here / "sitecustomize.py").write_text("import os\nos.setgroups = lambda ids: None\n")
    if not looked:                              # Neo's database cannot be read
        (tmp_path / "state.db").unlink(missing_ok=True)
        (tmp_path / "state.db").mkdir()
    (here / "neo").symlink_to(ROOT / "neo")
    (here / ".venv/bin/python").write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    (here / ".venv/bin/python").chmod(0o755)
    got = subprocess.run(
        ["bash", "-c", "set -euo pipefail\nstep() { :; }\ndie() { exit 3; }\n" + step + "echo end"],
        capture_output=True, text=True, timeout=60, env={
            **os.environ, "PYTHONPATH": str(here), "MODE": "cutover", "OLD_USER": "older",
            "NEO_PREFIX": str(here.parent), "NEO_DATA": str(tmp_path), "APP_UNITS": str(tmp_path / "none"),
            "NEO_USER": pwd.getpwuid(os.getuid()).pw_name,
            "STATE_ROOT": str(w.link.parent), "NEO_SYSTEMD_DIR": str(w.dir)})
    if looked:
        assert got.returncode == 0 and got.stdout.endswith("end\n"), got.stderr
        assert "WARN" not in got.stderr
    else:
        assert got.returncode == 3 and "end" not in got.stdout, got.stderr
    assert w.real.exists() is copied


def test_the_move_opens_neos_database_as_neo_and_is_root_only_for_roots_files(w, monkeypatch):
    """What root opens in Neo's folder can be a link that Neo's account put there."""
    w.register(OLD, LONG_AGO)
    _a_port(w)
    _on_the_older_account(w, "blair's", INSTALLED)
    w.real.mkdir()                              # an earlier move's copy
    (w.real / "data.db").write_text("casey's")
    (w.dir / APP).write_text("x")
    root = []
    opened, real_conn, real_rename, real_connect = [], w.oa._conn, os.rename, sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: (
        opened.append(w.who), real_connect(*a, **k))[1])
    monkeypatch.setattr(w.oa, "_conn", lambda *a, **k: (
        opened.append(w.who), real_conn(*a, **k))[1])
    monkeypatch.setattr(os, "rename", lambda a, b: (
        root.append((w.who, Path(a).name)), real_rename(a, b))[1])
    _cutover(w, monkeypatch)
    assert opened and set(opened) == {"neo+systemd"}
    assert root == [("root", APP), ("root", w.link.name)]
    assert w.starts == 1 and (w.real / "data.db").read_text() == "blair's"


@pytest.mark.parametrize("what", ["left", "own", "units"])
def test_the_move_stops_when_it_may_not_look_at_the_saved_units(w, monkeypatch, tmp_path, what):
    """Nothing found and not allowed to look are not the same."""
    from neo.domain import app_leftovers
    w.register(OLD, LONG_AGO)
    _a_port(w)
    _on_the_older_account(w, "blair's", INSTALLED)
    monkeypatch.setattr(app_leftovers, "_as_root", contextlib.nullcontext)
    shut = tmp_path / "shut"
    shut.mkdir()
    (shut / "x").mkdir()
    shut.chmod(0)
    try:
        with pytest.raises(PermissionError):
            if what == "left":
                app_leftovers.set_aside_an_earlier_move(shut / "x")
            else:
                there = tmp_path / "none.service"
                app_leftovers.claim_moved_data(
                    SLUG, *((there, shut / APP) if what == "own" else (shut / APP, there)))
    finally:
        shut.chmod(0o700)
    assert not w.sql("SELECT 1 FROM sqlite_master WHERE name = 'app_service_data'")


def test_root_comes_back_only_for_a_process_root_started(monkeypatch):
    from neo.domain import app_leftovers
    did, now = [], {"real": 0, "acting": 71}
    monkeypatch.setattr(os, "getuid", lambda: now["real"])
    monkeypatch.setattr(os, "geteuid", lambda: now["acting"])
    monkeypatch.setattr(os, "seteuid", did.append)
    with pytest.raises(OSError):
        with app_leftovers._as_root():
            assert did == [0]
            raise OSError
    assert did == [0, 71]                       # Neo again, even after a failure
    for real, acting in ((71, 71), (0, 0)):
        did.clear()
        now.update(real=real, acting=acting)
        with app_leftovers._as_root():
            pass
        assert not did


def _record(w, column, value):
    conn = w.oa._conn()
    conn.execute(f"UPDATE org_apps SET {column} = ? WHERE slug = ?", (value, SLUG))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("column,value", [
    ("created_at", "abc"), ("created_at", float("inf")), ("spec_json", "{"),
    ("spec_json", '{"slug": "other_app", "kind": "service"}')])
def test_the_move_copies_no_data_for_an_app_whose_record_cannot_be_read(
        w, monkeypatch, column, value):
    w.register(OLD, LONG_AGO)
    _a_port(w)
    _on_the_older_account(w, "blair's", INSTALLED)
    _record(w, column, value)
    _cutover(w, monkeypatch)
    assert not w.real.exists() and not w.starts


@pytest.mark.parametrize("value", ["abc", float("inf"), float("-inf"), b"\xff"])
def test_a_claim_of_an_app_without_a_time_moves_nothing_and_starts_nothing_empty(
        w, monkeypatch, value):
    from neo.domain import app_leftovers
    w.register(OLD, LONG_AGO)
    _a_port(w)
    data = _on_the_older_account(w, "blair's", INSTALLED)
    _record(w, "created_at", value)
    conn = w.oa._conn()
    me, owner, _, _ = app_leftovers._look(conn, SLUG)
    app_leftovers._claim(conn, SLUG, me, owner)
    conn.commit()
    conn.close()
    _cutover(w, monkeypatch)
    assert not os.path.lexists(w.real) and not w.starts
    assert (data / "data.db").read_text() == "blair's"


@pytest.mark.parametrize("value", ["abc", float("inf")])
def test_an_installed_app_that_loses_its_time_keeps_its_data(w, value):
    w.register(OLD, LONG_AGO)
    w.svc.install(SLUG)
    w.svc.start(SLUG, wait=False)
    _record(w, "created_at", value)
    from neo.domain import app_leftovers
    conn = w.oa._conn()                 # as if it had been claimed since
    me, owner, _, _ = app_leftovers._look(conn, SLUG)
    app_leftovers._claim(conn, SLUG, me, owner)
    conn.commit()
    conn.close()
    w.real.mkdir(parents=True, exist_ok=True)       # as systemd leaves them
    if not os.path.lexists(w.link):
        w.link.symlink_to(w.real)
    w.svc.install(SLUG)
    assert w.may(lambda: w.svc.restart(SLUG, wait=False))


@pytest.mark.parametrize("now", ["deleted", "another kind", "hidden by another record"])
def test_an_earlier_claim_does_not_open_data_the_move_did_not_judge(w, monkeypatch, now):
    w.register(NEW, LONG_AGO)
    w.svc.install(SLUG)
    if now == "deleted":
        w.oa.remove_app(SLUG)
    else:
        spec = w.sql("SELECT spec_json FROM org_apps WHERE slug = ?", SLUG)[0][0]
        _record(w, "spec_json", json.dumps({**json.loads(spec), "kind": "app"})
                if now == "another kind" else "{")
    if now == "hidden by another record":
        w.sql("INSERT INTO org_apps (slug, spec_json, created_by, created_at) VALUES (?,?,?,1)",
              "evil", json.dumps({"slug": SLUG, "kind": "app"}), NEW)
    _on_the_older_account(w, "blair's", None)
    _cutover(w, monkeypatch)
    assert not os.path.lexists(w.real)


def test_an_owner_that_is_not_text_stops_only_its_own_app(w, monkeypatch, capsys):
    w.register(OLD, LONG_AGO)
    _on_the_older_account(w, "blair's", INSTALLED)
    conn = w.oa._conn()
    conn.execute("INSERT INTO org_apps (slug, spec_json, created_by, created_at) VALUES"
                 " ('a_bad_one', ?, CAST(? AS TEXT), 1)",
                 (json.dumps({"slug": "a_bad_one", "kind": "service"}), b"\xff"))
    conn.commit()
    conn.close()
    (w.link.parent / "older-app-a_bad_one").mkdir()
    _cutover(w, monkeypatch)
    assert (w.real / "data.db").read_text() == "blair's" and w.starts == 1
    assert not (w.link.parent / "neo-app-a_bad_one").exists()


@pytest.mark.parametrize("column", ["created_by", "owner_email"])
def test_two_damaged_owners_are_not_the_same_person(w, column):
    """Damaged names are all read as the same signs. The data was one's, not the other's."""
    w.register(OLD, LONG_AGO)
    w.svc.install(SLUG)
    conn = w.oa._conn()
    conn.execute("UPDATE org_apps SET owner_email = CAST(X'FE' AS TEXT)")
    conn.execute("UPDATE app_service_data SET owner = CAST(X'FE' AS TEXT),"
                 " registration = CAST(X'FE' AS TEXT) || '|' || (SELECT created_at FROM org_apps)")
    conn.execute(f"UPDATE org_apps SET owner_email = NULL, {column} = CAST(X'FF' AS TEXT)")
    conn.commit()
    conn.close()
    from neo.domain import app_leftovers
    for ask in (app_leftovers.own_data, app_leftovers.claim_data):
        with pytest.raises(ValueError, match="cannot tell whose app"):
            ask(SLUG)
    w.oa.remove_app(SLUG)                   # it can still be deleted, and notes nobody
    assert not [o for _s, o in _notes(w) if o]


@pytest.mark.parametrize("said", ["0", "1", None])
def test_a_record_that_turns_private_network_after_the_moves_check(w, monkeypatch, said):
    """``said``: an old way to allow it. It allows nothing now."""
    w.register(OLD, LONG_AGO)
    monkeypatch.delenv("NEO_CUTOVER_PRIVATE_NETWORK", raising=False)
    if said:
        monkeypatch.setenv("NEO_CUTOVER_PRIVATE_NETWORK", said)
    real = w.svc.org_apps.assign_service_port

    def turned(*a):         # between the first look at the record and the last
        got = real(*a)
        spec = json.loads(w.sql("SELECT spec_json FROM org_apps WHERE slug = ?", SLUG)[0][0])
        _record(w, "spec_json", json.dumps({**spec, "private_network": {"tun": 1}}))
        return got
    monkeypatch.setattr(w.svc.org_apps, "assign_service_port", turned)
    went_on = []
    monkeypatch.setattr(w.svc, "ensure_image", lambda *a: went_on.append(a))
    with pytest.raises(ValueError, match="come in the next update"):
        w.svc.install(SLUG)
    assert not went_on and not (w.dir / APP).exists()


def test_the_move_copies_no_data_for_an_app_that_is_not_a_service(w, monkeypatch):
    w.register(OLD, LONG_AGO)
    spec = w.sql("SELECT spec_json FROM org_apps WHERE slug = ?", SLUG)[0][0]
    _record(w, "spec_json", json.dumps({**json.loads(spec), "kind": "app"}))
    _on_the_older_account(w, "blair's", None)
    _cutover(w, monkeypatch)
    assert not os.path.lexists(w.real)


def test_a_hostile_name_does_not_keep_another_apps_data_from_moving(w, monkeypatch, capsys):
    w.register(OLD, LONG_AGO)
    _a_port(w)
    _on_the_older_account(w, "blair's", INSTALLED)
    bad = f"x\x1b[2J\nneo-app-{SLUG}\nneo-app-stranger"
    w.sql("INSERT INTO org_apps (slug, spec_json, created_by, created_at) VALUES (?,?,?,1)",
          bad, json.dumps({"slug": bad, "kind": "service"}), NEW)
    (w.link.parent / "older-app-stranger").mkdir()
    said = _cutover(w, monkeypatch)
    assert (w.real / "data.db").read_text() == "blair's" and w.starts == 1
    assert not (w.link.parent / "neo-app-stranger").exists()
    assert "\x1b" not in capsys.readouterr().err and "WARN" in said and "\x1b" not in said


@pytest.mark.parametrize("record", [
    "[]", "{}", "7", "[" * 100_000, b'{"slug": "a_bad_one", "x": "\xff"}', b"\xff",
    '{"port": Infinity}'], ids=["list", "no slug", "number", "deep", "not text", "bytes", "port"])
def test_a_bad_record_does_not_keep_another_app_from_moving(w, monkeypatch, capsys, record):
    w.register(OLD, LONG_AGO)                   # it has no port yet
    _on_the_older_account(w, "blair's", INSTALLED)
    conn = w.oa._conn()                         # before the good app, by name
    conn.execute("INSERT INTO org_apps (slug, spec_json, created_by, created_at)"
                 " VALUES ('a_bad_one', CAST(? AS TEXT), ?, 1)", (record, NEW))
    conn.commit()
    conn.close()
    said = _cutover(w, monkeypatch)
    assert (w.real / "data.db").read_text() == "blair's" and w.starts == 1
    assert "WARN 'a_bad_one'" in capsys.readouterr().err and "WARN 'a_bad_one'" in said


@pytest.mark.parametrize("unit_at,there,copied", [
    (INSTALLED, False, True), (INSTALLED, True, False), (None, False, False)])
def test_the_move_copies_no_data_under_someone_elses_claim(w, monkeypatch, unit_at, there, copied):
    """The copy would be the claimant's. A claim on nothing goes to the app that
    can prove the data is its own."""
    from neo.domain import app_leftovers
    w.register(OLD, LONG_AGO)
    _a_port(w)
    _on_the_older_account(w, "blair's", unit_at)
    conn = w.oa._conn()
    app_leftovers._claim(conn, SLUG, "casey|1", NEW)
    conn.commit()
    conn.close()
    if there:
        w.real.mkdir()
        (w.real / "data.db").write_text("casey's")
    _cutover(w, monkeypatch)
    claim = w.sql("SELECT registration FROM app_service_data WHERE slug = ?", SLUG)[0][0]
    if copied:
        assert (w.real / "data.db").read_text() == "blair's" and w.starts == 1
    elif there:
        assert (w.real / "data.db").read_text() == "casey's" and not w.starts
    else:
        assert not (w.real / "data.db").exists()
    assert (claim == "casey|1") is there


def test_the_move_does_not_copy_an_app_whose_name_only_begins_another(w, monkeypatch):
    w.register(OLD, LONG_AGO)
    _a_port(w)
    _on_the_older_account(w, "blair's", INSTALLED)
    (w.link.parent / f"older-app-{SLUG[:-1]}").mkdir()
    _cutover(w, monkeypatch)
    assert w.real.exists() and not (w.link.parent / f"neo-app-{SLUG[:-1]}").exists()


def test_an_earlier_moves_credential_unit_is_not_taken_for_the_old_boxs(tmp_path):
    from neo.domain import app_cred_unit
    script = (ROOT / "neo/install/legacy_cutover_root.sh").read_text()
    sort = script[script.index('  for f in "$SYSD"/neo-app-*.service; do'):]
    sort = sort[:sort.index("\n  done\n") + 8]
    for d in ("sysd", "units/own", "units/left", "u"):
        (tmp_path / d).mkdir(parents=True)
    for slug, code in (("moved", "/new/box"), ("olds", "/old/box")):
        app = f"neo-app-{slug}.service"
        (tmp_path / "sysd" / app).write_text(f"[Service]\nExecStart={code}/vendor/x\n")
        (tmp_path / "sysd" / app_cred_unit.unit_name(app)).write_text(
            app_cred_unit.copy_unit_text(app, "/data/credentials/a.json", (1, 1)))
    subprocess.run(["bash", "-euc", sort], check=True, env={
        **os.environ, "SYSD": str(tmp_path / "sysd"), "NEO_PREFIX": "/new/box",
        "APP_UNITS": str(tmp_path / "units"), "UDIR": str(tmp_path / "u")})
    found = {d: sorted(f.name for f in (tmp_path / d).iterdir())
             for d in ("units/left", "units/own", "u")}
    assert found["units/left"] == ["neo-app-moved-cred.service", "neo-app-moved.service"]
    assert found["units/own"] == found["u"] == ["neo-app-olds-cred.service", "neo-app-olds.service"]


def test_a_deleted_apps_older_data_does_not_come_to_the_app_that_has_the_name(w, monkeypatch):
    """It is installed here and has no data yet."""
    w.register(NEW, NOW - 100)
    w.svc.install(SLUG)
    _on_the_older_account(w, "blair's", LONG_AGO)
    _cutover(w, monkeypatch)
    assert not os.path.lexists(w.real) and not os.path.lexists(w.link)
    assert w.may(lambda: w.svc.restart(SLUG, wait=False))
