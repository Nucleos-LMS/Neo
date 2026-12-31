"""A thread file changed so that its place, size and times stay what they were.

The system moves a file's times once per clock step (some milliseconds), and
for a file mapped into memory only at the first write after the last flush to
disk: for half a minute later writes leave no trace at all.
"""
from __future__ import annotations

import mmap
import os
import threading
import time

import pytest

from neo.web import card_seen
from neo.web.tests.test_file_swapped import _served, _tap, pic  # noqa: F401 - a fixture
from neo.web.tests.test_grants_borrow import app  # noqa: F401 - a fixture
from neo.web.tests.test_shared_publishing_asks import SOCIAL, out  # noqa: F401


@pytest.fixture
def held(pic):  # noqa: F811
    """The picture, mapped and written to once by the task before the look."""
    n, f = pic
    f.write_bytes(b"A" * 8192)
    with open(f, "r+b") as h, mmap.mmap(h.fileno(), 0) as m:
        m[0] = ord("x")
        time.sleep(0.05)
        yield n, f, m


@pytest.mark.parametrize("large", [False, True])
@pytest.mark.parametrize("how", ["send", "schedule"])
def test_a_picture_changed_in_memory_does_not_go(app, out, held, monkeypatch, large, how):  # noqa: F811
    n, _f, m = held
    if large:
        monkeypatch.setattr(card_seen, "_READ_ONE", 1)
    shown = _served(app, n)
    m[0] = ord("y")
    r = _tap(app, n, shown, how)
    assert r.status_code == 409 and r.json()["error"] == "card_changed", r.text
    assert out[SOCIAL] == []
    assert _tap(app, n, _served(app, n), how).status_code == 200


def test_the_content_is_read_again_after_a_change_in_memory(held):
    _n, f, m = held
    was = card_seen._sum(f)
    m[1] = ord("z")
    assert card_seen._sum(f) != was


def test_a_write_in_the_same_clock_step_is_seen(tmp_path):
    f = tmp_path / "a"
    fd = os.open(f, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        for i in range(40):
            os.pwrite(fd, b"first", 0)
            was = card_seen.stat_mark(f)
            os.pwrite(fd, b"other", 0)
            assert card_seen.stat_mark(f) != was, i
    finally:
        os.close(fd)


def test_a_file_is_flushed_once(tmp_path, monkeypatch):
    f = tmp_path / "a"
    f.write_bytes(b"x")
    flushed, real = [], os.fsync
    monkeypatch.setattr(card_seen.os, "fsync", lambda fd: (flushed.append(1), real(fd)))
    assert len({card_seen.stat_mark(f) for _ in range(5)}) == 1 and len(flushed) == 1


def test_a_slow_disk_holds_up_no_page_and_approves_nothing(app, out, pic, monkeypatch):  # noqa: F811
    """Until the flush is done a look counts for nothing: one more is asked for."""
    n, _f = pic
    go, real = threading.Event(), os.fsync
    monkeypatch.setattr(card_seen, "_FLUSH_WAIT", 0.05)
    monkeypatch.setattr(card_seen.os, "fsync", lambda fd: (go.wait(20), real(fd)))
    before = time.monotonic()
    shown = _served(app, n)
    assert time.monotonic() - before < 10
    assert _tap(app, n, shown).json()["error"] == "card_changed" and out[SOCIAL] == []
    go.set()
    for _ in range(100):
        if card_seen.stat_mark(_f) == card_seen.stat_mark(_f):
            break
        time.sleep(0.05)
    assert _tap(app, n, _served(app, n)).status_code == 200 and len(out[SOCIAL]) == 1
