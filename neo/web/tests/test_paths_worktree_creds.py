"""Where creds_dir() comes from, and that every message names it.

Resolution order (neo.core.paths.creds_dir_source): env NEO_CREDS_DIR
(``env``) > the org setting ``paths_creds_dir`` (``org_setting``) >
``<data>/credentials`` (``data``). The old main-checkout probe for git
worktrees is gone: an install names its data dir (NEO_DATA / the layout
file), so a worktree needs no guess about which checkout is "main".
"""
import json
import os
import sqlite3
from pathlib import Path

import pytest

from neo.core import org_config, paths


def _isolate(tmp_path, monkeypatch, db: Path):
    for k in ("NEO_CREDS_DIR", "NEO_DATA"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(org_config, "_configured_db", None)
    org_config._cache.clear()


def _db_with(tmp_path, value) -> Path:
    db = tmp_path / "state.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE org_kv (key TEXT PRIMARY KEY, value TEXT)")
    if value is not None:
        conn.execute("INSERT INTO org_kv VALUES ('paths_creds_dir', ?)", (json.dumps(value),))
    conn.commit(); conn.close()
    return db


def test_readable_and_set_is_org_setting(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch, _db_with(tmp_path, str(tmp_path / "c-org")))
    assert paths.creds_dir_source() == (tmp_path / "c-org", "org_setting")


def test_readable_but_unset_defaults_to_the_data_dir(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch, _db_with(tmp_path, None))
    assert paths.creds_dir_source() == (tmp_path / "data" / "credentials", "data")


def test_missing_db_defaults_to_the_data_dir(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch, tmp_path / "nowhere" / "state.db")
    assert paths.creds_dir_source() == (tmp_path / "data" / "credentials", "data")


def test_env_wins_and_says_so(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch, _db_with(tmp_path, str(tmp_path / "c-org")))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "c"))
    assert paths.creds_dir_source() == (tmp_path / "c", "env")


def test_at_import_never_raises(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch, tmp_path / "missing.db")
    assert paths.creds_dir_at_import() == tmp_path / "data" / "credentials"


def test_describe_names_path_and_source(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch, tmp_path / "missing.db")
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "c"))
    assert paths.describe_creds_path("x.json") == f"{tmp_path / 'c' / 'x.json'} (creds dir from env)"


def test_github_flag_message_names_path_and_source(tmp_path, monkeypatch):
    from neo.domain import github_app
    _isolate(tmp_path, monkeypatch, tmp_path / "missing.db")
    monkeypatch.delenv("GITHUB_FLAG_PATH", raising=False)
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    import pytest
    with pytest.raises(github_app.GithubDisabled) as ei:
        github_app._require_enabled()
    msg = str(ei.value)
    assert str(tmp_path / "creds" / "github_enabled.flag") in msg
    assert "creds_dir:env" in msg


# --- FAIL LOUD (kept through the fresh-install move) -------------
# An UNREADABLE paths_creds_dir used to fall silently to a default, so every
# flag looked missing. A DB that exists but cannot be read raises, naming it.
@pytest.mark.skipif(os.geteuid() == 0, reason="root reads through chmod 000")
def test_unreadable_db_raises_with_reason(tmp_path, monkeypatch):
    db = _db_with(tmp_path, str(tmp_path / "c-org"))
    db.chmod(0)
    try:
        _isolate(tmp_path, monkeypatch, db)
        with pytest.raises(paths.CredsDirUnresolved) as ei:
            paths.creds_dir()
        assert str(db) in str(ei.value) and "permission" in str(ei.value)
    finally:
        db.chmod(0o600)


def test_corrupt_db_raises_not_defaults(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    db.write_bytes(b"this is not a sqlite database" * 100)
    _isolate(tmp_path, monkeypatch, db)
    with pytest.raises(paths.CredsDirUnresolved) as ei:
        paths.creds_dir_source()
    assert str(db) in str(ei.value)


def test_unresolved_is_described_and_logged_never_raised(tmp_path, monkeypatch, capsys):
    db = tmp_path / "state.db"
    db.write_bytes(b"garbage" * 500)
    _isolate(tmp_path, monkeypatch, db)
    monkeypatch.setattr(paths, "_IMPORT_WARNED", set())
    assert paths.creds_dir_at_import() == tmp_path / "data" / "credentials"
    assert str(db) in capsys.readouterr().err
    assert paths.describe_creds_path("x.json").startswith("<unresolved>/x.json")


def test_github_unresolved_creds_is_loud(tmp_path, monkeypatch):
    from neo.domain import github_app
    db = tmp_path / "state.db"
    db.write_bytes(b"garbage" * 500)
    _isolate(tmp_path, monkeypatch, db)
    monkeypatch.delenv("GITHUB_FLAG_PATH", raising=False)
    monkeypatch.delitem(github_app.__dict__, "FLAG_FILE", raising=False)
    with pytest.raises(github_app.GithubDisabled) as ei:
        github_app._require_enabled()
    assert str(db) in str(ei.value)
