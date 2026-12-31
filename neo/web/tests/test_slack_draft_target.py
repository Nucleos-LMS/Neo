"""A Slack draft card names its destination the way a person reads it.

Mutation checks: drop the memo in label_for and the one-lookup test fails;
drop the ``_target`` line in _project_message and the projection test fails;
drop the slack branch in _update_task_draft and the retarget test fails.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.domain.app_plugins.slack import target as st  # noqa: E402


class _FakeClient:
    def __init__(self, outer):
        self.outer = outer

    def conversations_info(self, channel):
        self.outer.calls.append(("info", channel))
        return {"channel": self.outer.convos.get(channel, {})}


class _FakeSlack:
    def __init__(self):
        self.calls: list[tuple] = []
        self.users = {"U0CASEYEXA": "Casey Example"}
        self.channels = {"C0QACHANNEL": "qa", "C0GROUPMPDM": "mpdm-neobot--alex--example.blair--casey.example-1"}
        self.group_dms = [{"id": "G0GROUPABC", "name": "Blair Example, Casey Example", "kind": "group_dm"},
                          {"id": "C0GROUPMPDM", "name": "Alex Example, Blair Example, Casey Example", "kind": "group_dm"}]
        self.convos = {"D0CASEYDMXY": {"user": "U0CASEYEXA"}}
        self.by_name = {"devops": "C0DEVOPSCHN", "qa": "C0QACHANNEL"}

    def _client(self):
        return _FakeClient(self)

    def resolve_channel(self, name):
        self.calls.append(("resolve", name))
        return self.by_name.get(name.lstrip("#"))

    def _display_name(self, uid):
        self.calls.append(("user", uid))
        return self.users.get(uid, uid)

    def channel_name(self, cid):
        self.calls.append(("channel", cid))
        return self.channels.get(cid)

    def list_channels(self, limit=1000):
        self.calls.append(("list",))
        return list(self.group_dms)


@pytest.fixture(autouse=True)
def _fake(monkeypatch):
    fake = _FakeSlack()
    monkeypatch.setattr(st, "_slack_api", lambda: fake)
    st.reset()
    yield fake
    st.reset()


def test_a_user_id_becomes_the_persons_name(_fake):
    assert st.label_for({"channel": "U0CASEYEXA"}) == {"label": "Casey Example", "kind": "user", "raw": "U0CASEYEXA"}


def test_channel_ids_hash_names_group_dms_and_emails(_fake):
    assert st.label_for({"channel": "C0QACHANNEL"})["label"] == "qa"
    assert st.label_for({"channel": "C0QACHANNEL"})["kind"] == "channel"
    assert st.label_for({"channel": "#qa"}) == {"label": "qa", "kind": "channel", "raw": "#qa"}
    assert st.label_for({"channel": "G0GROUPABC"}) == {"label": "Blair Example, Casey Example", "kind": "group_dm", "raw": "G0GROUPABC"}
    assert st.label_for({"to": "casey@example.com"}) == {"label": "casey@example.com", "kind": "user", "raw": "casey@example.com"}
    assert st.label_for({"to": ["a@b.com", "c@d.example"]})["label"] == "a@b.com"
    assert st.label_for({}) is None


def test_channel_wins_over_to_like_the_send_path(_fake):
    assert st.label_for({"channel": "#qa", "to": "U0CASEYEXA"})["label"] == "qa"


def test_lookups_are_memoised_and_a_dead_id_does_not_retry(_fake):
    for _ in range(5):
        st.label_for({"channel": "U0CASEYEXA"})
    assert _fake.calls.count(("user", "U0CASEYEXA")) == 1
    out = st.label_for({"channel": "U0DEADBEEF"})
    assert out == {"label": "U0DEADBEEF", "kind": "unknown", "raw": "U0DEADBEEF"}
    st.label_for({"channel": "U0DEADBEEF"})
    assert _fake.calls.count(("user", "U0DEADBEEF")) == 1


def test_no_slack_at_all_still_labels(monkeypatch):
    monkeypatch.setattr(st, "_slack_api", lambda: None)
    st.reset()
    assert st.label_for({"channel": "U0CASEYEXA"})["label"] == "U0CASEYEXA"
    assert st.label_for({"channel": "#qa"})["label"] == "qa"


def test_the_thread_projection_carries_the_label_for_slack_drafts(_fake):
    from neo.web.routes.tasks import _project_message
    row = {"id": 9, "author": "echo", "source": "vulcan", "kind": "draft", "created_at": 1,
           "draft_id": "slack-abc", "draft_meta_json": json.dumps({"type": "slack", "channel": "U0CASEYEXA", "body": "hi"})}
    out = _project_message(dict(row))
    assert out["draft_meta"]["_target"] == {"label": "Casey Example", "kind": "user", "raw": "U0CASEYEXA"}
    email_row = dict(row, draft_meta_json=json.dumps({"type": "email", "to": ["a@b.com"]}))
    assert "_target" not in _project_message(email_row)["draft_meta"]


def test_retargeting_a_slack_draft_keeps_one_destination():
    """Picking a person clears the channel and vice versa — the send path
    takes ``channel`` first, so a stale one would silently win."""
    from neo.web.routes.tasks import _slack_retarget
    meta = {"type": "slack", "channel": "U0CASEYEXA", "body": "hi"}
    assert _slack_retarget(meta, {"to": "casey@example.com"}) == {"to": "casey@example.com", "channel": ""}
    assert _slack_retarget(meta, {"channel": "#qa"}) == {"channel": "#qa", "to": ""}
    assert _slack_retarget(meta, {"body": "x"}) == {"body": "x"}
    assert _slack_retarget({"type": "email"}, {"to": ["a@b.com"]}) == {"to": ["a@b.com"]}


def test_humanize_body_resolves_a_raw_mention(_fake):
    assert st.humanize_body("<@U0CASEYEXA> can you take this?") == "@Casey Example can you take this?"


def test_humanize_body_leaves_a_dead_id_and_non_mentions_alone(_fake):
    assert st.humanize_body("no mentions here") == "no mentions here"
    assert st.humanize_body("<@U0DEADBEEF> ping") == "<@U0DEADBEEF> ping"
    assert st.humanize_body("") == ""
    assert st.humanize_body(None) is None


def test_humanize_body_handles_multiple_and_piped_mentions(_fake):
    body = "<@U0CASEYEXA> loop in <@U0CASEYEXA|casey> too"
    assert st.humanize_body(body) == "@Casey Example loop in @Casey Example too"


def test_the_thread_projection_humanizes_mentions_in_the_body(_fake):
    from neo.web.routes.tasks import _project_message
    row = {"id": 10, "author": "echo", "source": "vulcan", "kind": "draft", "created_at": 1,
           "draft_id": "slack-def", "draft_meta_json": json.dumps(
               {"type": "slack", "channel": "#devops", "body": "<@U0CASEYEXA> fyi"})}
    out = _project_message(dict(row))
    assert out["draft_meta"]["body"] == "@Casey Example fyi"


def test_dms_group_dms_and_bare_channel_names_read_right(_fake):
    """What the live thread API showed before this: a C… group
    DM labelled "mpdm-neobot--alex--…-1", a D… DM unresolved, and a bare
    "devops" shown as a person."""
    assert st.label_for({"channel": "D0CASEYDMXY"}) == {"label": "Casey Example", "kind": "user", "raw": "D0CASEYDMXY"}
    assert st.label_for({"channel": "C0GROUPMPDM"}) == {"label": "Alex Example, Blair Example, Casey Example", "kind": "group_dm", "raw": "C0GROUPMPDM"}
    assert st.label_for({"channel": "devops"}) == {"label": "devops", "kind": "channel", "raw": "devops"}
    assert st.label_for({"to": "Blair Example"})["kind"] == "user"          # a name with a space is a person
    assert st.label_for({"to": "a@b.com"})["kind"] == "user"             # an email is a person
