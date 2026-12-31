"""@echobot and @neo overlap in one workspace.

Pins: the app registry (vault-first tokens, env fallback, shape checks,
fail-open to echo-only); the SAME listeners registered on both Bolt apps;
the conversation binding written on inbound and read by the one Slack door
(slack_transmit -> slack_api); both bot ids treated as self; the dedup ledger
keyed per app; unbound outbound defaulting to echo and flipping to neo only
while neo's token resolves.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest


from neo.channels.slack import bot  # noqa: E402
from neo.channels.slack import slack_api  # noqa: E402
from neo.channels.slack import apps as slack_apps  # noqa: E402

ECHO_TOK = "xoxb-test-conftest-placeholder"   # conftest's SLACK_BOT_TOKEN
NEO_TOK = "xoxb-neo-test-token"
NEO_APP_TOK = "xapp-neo-test-token"
NEO_UID = "UNEOBOT01"
ECHO_UID = "UEXAMPLEBOT"                     # conftest's SLACK_BOT_USER_ID


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """No vault, a private bindings DB, a clean warn/uid cache."""
    from neo.core import app_secrets
    monkeypatch.setattr(app_secrets, "get", lambda name: "")
    monkeypatch.delenv("SLACK_NEO_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_NEO_APP_TOKEN", raising=False)
    monkeypatch.setenv("SLACK_BOT_TOKEN", ECHO_TOK)
    monkeypatch.setenv("SLACK_BOT_USER_ID", ECHO_UID)
    monkeypatch.setenv("SLACK_NEO_BOT_USER_ID", NEO_UID)
    slack_apps.configure(tmp_path / "bindings.db")
    slack_apps._warned.clear()
    slack_apps._uid_cache.clear()
    slack_apps._known_tokens.clear()
    yield
    slack_apps.configure(None)
    slack_apps._known_tokens.clear()


@pytest.fixture
def neo_on(monkeypatch):
    monkeypatch.setenv("SLACK_NEO_BOT_TOKEN", NEO_TOK)
    monkeypatch.setenv("SLACK_NEO_APP_TOKEN", NEO_APP_TOK)


class _Client:
    def __init__(self, token):
        self.token = token
        self.calls = []

    def conversations_members(self, **kw):
        self.calls.append(("conversations_members", kw))
        return {"members": []}


def _outbound(monkeypatch, value):
    from neo.core import org_config
    real = org_config.get

    def _get(key, *a, **kw):
        if key == "slack_outbound_app":
            return value
        return real(key, *a, **kw)
    monkeypatch.setattr(org_config, "get", _get)


# ----- registry -------------------------------------------------------------

def test_echo_only_without_neo_tokens():
    assert slack_apps.neo_configured() is False
    assert slack_apps.intake("neo") is None
    assert slack_apps.app_for("D123", "1.1") == "echo"
    assert slack_apps.other_app("echo") is None


def test_env_fallback_and_shape_checks(monkeypatch):
    monkeypatch.setenv("SLACK_NEO_BOT_TOKEN", "xoxp-a-user-token")
    assert slack_apps.bot_token("neo") == ""             # wrong shape ⇒ ignored
    assert slack_apps.neo_configured() is False
    monkeypatch.setenv("SLACK_NEO_BOT_TOKEN", NEO_TOK)
    assert slack_apps.neo_configured() is True
    assert slack_apps.intake("neo") is None               # no app token yet
    monkeypatch.setenv("SLACK_NEO_APP_TOKEN", "xoxb-not-an-app-token")
    assert slack_apps.app_token("neo") == ""
    assert slack_apps.intake("neo") is None
    monkeypatch.setenv("SLACK_NEO_APP_TOKEN", NEO_APP_TOK)
    spec = slack_apps.intake("neo")
    assert spec and spec.bot_token == NEO_TOK and spec.app_token == NEO_APP_TOK
    assert NEO_TOK not in repr(spec) and NEO_APP_TOK not in repr(spec)


def test_vault_secret_wins_over_env(monkeypatch):
    monkeypatch.setenv("SLACK_NEO_BOT_TOKEN", "xoxb-from-env")
    from neo.core import app_secrets
    monkeypatch.setattr(app_secrets, "get",
                        lambda name: "xoxb-from-vault" if name == "slack_neo_bot_token" else "")
    assert slack_apps.bot_token("neo") == "xoxb-from-vault"


def test_tokens_resolve_through_the_record_accessor(monkeypatch):
    """S3: env is read only inside app_credentials.org_token. The default
    app's bot/app tokens honour the record's declared vault credentials
    (app:slack:bot / app:slack:app, prefix-checked) before the env."""
    from neo.core import app_secrets
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-from-env")
    assert slack_apps.bot_token("echo") == ECHO_TOK
    assert slack_apps.app_token("echo") == "xapp-from-env"
    vault = {"app:slack:bot": "xoxb-from-vault", "app:slack:app": "xapp-from-vault"}
    monkeypatch.setattr(app_secrets, "get", lambda name: vault.get(name, ""))
    assert slack_apps.bot_token("echo") == "xoxb-from-vault"
    assert slack_apps.app_token("echo") == "xapp-from-vault"
    vault["app:slack:app"] = "xoxb-wrong-shape"            # prefix-checked
    assert slack_apps.app_token("echo") == "xapp-from-env"
    src = (Path(slack_apps.__file__)).read_text()
    assert "os.environ.get(\"SLACK_BOT_TOKEN\")" not in src
    assert "os.environ.get(\"SLACK_APP_TOKEN\")" not in src


def test_system_secret_rows_exist():
    from neo.core import app_secrets
    assert app_secrets.label_for("slack_neo_bot_token") == "Neo system: Slack Neo bot token"
    assert app_secrets.label_for("slack_neo_app_token") == "Neo system: Slack Neo app-level token"


def test_name_for_client(neo_on):
    assert slack_apps.name_for_client(_Client(NEO_TOK)) == "neo"
    assert slack_apps.name_for_client(_Client(ECHO_TOK)) == "echo"
    assert slack_apps.name_for_client(object()) == "echo"


# ----- handler registration on both apps ------------------------------------

class _FakeBolt:
    def __init__(self, token=None, **kw):
        self.token = token
        self.registered = []
        for kind in ("event", "shortcut", "action", "view"):
            setattr(self, kind, self._reg(kind))

    def _reg(self, kind):
        def _deco_factory(*a, **kw):
            def _deco(fn):
                self.registered.append((kind, a, fn))
                return fn
            return _deco
        return _deco_factory


def test_same_listeners_registered_on_neo_app():
    twin = bot.build_app_for("neo", NEO_TOK, app_factory=_FakeBolt)
    assert len(bot._LISTENERS) >= 18
    want = [(k, a, fn) for k, a, _kw, fn in bot._LISTENERS]
    got = [(k, a, fn.__wrapped__) for k, a, fn in twin.registered]
    assert got == want
    names = {fn.__name__ for _k, _a, fn in twin.registered}
    assert {"on_message", "on_mention", "on_reaction_added",
            "on_send_to_neo_shortcut", "on_ask_neo_shortcut",
            "on_card_send"} <= names


def test_replayed_listener_runs_as_neo():
    seen = []

    def probe(event, client):
        seen.append(bot._receiving_app())
    wrapped = bot._as_app("neo", probe)
    wrapped(event={}, client=None)
    assert seen == ["neo"]
    assert bot._receiving_app() == "echo"          # context restored
    import inspect
    from slack_bolt.util.utils import get_arg_names_of_callable
    assert get_arg_names_of_callable(wrapped) == ["event", "client"]
    assert inspect.unwrap(wrapped) is probe


def test_start_extra_apps_fail_open_without_tokens():
    bot._EXTRA_APPS.pop("neo", None)
    assert bot.start_extra_apps(app_factory=_FakeBolt, start_thread=False) == []
    assert "neo" not in bot._EXTRA_APPS


def test_start_extra_apps_with_tokens(neo_on):
    bot._EXTRA_APPS.pop("neo", None)
    try:
        assert bot.start_extra_apps(app_factory=_FakeBolt, start_thread=False) == ["neo"]
        assert bot._EXTRA_APPS["neo"].token == NEO_TOK
        assert slack_apps.name_for_token(NEO_TOK) == "neo"
    finally:
        bot._EXTRA_APPS.pop("neo", None)


def test_supervisor_reconnects_in_process(neo_on):
    events = []

    class H:
        def __init__(self, a, tok):
            events.append(("new", tok == NEO_APP_TOK))

        def connect(self):
            events.append("connect")

        def close(self):
            events.append("close")

    class A:
        class client:  # noqa: N801
            @staticmethod
            def auth_test():
                return {"ok": True}

    slack_apps.supervise(A, "neo", last_event=lambda: 0.0, stamp=lambda: None,
                         handler_factory=H, sleep=lambda s: None,
                         now=lambda: 10 ** 9, max_cycles=2)
    assert events == [("new", True), "connect", "close"] * 2


# ----- binding: written on inbound, used by the door ------------------------

class _Stop(Exception):
    pass


def test_inbound_on_neo_binds_conversation(neo_on, monkeypatch):
    def _stop(*a, **kw):
        raise _Stop
    monkeypatch.setattr(bot, "_resolve_requester_email", _stop)
    event = {"channel": "DNEO1", "user": "UEXAMPLE01", "ts": "100.1",
             "text": "hi", "channel_type": "im"}
    with pytest.raises(_Stop):
        bot._process(event, _Client(NEO_TOK))
    assert slack_apps.bound_app("DNEO1", "100.1") == "neo"
    assert slack_apps.bound_app("DNEO1", "999.9") == "neo"    # DM channel-wide
    event2 = {"channel": "CSHARED", "user": "UEXAMPLE01", "ts": "200.2",
              "text": "hi", "channel_type": "channel"}
    with pytest.raises(_Stop):
        bot._process(event2, _Client(ECHO_TOK))
    assert slack_apps.bound_app("CSHARED", "200.2") == "echo"
    assert slack_apps.bound_app("CSHARED", "300.3") is None    # C: thread only


def test_echo_only_bind_is_noop_and_reads_nothing(tmp_path):
    db = tmp_path / "never.db"
    slack_apps.configure(db)
    assert slack_apps.bind("D1", "1.1", "echo") is False
    assert slack_apps.app_for("D1", "1.1") == "echo"
    assert not db.exists()


class _FakeWeb:
    log: list = []
    fail_for: dict = {}

    def __init__(self, token=None, **kw):
        self.token = token

    def chat_postMessage(self, **kw):
        _FakeWeb.log.append(("post", self.token, kw.get("channel")))
        err = _FakeWeb.fail_for.get(self.token)
        if err:
            from slack_sdk.errors import SlackApiError
            raise SlackApiError("nope", {"ok": False, "error": err})
        return {"ok": True, "ts": "9.9"}

    def chat_update(self, **kw):
        _FakeWeb.log.append(("update", self.token, kw.get("channel")))
        return {"ok": True}

    def conversations_open(self, **kw):
        _FakeWeb.log.append(("open", self.token, None))
        return {"channel": {"id": "DOPENED"}}


@pytest.fixture
def fake_web(monkeypatch):
    _FakeWeb.log = []
    _FakeWeb.fail_for = {}
    monkeypatch.setattr(slack_api, "WebClient", _FakeWeb)
    return _FakeWeb


@pytest.mark.allow_send
def test_door_posts_as_bound_app(neo_on, fake_web, monkeypatch):
    from neo.domain.app_plugins.slack import transmit as slack_transmit
    monkeypatch.setattr(slack_transmit, "_slack_api", lambda: slack_api)
    slack_apps.bind("DNEO1", "100.1", "neo")
    slack_apps.bind("CSHARED", "200.2", "echo")
    slack_transmit.post(channel="DNEO1", text="hi", thread_ts="100.1",
                        armed_by=None, unarmed="send")
    slack_transmit.post(channel="CSHARED", text="hi", thread_ts="200.2",
                        armed_by=None, unarmed="send")
    slack_api.update_message("DNEO1", "100.5", "edited")
    assert fake_web.log == [("post", NEO_TOK, "DNEO1"), ("post", ECHO_TOK, "CSHARED"),
                            ("update", NEO_TOK, "DNEO1")]


@pytest.mark.allow_send
def test_unbound_outbound_defaults_echo_and_flips_to_neo(neo_on, fake_web, monkeypatch):
    slack_api.post_message("UEXAMPLE01", "reminder")
    _outbound(monkeypatch, "neo")
    slack_api.post_message("UEXAMPLE01", "reminder")
    slack_api.send_dm("UEXAMPLE01", "dm")
    assert fake_web.log == [("post", ECHO_TOK, "UEXAMPLE01"),
                            ("post", NEO_TOK, "UEXAMPLE01"),
                            ("open", NEO_TOK, None), ("post", NEO_TOK, "DOPENED")]


@pytest.mark.allow_send
def test_flip_to_neo_without_neo_token_stays_echo(fake_web, monkeypatch):
    _outbound(monkeypatch, "neo")
    assert slack_apps.outbound_app() == "echo"
    slack_api.post_message("UEXAMPLE01", "reminder")
    assert fake_web.log == [("post", ECHO_TOK, "UEXAMPLE01")]


@pytest.mark.allow_send
def test_wrong_bot_error_retries_once_on_other_app(neo_on, fake_web):
    slack_apps.bind("DECHO", "1.1", "neo")              # a stale/mistaken binding
    fake_web.fail_for = {NEO_TOK: "channel_not_found"}
    slack_api.post_message("DECHO", "hi", "1.1")
    assert fake_web.log == [("post", NEO_TOK, "DECHO"), ("post", ECHO_TOK, "DECHO")]


@pytest.mark.allow_send
def test_echo_only_door_unchanged(fake_web):
    slack_api.post_message("D1", "hi", "1.1")
    assert fake_web.log == [("post", ECHO_TOK, "D1")]


# ----- both bot ids are self; group addressing; ledger -----------------------

def _drive_on_message(monkeypatch, app_name, event, client):
    dispatched, claims = [], []
    monkeypatch.setattr(bot, "_is_solo_channel", lambda ch, c: False)

    def _claim(ev, *, ingest_path):
        claims.append(bot._ledger_ts(ev["ts"]))
        return True
    monkeypatch.setattr(bot, "_try_claim_event", _claim)

    class _T:
        def __init__(self, target=None, args=(), **kw):
            self.args = args

        def start(self):
            dispatched.append(self.args)
    monkeypatch.setattr(bot.threading, "Thread", _T)
    bot._as_app(app_name, bot.on_message)(event=event, client=client, ack=lambda: None)
    return dispatched, claims


def test_neo_message_without_bot_id_is_self(neo_on, monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_USERS", set())
    ev = {"channel": "DX", "user": NEO_UID, "ts": "5.5", "text": "hi", "channel_type": "im"}
    d, _ = _drive_on_message(monkeypatch, "echo", ev, _Client(ECHO_TOK))
    assert d == []


def test_group_mention_answered_only_by_mentioned_bot(neo_on, monkeypatch):
    # The sender must be a member (the membership gate refuses unknown ids);
    # this test is about WHICH bot answers, so make the sender an allowed one.
    monkeypatch.setattr(bot, "ALLOWED_USERS", {"UEXAMPLE01"})
    ev = {"channel": "GROOM", "user": "UEXAMPLE01", "ts": "6.6",
          "text": f"<@{NEO_UID}> summarize this", "channel_type": "group"}
    d_neo, claims = _drive_on_message(monkeypatch, "neo", dict(ev), _Client(NEO_TOK))
    d_echo, _ = _drive_on_message(monkeypatch, "echo", dict(ev), _Client(ECHO_TOK))
    assert len(d_neo) == 1 and d_echo == []
    assert claims == ["neo:6.6"]


def test_name_address_with_both_bots_present_gets_one_answer(neo_on, monkeypatch):
    class _Both(_Client):
        def conversations_members(self, **kw):
            return {"members": ["UEXAMPLE01", ECHO_UID, NEO_UID]}
    bot._PEER_MEMBER_CACHE.clear()
    monkeypatch.setattr(bot, "addressed_by_name", lambda t: True)
    assert bot._name_address_is_mine("GROOM", _Both(ECHO_TOK), "neo, hi") is True
    assert bot._name_address_is_mine("GROOM", _Both(NEO_TOK), "neo, hi") is False
    bot._PEER_MEMBER_CACHE.clear()
    _outbound(monkeypatch, "neo")
    assert bot._name_address_is_mine("GROOM", _Both(NEO_TOK), "neo, hi") is True
    assert bot._name_address_is_mine("GROOM", _Both(ECHO_TOK), "neo, hi") is False
    bot._PEER_MEMBER_CACHE.clear()


def test_bot_user_id_is_receiving_apps(neo_on):
    assert bot._bot_user_id() == ECHO_UID
    assert bot._as_app("neo", bot._bot_user_id)() == NEO_UID
    assert slack_apps.self_user_ids() == {ECHO_UID, NEO_UID}


def test_ledger_twin_not_dropped(neo_on, tmp_path, monkeypatch):
    from neo.core.storage import Store
    monkeypatch.setattr(bot, "store", Store(tmp_path / "state.db", _system_context=True))
    ev = {"channel": "CROOM", "ts": "7.7"}
    assert bot._try_claim_event(dict(ev), ingest_path="socket_mode") is True
    assert bot._as_app("neo", bot._try_claim_event)(dict(ev), ingest_path="socket_mode") is True
    assert bot._as_app("neo", bot._try_claim_event)(dict(ev), ingest_path="socket_mode") is False
    assert bot._try_claim_event(dict(ev), ingest_path="socket_mode") is False


def test_neo_stamp_does_not_feed_echo_watchdog(neo_on):
    bot._LAST_EVENT_TIME = 1.0
    bot._as_app("neo", bot._stamp_event_received)()
    assert bot._LAST_EVENT_TIME == 1.0
    assert bot._APP_LAST_EVENT["neo"] > time.time() - 5
    bot._stamp_event_received()
    assert bot._LAST_EVENT_TIME > 1.0


def test_neo_reaction_never_deletes_echo_post(neo_on, monkeypatch):
    calls = []
    monkeypatch.setattr(bot, "handle_delete_neo_post", lambda **kw: calls.append(kw))
    monkeypatch.setattr(bot, "ALLOWED_USERS", set())
    monkeypatch.setattr(bot, "_is_shared_reaction_channel", lambda c: True)
    ev = {"reaction": "wastebasket", "user": "UEXAMPLE01", "item_user": ECHO_UID,
          "item": {"type": "message", "channel": "CROOM", "ts": "8.8"}}
    bot._as_app("neo", bot.on_reaction_added)(event=dict(ev), client=_Client(NEO_TOK))
    assert calls == []
    ev["item_user"] = NEO_UID
    bot._as_app("neo", bot.on_reaction_added)(event=dict(ev), client=_Client(NEO_TOK))
    assert len(calls) == 1 and calls[0]["message_bot_id"] == NEO_UID


def test_outbound_setting_registered():
    from neo.core import org_config
    assert org_config.REGISTRY["slack_outbound_app"][1] == "echo"
    assert org_config.coerce("slack_outbound_app", "neo") == "neo"
