"""tools/instance_admin.py — first-admin setup for a fresh instance.

Pins: env keys are rewritten IN PLACE (secrets and every other line untouched),
the users row becomes super_admin + sole primary, the link it prints is a valid
dev-login token for that email, and it refuses outright on a prod env.
"""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load(tmp_path, monkeypatch):
    # The tool reads ONE env file (paths.env_file()) and the state db under
    # paths.data(); both resolve into tmp_path, never a real instance.
    monkeypatch.setenv("NEO_DATA", str(tmp_path))
    monkeypatch.setenv("NEO_ENV_FILE", str(tmp_path / "neo.env"))
    monkeypatch.delenv("NEO_STATE_DB", raising=False)
    spec = importlib.util.spec_from_file_location(
        "instance_admin_under_test", ROOT / "tools" / "instance_admin.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.ENV_FILE == tmp_path / "neo.env"
    return mod


def _env(path, env="staging"):
    path.write_text(
        "# header\n"
        f"VULCAN_ENV={env}\n"
        "VULCAN_SESSION_SECRET=s3cret-not-real\n"
        "ECHO_PRIMARY_USER=admin@example.invalid\n"
        "VULCAN_ALLOWED_EMAILS=admin@example.invalid\n"
        "ECHO_PUBLIC_BASE=http://127.0.0.1\n"
    )


def _db(path):
    c = sqlite3.connect(path)
    c.execute(
        "CREATE TABLE users (id TEXT, email TEXT UNIQUE, name TEXT, provider TEXT,"
        " role TEXT, is_primary INT, created_at INT, last_seen_at INT)")
    c.execute("INSERT INTO users VALUES ('1','admin@example.invalid',NULL,NULL,'owner',1,0,0)")
    c.commit()
    c.close()


def test_set_rewrites_identity_keys_and_promotes_user(tmp_path, capsys, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    _env(mod.ENV_FILE)
    _db(tmp_path / "state.db")
    assert mod.main(["--set", "Harp@Example.com", "--no-restart"]) == 0
    text = mod.ENV_FILE.read_text()
    assert "VULCAN_SESSION_SECRET=s3cret-not-real\n" in text
    assert "# header\n" in text
    assert "ECHO_PRIMARY_USER=harp@example.com" in text
    assert "VULCAN_ALLOWED_EMAILS=harp@example.com" in text
    assert "ECHO_ADMIN_USER=harp@example.com" in text
    rows = sqlite3.connect(tmp_path / "state.db").execute(
        "SELECT email, role, is_primary FROM users").fetchall()
    assert rows == [("harp@example.com", "super_admin", 1)]
    out = capsys.readouterr().out
    assert "s3cret" not in out
    link = out.strip().splitlines()[-1]
    assert link.startswith("http://127.0.0.1/auth/dev-login?token=")

    from itsdangerous import TimestampSigner
    token = link.split("token=", 1)[1]
    assert TimestampSigner("s3cret-not-real", salt="dev-login").unsign(
        token.encode(), max_age=3600).decode() == "harp@example.com"


def test_link_base_override(tmp_path, capsys, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    _env(mod.ENV_FILE)
    mod.main(["--link", "admin@example.invalid", "--base", "http://localhost:8080"])
    assert capsys.readouterr().out.strip().splitlines()[-1].startswith(
        "http://localhost:8080/auth/dev-login?token=")


def test_refuses_on_prod(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    _env(mod.ENV_FILE, env="prod")
    with pytest.raises(SystemExit) as e:
        mod.main(["--set", "harp@example.com", "--no-restart"])
    assert "refusing" in str(e.value)
    assert "ECHO_PRIMARY_USER=admin@example.invalid" in mod.ENV_FILE.read_text()


def test_rejects_non_email(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    _env(mod.ENV_FILE)
    with pytest.raises(SystemExit):
        mod.main(["--set", "not-an-email", "--no-restart"])


def test_root_never_opens_the_database_itself(tmp_path, monkeypatch):
    """The database is in the service user's folder; root writes the row as that user."""
    import os
    import types
    mod = _load(tmp_path, monkeypatch)
    _env(mod.ENV_FILE)
    _db(tmp_path / "state.db")
    real_run, calls = mod.subprocess.run, []

    def run(argv, **kw):
        calls.append(kw)
        monkeypatch.setattr(mod.os, "geteuid", os.getuid)
        for k in ("user", "group", "extra_groups"):
            kw.pop(k)
        return real_run(argv, **kw)
    monkeypatch.setattr(mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mod, "subprocess", types.SimpleNamespace(run=run, DEVNULL=-3, PIPE=-1))
    monkeypatch.setattr(mod.sqlite3, "connect", lambda *a, **k: pytest.fail("root opened the database"))
    got = mod._upsert_admin("harp@example.com")
    assert got == {"email": "harp@example.com", "role": "super_admin", "is_primary": True}
    assert len(calls) == 1 and calls[0]["timeout"] <= 60


def test_a_failed_write_is_an_error_not_a_success(tmp_path, monkeypatch):
    import types
    mod = _load(tmp_path, monkeypatch)
    _db(tmp_path / "state.db")
    monkeypatch.setattr(mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mod.sqlite3, "connect", lambda *a, **k: pytest.fail("root opened the database"))
    monkeypatch.setattr(mod, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr=""), DEVNULL=-3, PIPE=-1))
    with pytest.raises(SystemExit) as e:
        mod._upsert_admin("harp@example.com")
    assert e.value.code not in (0, None)
