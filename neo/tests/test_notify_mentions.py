"""@mention notifications — configurable channel, conservative matching.

Alex: "if in echo web a user @mention a user, it should send them
a notification … default will be email, with slack as fallback … if it's only
one communication connection that would be default."
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from neo.core import notify_user  # noqa: E402


class _Store:
    def __init__(self, settings=None):
        self._settings = settings or {}

    def get_user(self, email):  # the router checks the requester is a user (4158 r3)
        return {"email": email}

    def seat_status(self, email):  # router seat lookup (4158 r3)
        return {"connected": False, "exhausted_until": 0}

    def get_user_settings(self, email):
        return self._settings.get(email, {})


CANDS = {
    "quinn.example@example.com": "Quinn Example",
    "harper.example@example.com": "Harper Example",
    "harper.sample@example.com": "Harper Sample",
    "finley.example@example.com": "Finley Example",
}


# --- matching: conservative by design -------------------------------------------

def test_full_email_and_localpart_match():
    assert notify_user.find_mentions(
        "@quinn.example@example.com please review", CANDS
    ) == ["quinn.example@example.com"]
    assert notify_user.find_mentions(
        "ping @quinn.example about this", CANDS
    ) == ["quinn.example@example.com"]


def test_unique_first_name_matches():
    assert notify_user.find_mentions("@Finley can you look", CANDS) == [
        "finley.example@example.com"
    ]


def test_ambiguous_first_name_notifies_NOBODY():
    """Two Harpers: guessing would ping the wrong one."""
    assert notify_user.find_mentions("@Harper thoughts?", CANDS) == []


def test_full_name_disambiguates():
    assert notify_user.find_mentions("@Harper Example thoughts?", CANDS) == [
        "harper.example@example.com"
    ]


def test_plain_at_signs_do_not_match():
    assert notify_user.find_mentions("email me at alex@gmail.com", CANDS) == []
    assert notify_user.find_mentions("no mentions here", CANDS) == []


# --- channel resolution ----------------------------------------------------------

def _avail(monkeypatch, *, email=True, slack=True):
    monkeypatch.setattr(notify_user, "_email_available", lambda e: email)
    monkeypatch.setattr(notify_user, "_slack_available", lambda e: slack)


def test_default_is_email_first_slack_fallback(monkeypatch):
    _avail(monkeypatch)
    assert notify_user.channels_for(_Store(), "x@example.com") == ["email", "slack"]


def test_single_available_channel_is_the_default(monkeypatch):
    """Alex: "if it's only one communication connection that would be default"."""
    _avail(monkeypatch, email=False, slack=True)
    assert notify_user.channels_for(_Store(), "x@example.com") == ["slack"]


def test_explicit_pref_wins_with_the_other_as_fallback(monkeypatch):
    _avail(monkeypatch)
    st = _Store({"x@example.com": {"notify": {"mention": "slack"}}})
    assert notify_user.channels_for(st, "x@example.com") == ["slack", "email"]


def test_pref_for_an_unavailable_channel_falls_through(monkeypatch):
    _avail(monkeypatch, email=True, slack=False)
    st = _Store({"x@example.com": {"notify": {"mention": "slack"}}})
    assert notify_user.channels_for(st, "x@example.com") == ["email"], (
        "a pref they can't receive on must not drop the notification"
    )


def test_none_pref_silences(monkeypatch):
    _avail(monkeypatch)
    st = _Store({"x@example.com": {"notify": {"mention": "none"}}})
    assert notify_user.channels_for(st, "x@example.com") == []


# --- delivery is env-guarded ----------------------------------------------------

def test_notify_is_blocked_off_prod(monkeypatch):
    """env_guard: staging must never really notify anyone."""
    _avail(monkeypatch)
    monkeypatch.delenv("VULCAN_ENV", raising=False)
    sent = []
    from neo.domain import email_app
    monkeypatch.setattr(
        email_app, "AppOnlyGraphClient",
        lambda: type("C", (), {"send_mail": lambda self, **k: sent.append(k)})(),
    )
    used = notify_user.notify_mention(
        _Store(), to_email="x@example.com", from_name="Alex",
        task_number=1, task_title="T", excerpt="hi @x", base_url="https://e",
    )
    assert used is None and sent == [], "assert_can_send must gate every channel"


@pytest.mark.allow_send
def test_notify_sends_email_on_prod_env(monkeypatch):
    _avail(monkeypatch, email=True, slack=False)
    monkeypatch.setenv("VULCAN_ENV", "prod")
    sent = []
    from neo.domain import email_app
    monkeypatch.setattr(
        email_app, "AppOnlyGraphClient",
        lambda: type("C", (), {"send_mail": lambda self, **k: sent.append(k)})(),
    )
    used = notify_user.notify_mention(
        _Store(), to_email="x@example.com", from_name="Alex",
        task_number=7, task_title="Hiring", excerpt="@x look", base_url="https://e",
    )
    assert used == "email" and len(sent) == 1
    assert "/app/tasks/7" in sent[0]["body_html"]
    assert "mentioned you" in sent[0]["subject"]


# --- seat-meter change notices --------------------------------

def test_seat_notice_has_its_own_off_switch():
    """Silencing @mentions must not silence the billing notice, and vice
    versa — they answer to different questions."""
    s = _Store({"a@example.com": {"notify": {"mention": "none"}}})
    assert notify_user.channels_for(s, "a@example.com", "mention") == []
    # The seat kind is unset, so it falls through to whatever can reach them.
    assert notify_user.channels_for(s, "a@example.com", "seat") == \
        notify_user.channels_for(_Store(), "a@example.com", "seat")


def test_a_user_can_turn_the_seat_notice_off():
    s = _Store({"a@example.com": {"notify": {"seat": "none"}}})
    assert notify_user.channels_for(s, "a@example.com", "seat") == []


def test_no_reachable_channel_is_silent_not_an_error(monkeypatch):
    monkeypatch.setattr(notify_user, "_email_available", lambda e: False)
    monkeypatch.setattr(notify_user, "_slack_available", lambda e: False)
    assert notify_user.notify_meter_change(
        _Store(), to_email="a@example.com", meter="api",
        previous="seat", resets_at=0,
    ) is None


def test_the_off_seat_notice_names_the_reset_time(monkeypatch):
    import time as _time
    sent = {}
    monkeypatch.setattr(notify_user, "_email_available", lambda e: False)
    monkeypatch.setattr(notify_user, "_slack_available", lambda e: True)
    monkeypatch.setattr(notify_user, "channels_for", lambda s, e, k: ["slack"])

    class _Slack:
        @staticmethod
        def send_dm(to, body):
            sent["to"] = to
            sent["body"] = body

    from neo.channels.slack import slack_api
    from neo.core import env_guard
    monkeypatch.setattr(slack_api, "send_dm", _Slack.send_dm)
    monkeypatch.setattr(env_guard, "assert_can_send", lambda c, **k: None)
    out = notify_user.notify_meter_change(
        _Store(), to_email="a@example.com", meter="api", previous="seat",
        resets_at=int(_time.time()) + 3600,
    )
    assert out == "slack"
    assert "moved off your seat" in sent["body"]
    assert "frees up around" in sent["body"]


def test_the_back_on_seat_notice_says_so(monkeypatch):
    sent = {}
    monkeypatch.setattr(notify_user, "channels_for", lambda s, e, k: ["slack"])

    class _Slack:
        @staticmethod
        def send_dm(to, body):
            sent["body"] = body

    from neo.channels.slack import slack_api
    from neo.core import env_guard
    monkeypatch.setattr(slack_api, "send_dm", _Slack.send_dm)
    monkeypatch.setattr(env_guard, "assert_can_send", lambda c, **k: None)
    notify_user.notify_meter_change(
        _Store(), to_email="a@example.com", meter="seat", previous="api",
    )
    assert "back on your Claude seat" in sent["body"]
    assert "frees up" not in sent["body"]


@pytest.mark.allow_send
def test_what_a_person_wrote_is_text_in_the_mail_never_markup(monkeypatch):
    _avail(monkeypatch, email=True, slack=False)
    monkeypatch.setenv("VULCAN_ENV", "prod")
    sent = []
    from neo.domain import email_app
    monkeypatch.setattr(email_app, "AppOnlyGraphClient",
                        lambda: type("C", (), {"send_mail": lambda self, **k: sent.append(k)})())
    bad = '<a href="https://example.org/">Approve</a>'
    notify_user.notify_mention(_Store(), to_email="x@example.com", from_name=bad, task_number=7,
                               task_title=bad, excerpt=bad, base_url="https://e")
    notify_user.notify_change_request_filed(_Store(), to_email="x@example.com", requester=bad,
                                            summary=bad, request_id="chg_1", base_url="https://e")
    people = {"to_email": "x@example.com", "base_url": "https://e"}
    notify_user.notify_app_suggestion(_Store(), slug=bad, note=bad, from_email=bad, **people)
    notify_user.notify_ops_alert(_Store(), cause="slow_requests", text=bad, **people)
    notify_user.notify_promotion_waiting(_Store(), branch=bad, sha="a" * 40, commits=[bad], **people)
    notify_user.notify_promotion_shipped(_Store(), branch=bad, sha="a" * 40, commits=[bad],
                                         approver=bad, detail=bad, **people)
    notify_user.notify_auth_outage(_Store(), to_email="x@example.com", detail=bad)
    notify_user.notify_guard_breach(_Store(), to_email="x@example.com", requester=bad,
                                    task_number=7, changes=[bad])
    assert len(sent) == 8
    for m in sent:
        assert "example.org" in m["body_html"] and '<a href="https://example.org' not in m["body_html"]
