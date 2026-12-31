"""Pretend to be root in a test, also across a fork, and note who does what.

Nothing is really root: the account is a variable, which a forked child gets its
own copy of. What is noted goes to a file, so what a child did is seen as well.
Every note is (what, (real account, acting account, saved account))."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest


class RootStandIn:
    def __init__(self, log: Path):
        self.log, me = log, os.getuid()
        self.ids = [0, 0, 0]
        self.neo = (me, me, me)

    def note(self, what):
        with open(self.log, "a") as f:
            f.write(json.dumps([what, self.ids]) + "\n")

    def did(self):
        if not self.log.exists():
            return []
        return [(w, tuple(i)) for w, i in map(json.loads, self.log.read_text().splitlines())]


def root_stand_in(monkeypatch, tmp_path) -> RootStandIn:
    if os.getuid() == 0:
        pytest.skip("needs an ordinary account")
    r = RootStandIn(tmp_path / "who.log")
    gids, groups = [0, 0, 0], [0, 27]

    def set_uid(real, acting, saved):
        if 0 not in r.ids and {real, acting, saved} - set(r.ids):
            raise PermissionError(1, "not permitted")
        r.ids[:] = [real, acting, saved]
    monkeypatch.setattr(os, "getuid", lambda: r.ids[0])
    monkeypatch.setattr(os, "geteuid", lambda: r.ids[1])
    monkeypatch.setattr(os, "getresuid", lambda: tuple(r.ids))
    monkeypatch.setattr(os, "getresgid", lambda: tuple(gids))
    monkeypatch.setattr(os, "getgroups", lambda: list(groups))
    monkeypatch.setattr(os, "setresuid", set_uid)
    monkeypatch.setattr(os, "setuid", lambda u: set_uid(u, u, u))
    monkeypatch.setattr(os, "seteuid", lambda u: set_uid(r.ids[0], u, r.ids[2]))
    monkeypatch.setattr(os, "setresgid", lambda *g: gids.__setitem__(slice(None), g))
    monkeypatch.setattr(os, "setegid", lambda v: None)

    def set_groups(new):
        if r.ids[1] != 0:
            raise PermissionError(1, "not permitted")
        groups[:] = new
    monkeypatch.setattr(os, "setgroups", set_groups)

    def watch(obj, name):
        real = getattr(obj, name)

        def call(*a, **k):
            r.note(name)
            return real(*a, **k)
        monkeypatch.setattr(obj, name, call)
    for name in ("replace", "chmod", "mkdir", "unlink", "rmdir", "symlink", "utime"):
        watch(os, name)
    for name in ("write_bytes", "touch"):
        watch(Path, name)
    watch(shutil, "rmtree")
    watch(sqlite3, "connect")
    monkeypatch.setattr(os, "chown", lambda *a, **k: r.note("chown"))
    return r
