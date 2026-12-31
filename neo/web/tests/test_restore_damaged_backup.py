"""A backup that is damaged or cut off is refused, and nothing on the server changes.

tarfile takes a header it cannot read for the end of the archive, and SQLite copies a
damaged page like any other: both looked like a restore that had worked.
"""
from __future__ import annotations

import gzip
import os
import sqlite3
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_neo_restore import S, _nonroot, _pack, _run, _snapshot, world  # noqa: E402,F401


def _raw(world, tmp_path, change):
    """The world's backup with the bytes of its tar changed, then packed whole again."""
    body = bytearray(gzip.decompress(world[0].read_bytes()))
    with tarfile.open(world[0]) as t:
        ms = t.getmembers()
    body = change(body, ms)
    a = tmp_path / "raw.tar.gz"
    a.write_bytes(gzip.compress(bytes(body)))
    return a, world[1], world[2]


def _creds(ms):
    return next(m for m in ms if m.name.endswith("vault_master.key"))


def _bad_header(body, ms):
    body[_creds(ms).offset + 150] ^= 0xFF      # its checksum
    return body


def _hole(body, ms):
    at = _creds(ms).offset
    body[at:at + 512] = bytes(512)             # what a lost disk block reads as
    return body


def _cut(body, ms):
    return body[:_creds(ms).offset]            # "tar | gzip" where tar was killed


def _cut_in_a_header(body, ms):
    return body[:_creds(ms).offset + 100]


@pytest.mark.parametrize("change", [_bad_header, _hole, _cut, _cut_in_a_header])
@pytest.mark.parametrize("mode", [(), ("--apply",)])
def test_an_archive_that_ends_too_early_is_refused(world, tmp_path, capsys, change, mode):
    w = _raw(world, tmp_path, change)
    before = _snapshot(w[1]), _snapshot(w[2])
    rc, out, calls = _run(w, *mode)
    assert rc == 3, out
    assert "damaged or was cut off" in capsys.readouterr().err
    assert (_snapshot(w[1]), _snapshot(w[2])) == before and not calls


def test_a_packed_file_that_does_not_match_its_own_checksum_is_refused(world, tmp_path, capsys):
    raw = bytearray(world[0].read_bytes())
    raw[-8] ^= 0xFF
    a = tmp_path / "sum.tar.gz"
    a.write_bytes(raw)
    assert _run((a, *world[1:]), "--apply")[0] == 3
    assert "damaged or was cut off" in capsys.readouterr().err


def test_a_whole_archive_of_the_real_tar_is_still_taken(world, tmp_path):
    assert _run(_pack(world, tmp_path, lambda src: None, "whole"), "--apply")[0] == 0


def _hurt(db, where):
    """Damage that reading the text of every table does not run into."""
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE seen(id INTEGER PRIMARY KEY, at INTEGER)")
    c.execute("CREATE INDEX seen_at ON seen(at)")
    c.executemany("INSERT INTO seen VALUES (?, ?)", ((i, i * 7) for i in range(5000)))
    c.commit()
    root = c.execute("SELECT rootpage FROM sqlite_master WHERE name=?", (where,)).fetchone()[0]
    size = c.execute("PRAGMA page_size").fetchone()[0]
    c.close()
    with open(db, "r+b") as f:
        f.seek((root - 1) * size)
        f.write(os.urandom(size))


@pytest.mark.parametrize("where", ["seen", "seen_at"])
@pytest.mark.parametrize("mode", [(), ("--apply",)])
def test_a_damaged_database_is_refused_before_anything_changes(world, tmp_path, capsys, where, mode):
    w = _pack(world, tmp_path, lambda src: _hurt(next(src.rglob(f"{S}/state.db")), where), "hurt")
    before = _snapshot(w[1]), _snapshot(w[2])
    rc, out, calls = _run(w, *mode)
    assert rc == 3, out
    err = capsys.readouterr().err
    assert "state.db" in err and "damaged" in err
    assert (_snapshot(w[1]), _snapshot(w[2])) == before and not calls


def test_a_row_that_breaks_a_rule_of_its_table_is_no_damage(world, tmp_path):
    def change(src):
        c = sqlite3.connect(next(src.rglob(f"{S}/state.db")))
        c.execute("CREATE TABLE ruled(a TEXT NOT NULL, b INTEGER CHECK (b > 0))")
        c.execute("PRAGMA ignore_check_constraints=1")
        c.execute("INSERT INTO ruled VALUES ('x', -1)")
        c.commit()
        c.close()
    assert _run(_pack(world, tmp_path, change, "ruled"), "--apply")[0] == 0
