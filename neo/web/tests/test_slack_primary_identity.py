"""The primary user's Slack identity comes from config, never a literal id.

Previously, five call sites defaulted the
primary user's Slack id to the ORIGINAL deployment's literal id, so on any
other org's install that id passed the Slack-shortcut ACL, got share-approval
DMs and counted as the data owner. Now every site reads
``org_people.slack_primary_user_id()`` / ``slack_owner_user_ids()``:
env (neutral name, then legacy name), then the ``slack_owner_user_ids`` org
setting, else '' -- and '' never matches a real user.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.core import org_config  # noqa: E402
from neo.core.legacy_names import (  # noqa: E402
    LEGACY_ENV_POSTURE_USER_ID, LEGACY_ENV_PRIMARY_DM, LEGACY_ENV_PRIMARY_USER_ID,
)
from neo.domain import org_people  # noqa: E402

OLD_ID = LEGACY_ENV_PRIMARY_USER_ID[0]
OLD_DM = LEGACY_ENV_PRIMARY_DM[0]
OLD_POSTURE_ID = LEGACY_ENV_POSTURE_USER_ID[0]

ENV = ("NEO_SLACK_PRIMARY_USER_ID", OLD_ID, "ECHO_OWNER_USER_IDS",
       "NEO_OWNER_USER_IDS", "NEO_DM_CHANNEL", OLD_DM,
       OLD_POSTURE_ID, "NEO_SLACK_BOT_USER_ID", "SLACK_BOT_USER_ID")


@pytest.fixture
def box(tmp_path, monkeypatch):
    """An install with an empty org_kv and none of the Slack env set."""
    for n in ENV:
        monkeypatch.delenv(n, raising=False)
    db = tmp_path / "state.db"
    org_config.ensure_table(db)
    monkeypatch.setattr(org_config, "_configured_db", db)
    org_config._clear_cache()
    yield db
    org_config._clear_cache()


def _set(db, key, value):
    org_config.set(key, value, db=db)
    org_config._clear_cache()


def test_unconfigured_install_has_no_primary_slack_id(box):
    from neo.channels import message_shortcut, share_handler
    from neo.core import identity, self_improve
    assert org_people.slack_primary_user_id() == ""
    assert share_handler._primary_user_id() == ""
    assert message_shortcut._primary_user_id() == ""
    assert identity._owner_slack_ids() == set()
    assert self_improve._owner_ids() == []
    # The original deployment's id is nobody here.
    assert not message_shortcut.is_allowed_user("U0EXAMPLE1")
    assert not message_shortcut.is_allowed_user("")


def test_org_setting_supplies_the_primary_and_owners(box):
    from neo.channels import message_shortcut, share_handler
    from neo.core import identity, self_improve
    _set(box, "slack_owner_user_ids", "UPRIMARY1,UOTHER22")
    assert org_people.slack_primary_user_id() == "UPRIMARY1"
    assert share_handler._primary_user_id() == "UPRIMARY1"
    assert message_shortcut.is_allowed_user("UPRIMARY1")
    assert not message_shortcut.is_allowed_user("UOTHER22")
    assert identity._owner_slack_ids() == {"UPRIMARY1", "UOTHER22"}
    assert self_improve._owner_ids() == ["UPRIMARY1", "UOTHER22"]


def test_env_precedence_neutral_then_legacy_then_owner_ids(box, monkeypatch):
    _set(box, "slack_owner_user_ids", "USETTING1")
    assert org_people.slack_primary_user_id() == "USETTING1"
    monkeypatch.setenv("ECHO_OWNER_USER_IDS", "UOWNERENV")
    assert org_people.slack_primary_user_id() == "UOWNERENV"
    monkeypatch.setenv(OLD_ID, "ULEGACY01")
    assert org_people.slack_primary_user_id() == "ULEGACY01"
    monkeypatch.setenv("NEO_SLACK_PRIMARY_USER_ID", "UNEUTRAL1")
    assert org_people.slack_primary_user_id() == "UNEUTRAL1"


def test_primary_dm_channel_env_legacy_then_setting(box, monkeypatch):
    from neo.channels import message_shortcut
    assert org_people.slack_primary_dm() == ""
    _set(box, "slack_primary_dm_channel", "DSETTING1")
    assert message_shortcut._neo_dm_channel() == "DSETTING1"
    monkeypatch.setenv(OLD_DM, "DLEGACY01")
    assert org_people.slack_primary_dm() == "DLEGACY01"
    monkeypatch.setenv("NEO_DM_CHANNEL", "DNEOENV01")
    assert message_shortcut._neo_dm_channel() == "DNEOENV01"


class _NoLookups:
    def users_info(self, *, user):  # pragma: no cover - must not be called
        raise AssertionError("self-pair must not be looked up")


def test_privacy_posture_reads_neutral_env_name(box, monkeypatch):
    from neo.core import privacy_posture as pp
    monkeypatch.setenv("NEO_SLACK_BOT_USER_ID", "UBOT00001")
    # Unconfigured primary: the pair is never 'self'.
    assert pp._resolve_id(pp.PRIMARY_ID_ENV, None) == ""
    monkeypatch.setenv(OLD_POSTURE_ID, "ULEGACY01")
    assert pp.classify_channel(["ULEGACY01", "UBOT00001"], _NoLookups()) == "self"
    monkeypatch.setenv("NEO_SLACK_PRIMARY_USER_ID", "UNEUTRAL1")
    assert pp.classify_channel(["UNEUTRAL1", "UBOT00001"], _NoLookups()) == "self"
    assert pp._resolve_id(pp.PRIMARY_ID_ENV, "UOVERRIDE") == "UOVERRIDE"
