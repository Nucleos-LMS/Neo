"""System app secrets (the Microsoft client secret first) live in the vault.

The app secret, and every other app secret like it, is stored in the vault.
"""
import pytest

from neo.core import app_secrets, ms_app_secret, secret_write, vault

LABEL = app_secrets.label_for("microsoft_app")


@pytest.fixture
def creds(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.delenv("M365_OAUTH_CLIENT_PATH", raising=False)
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "expired-env")
    (tmp_path / vault.FLAG_FILENAME).write_text("1")
    (tmp_path / vault.KEY_FILENAME).write_bytes(Fernet.generate_key())
    admins = {"boss@x.com"}
    import neo.domain.org_people as op
    monkeypatch.setattr(op, "is_super_admin_email", lambda e, **k: e in admins)
    app_secrets._cache["stamp"] = None
    return tmp_path


def _card(value, owner="boss@x.com"):
    return secret_write.apply_secret(
        {"kind": "vault", "system_secret": "microsoft_app",
         "label": LABEL, "entry_kind": "login"},
        {"password": value}, vault_owner=owner)


def test_vault_card_wins_and_rotates_in_place(creds):
    assert ms_app_secret.client_secret() == "expired-env"
    _card("v1")
    assert ms_app_secret.client_secret() == "v1"
    _card("v2")
    assert ms_app_secret.client_secret() == "v2"
    mine = [e for e in vault.list_entries() if e["label"] == LABEL]
    assert len(mine) == 1          # rotated in place, not a pile of entries


def test_entry_written_by_the_old_writer_is_found(creds):
    # The deployed writer (before this ships) files it as a plain labelled
    # login: the new reader must pick exactly that up.
    vault.add_entry(LABEL, vault.KIND_LOGIN, password="pre-ship", owner="boss@x.com")
    assert ms_app_secret.client_secret() == "pre-ship"


def test_non_admin_cannot_set_or_spoof(creds):
    with pytest.raises(secret_write.SecretWriteError):
        _card("evil", owner="member@x.com")
    vault.add_entry(LABEL, vault.KIND_LOGIN, password="evil", owner="member@x.com")
    assert ms_app_secret.client_secret() == "expired-env"


def test_unknown_system_secret_refused(creds):
    with pytest.raises(secret_write.SecretWriteError):
        secret_write.apply_secret({"kind": "vault", "system_secret": "nope"},
                                  {"password": "x"}, vault_owner="boss@x.com")


def test_unprovisioned_vault_falls_back(creds):
    (creds / vault.FLAG_FILENAME).unlink()
    app_secrets._cache["stamp"] = None
    assert ms_app_secret.client_secret() == "expired-env"


def test_primary_owner_card_saves_and_rotates(creds):
    """The route passes vault_owner="" for the primary user. That must save,
    be read back, and rotate in place (no second entry)."""
    _card("first", owner="")
    assert app_secrets.get("microsoft_app") == "first"
    _card("second", owner="")
    assert app_secrets.get("microsoft_app") == "second"
    assert sum(1 for e in vault.list_entries() if e["label"] == LABEL) == 1
