"""A new install starts closed; an existing one keeps what it did.

Two settings: whether the phone company must vouch for a caller, and how long
a signed update record is good for.
"""
import importlib
import os

import pytest

from neo.core import org_config

from .test_home_tiles import GUEST, MEMBER, OWNER, _seed_user, api  # noqa: F401


@pytest.fixture()
def fresh(monkeypatch, tmp_path):
    """The same app as test_home_tiles', on an install that began empty."""
    db = tmp_path / "fresh.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setenv("VULCAN_MULTI_USER", "true")
    for k in ("VOICE_STIR_REQUIRED", "NEO_POINTER_TTL_DAYS"):
        monkeypatch.delenv(k, raising=False)
    from neo.core.storage import Store
    from neo.domain import org_apps
    importlib.reload(org_apps)
    Store(db)
    for email, role in ((OWNER, "super_admin"), (MEMBER, "member"), (GUEST, "guest")):
        _seed_user(db, email, role)
    from neo.web.app import create_app
    create_app()
    assert org_config.install_kind(db=db) == "fresh"

    return type("Api", (), {"db": db})


def test_caller_id_and_update_records_by_kind_of_install(fresh, api, monkeypatch):
    old = os.environ["NEO_STATE_DB"]
    new = fresh.db
    assert org_config.caller_id_required(db=new) is True
    assert org_config.update_record_days(db=new) == 90
    assert org_config.install_kind(db=old) == "migrated"
    assert org_config.caller_id_required(db=old) is False
    assert org_config.update_record_days(db=old) == 0
    org_config.set("caller_id_required", False, by=OWNER, db=new)
    org_config.set("update_record_days", "30", by=OWNER, db=new)
    assert org_config.caller_id_required(db=new) is False
    assert org_config.update_record_days(db=new) == 30
    monkeypatch.setenv("VOICE_STIR_REQUIRED", "true")    # only ever stricter
    monkeypatch.setenv("NEO_POINTER_TTL_DAYS", "7")
    assert org_config.caller_id_required(db=new) is True
    assert org_config.update_record_days(db=new) == 7


def test_the_environment_word_for_the_caller_check(fresh, monkeypatch):
    for word, on in (("1", True), ("YES", True), ("on", True), ("ture", True), ("false", False), ("off", False)):
        monkeypatch.setenv("VOICE_STIR_REQUIRED", word)
        assert org_config.caller_id_required(db=fresh.db) is on, word


def test_settings_that_cannot_be_read_open_nothing(monkeypatch, tmp_path):
    monkeypatch.delenv("VOICE_STIR_REQUIRED", raising=False)
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database" * 100)
    assert org_config.install_kind(db=broken) is None
    assert org_config.caller_id_required(db=broken) is True


def test_the_caller_who_fails_is_told_so_plainly(fresh):
    from neo.channels.voice import pstn as spoken
    from neo.web.routes import pstn
    assert pstn._stir_ok({}, fresh.db) is False
    assert pstn._stir_ok({"StirVerstat": "TN-Validation-Passed-B"}, fresh.db) is False
    assert pstn._stir_ok({"StirVerstat": "TN-Validation-Passed-A"}, fresh.db) is True
    xml = spoken.refusal_twiml("unattested")
    assert "could not confirm" in xml and "<Hangup/>" in xml
    assert "isn't verified for Neo" not in xml           # their number is fine


def test_a_published_record_expires_by_the_setting(fresh, monkeypatch):
    from tools import neo_release
    assert neo_release.record_days(None) == 90
    assert neo_release.record_days(0) == 0               # asked for on the command line
    org_config.set("update_record_days", "0", by=OWNER)
    assert neo_release.record_days(None) == 0
    monkeypatch.setenv("NEO_POINTER_TTL_DAYS", "soon")
    with pytest.raises(neo_release.ReleaseError):
        neo_release.record_days(None)
