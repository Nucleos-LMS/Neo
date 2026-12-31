"""neo-setup's non-root path (NEO_SETUP_ALLOW_NONROOT=1, used by dev/test runs)
must not write setup files that live outside NEO_DATA.

A scratch run must not touch the live setup link. The bug: a run with NEO_DATA pointing at a scratch
dir inherited the live server's NEO_SETUP_TOKEN_FILE and overwrote the live
setup-token.sha256 and setup-link.json. Temp dirs only here.
"""
from __future__ import annotations

import json
import os

import pytest

from neo.core import setup_link as sl

ADMIN = "owner@mail.test"


@pytest.fixture()
def dirs(tmp_path, monkeypatch):
    data = tmp_path / "scratch-data"
    live = tmp_path / "live-data"
    data.mkdir()
    live.mkdir()
    (live / "setup-token.sha256").write_text("LIVE-TOKEN-HASH\n")
    (live / "setup-link.json").write_text('{"live": true}')
    (live / "setup-prefill.json").write_text(json.dumps({"admin_email": ADMIN}))
    monkeypatch.setenv("NEO_DATA", str(data))
    monkeypatch.setenv("NEO_SETUP_ALLOW_NONROOT", "1")
    monkeypatch.delenv("NEO_SETUP_TOKEN_FILE", raising=False)
    monkeypatch.delenv("NEO_SETUP_PREFILL_FILE", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    return data, live


def _snapshot(d):
    return {p.name: p.read_text() for p in sorted(d.iterdir())}


def _send():
    return sl.main(["send", "--kind", "private", "--print"])


def test_token_file_outside_data_is_refused_and_nothing_is_written(dirs, monkeypatch, capsys):
    data, live = dirs
    monkeypatch.setenv("NEO_SETUP_TOKEN_FILE", str(live / "setup-token.sha256"))
    before = _snapshot(live)
    assert _send() == 3
    err = capsys.readouterr().err
    assert "NEO_DATA" in err and "NEO_SETUP_TOKEN_FILE" in err
    assert _snapshot(live) == before
    assert _snapshot(data) == {}


def test_prefill_file_outside_data_is_refused(dirs, monkeypatch, capsys):
    data, live = dirs
    monkeypatch.setenv("NEO_SETUP_PREFILL_FILE", str(live / "setup-prefill.json"))
    before = _snapshot(live)
    assert _send() == 3
    assert "NEO_SETUP_PREFILL_FILE" in capsys.readouterr().err
    assert _snapshot(live) == before


def test_symlink_inside_data_that_points_outside_is_refused(dirs, monkeypatch, capsys):
    data, live = dirs
    os.symlink(live, data / "sneaky")
    monkeypatch.setenv("NEO_SETUP_TOKEN_FILE", str(data / "sneaky" / "setup-token.sha256"))
    before = _snapshot(live)
    assert _send() == 3
    assert "NEO_DATA" in capsys.readouterr().err
    assert _snapshot(live) == before


def test_sibling_dir_with_shared_prefix_is_refused(dirs, monkeypatch, capsys):
    data, live = dirs
    twin = data.parent / "scratch-data-evil"
    twin.mkdir()
    monkeypatch.setenv("NEO_SETUP_TOKEN_FILE", str(twin / "setup-token.sha256"))
    assert _send() == 3
    assert "NEO_DATA" in capsys.readouterr().err
    assert _snapshot(twin) == {}


def test_token_inside_data_still_works(dirs, monkeypatch, capsys):
    data, live = dirs
    (data / "setup-prefill.json").write_text(json.dumps({"admin_email": ADMIN}))
    monkeypatch.setenv("NEO_SETUP_TOKEN_FILE", str(data / "setup-token.sha256"))
    assert _send() == 0
    assert (data / "setup-token.sha256").exists() and (data / "setup-link.json").exists()
    assert _snapshot(live)["setup-token.sha256"] == "LIVE-TOKEN-HASH\n"


def test_default_paths_inside_data_still_work(dirs, capsys):
    data, live = dirs
    (data / "setup-prefill.json").write_text(json.dumps({"admin_email": ADMIN}))
    assert _send() == 0


def test_root_path_is_unchanged(dirs, monkeypatch, capsys):
    """A real install runs setup as root with its own paths: the guard is not applied.
    ``link`` with no token file only reports 'already complete' and writes nothing."""
    data, live = dirs
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.delenv("NEO_SETUP_ALLOW_NONROOT")
    elsewhere = data.parent / "etc-like"
    elsewhere.mkdir()
    monkeypatch.setenv("NEO_SETUP_TOKEN_FILE", str(elsewhere / "setup-token.sha256"))
    assert sl.main(["link"]) == 3
    err = capsys.readouterr().err
    assert "already complete" in err and "NEO_DATA" not in err
    assert _snapshot(elsewhere) == {}


def test_not_root_and_flag_unset_still_refuses_as_before(dirs, monkeypatch, capsys):
    monkeypatch.delenv("NEO_SETUP_ALLOW_NONROOT")
    assert _send() == 3
    assert "run as root" in capsys.readouterr().err
