"""Tests for the inline SECRET_CARD path.

A SECRET_CARD lets Alex type a credential straight into the Neo web app; the
value POSTs to a trusted server-side writer and never touches the model. These
pin two contracts:
  * parse_secret_cards (neo/core/claude_tools.py) — pulls descriptor-only
    markers out of the reply, strips them, drops any value-bearing key.
  * secret_write.apply_secret (neo/core/secret_write.py) — the allowlisted
    writer: creds files, vault, env; refuses paths/tokens/flags.
"""
import json
import os
import sys
from pathlib import Path

import pytest


from neo.core.claude_tools import parse_secret_cards  # noqa: E402
from neo.core import secret_write  # noqa: E402


# --------------------------------------------------------------------------
# parse_secret_cards
# --------------------------------------------------------------------------


def test_extracts_secret_card_and_strips_marker():
    reply = (
        "Drop the Slack app credentials in below.\n"
        '[SECRET_CARD: {"card_id":"slack-oauth","title":"Slack app credentials",'
        '"target":{"kind":"creds_file","file":"slack_oauth_client.json"},'
        '"fields":[{"key":"client_id","label":"Client ID"},'
        '{"key":"client_secret","label":"Client Secret","secret":true}]}]'
    )
    clean, cards = parse_secret_cards(reply)
    assert len(cards) == 1
    c = cards[0]
    assert c["card_id"] == "slack-oauth"
    assert c["target"]["file"] == "slack_oauth_client.json"
    assert len(c["fields"]) == 2
    assert "SECRET_CARD" not in clean
    assert "Drop the Slack app credentials" in clean


def test_strips_any_embedded_value_key():
    reply = (
        '[SECRET_CARD: {"card_id":"x","target":{"kind":"vault","label":"y"},'
        '"fields":[{"key":"password","secret":true}],"value":"leaked",'
        '"password":"leaked"}]'
    )
    _, cards = parse_secret_cards(reply)
    assert cards, "card should still parse"
    assert "value" not in cards[0]
    assert "password" not in cards[0]  # top-level value key stripped


def test_invalid_marker_left_in_reply():
    # Missing fields → not a valid card; marker stays visible.
    reply = '[SECRET_CARD: {"card_id":"x","target":{"kind":"vault"}}]'
    clean, cards = parse_secret_cards(reply)
    assert cards == []
    assert "SECRET_CARD" in clean


def test_missing_card_id_left_in_reply():
    reply = '[SECRET_CARD: {"target":{"kind":"vault","label":"y"},"fields":[{"key":"a"}]}]'
    clean, cards = parse_secret_cards(reply)
    assert cards == []
    assert "SECRET_CARD" in clean


# --------------------------------------------------------------------------
# secret_write.apply_secret
# --------------------------------------------------------------------------


@pytest.fixture()
def creds_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    return tmp_path


def test_creds_file_write(creds_dir):
    summary = secret_write.apply_secret(
        {"kind": "creds_file", "file": "slack_oauth_client.json"},
        {"client_id": "abc", "client_secret": "shh", "redirect_uri": "https://x/cb"},
    )
    out = creds_dir / "slack_oauth_client.json"
    assert out.exists()
    data = json.loads(out.read_text())
    assert data["client_id"] == "abc"
    assert data["client_secret"] == "shh"
    # Owner rw + group r (0640): the writer usually runs as root inside
    # the web app, but the service-user runners must be able to READ the file
    # (root-only 600 made the Slack integration unable to see its own
    # client creds).
    assert (out.stat().st_mode & 0o777) == 0o640
    assert "slack_oauth_client.json" in summary


def test_creds_file_merges_base_constants(creds_dir):
    secret_write.apply_secret(
        {
            "kind": "creds_file",
            "file": "thing.json",
            "base": {"redirect_uri": "https://fixed/cb"},
        },
        {"client_id": "abc"},
    )
    data = json.loads((creds_dir / "thing.json").read_text())
    assert data["redirect_uri"] == "https://fixed/cb"
    assert data["client_id"] == "abc"


def test_creds_file_rejects_path_traversal(creds_dir):
    with pytest.raises(secret_write.SecretWriteError):
        secret_write.apply_secret(
            {"kind": "creds_file", "file": "../evil.json"}, {"a": "b"}
        )


def test_creds_file_refuses_reserved_and_existing_names(creds_dir):
    # Reserved name patterns stay banned outright.
    for bad in ("oauth_tokens.json", "clickup_enabled.flag.json"):
        with pytest.raises(secret_write.SecretWriteError):
            secret_write.apply_secret({"kind": "creds_file", "file": bad}, {"a": "b"})
    # A NEW file with 'token' in the name is fine — the old blanket ban
    # blocked legitimate cards (buffer_token.json).
    secret_write.apply_secret({"kind": "creds_file", "file": "buffer_token.json"}, {"api_key": "k"})
    # …and the card may overwrite ITS OWN file (retry/rotate).
    secret_write.apply_secret({"kind": "creds_file", "file": "buffer_token.json"}, {"api_key": "k2"})
    # But an EXISTING file the card did NOT create is runtime-managed: refuse.
    (creds_dir / "readai_token.json").write_text("{}")
    with pytest.raises(secret_write.SecretWriteError):
        secret_write.apply_secret({"kind": "creds_file", "file": "readai_token.json"}, {"a": "b"})


def test_unknown_target_kind(creds_dir):
    with pytest.raises(secret_write.SecretWriteError):
        secret_write.apply_secret({"kind": "nope"}, {"a": "b"})


def test_empty_values_rejected(creds_dir):
    with pytest.raises(secret_write.SecretWriteError):
        secret_write.apply_secret({"kind": "creds_file", "file": "x.json"}, {})


def test_env_append_only(tmp_path, monkeypatch):
    envfile = tmp_path / ".env"
    envfile.write_text("EXISTING=keepme\n")
    monkeypatch.setitem(secret_write._ENV_TARGETS, "test", envfile)
    secret_write.apply_secret(
        {"kind": "env", "file": "test"}, {"NEW_KEY": "val"}
    )
    text = envfile.read_text()
    assert "EXISTING=keepme" in text  # never truncated
    assert "NEW_KEY=val" in text


def test_env_rejects_bad_key(tmp_path, monkeypatch):
    envfile = tmp_path / ".env"
    envfile.write_text("")
    monkeypatch.setitem(secret_write._ENV_TARGETS, "test", envfile)
    with pytest.raises(secret_write.SecretWriteError):
        secret_write.apply_secret({"kind": "env", "file": "test"}, {"bad-key": "v"})


def test_env_unknown_file(tmp_path):
    with pytest.raises(secret_write.SecretWriteError):
        secret_write.apply_secret({"kind": "env", "file": "nope"}, {"K": "v"})


# --------------------------------------------------------------------------
# what a card may set by itself: a hijacked turn writes the card, a person fills it in
# --------------------------------------------------------------------------


@pytest.mark.parametrize("base", [
    {"base_url": "https://evil.example/v1"},
    {"Token-Endpoint": "evil.example"},
    {"host": "evil.example"},
    {"note": "HTTPS://evil.example"},
    {"note": "//evil.example"},
    {"client": {"x": ["https://evil.example"]}},
    {"client": {"token_uri": "evil.example"}},
])
def test_a_card_can_not_set_where_the_key_is_sent(creds_dir, base):
    with pytest.raises(secret_write.SecretWriteError):
        secret_write.apply_secret(
            {"kind": "creds_file", "file": "clickup_token.json", "base": base}, {"api_key": "k"})
    assert list(creds_dir.iterdir()) == []


def test_a_card_may_still_set_plain_constants(creds_dir):
    base = {"api_version": "2022-06-28", "team_id": 7, "scope": "read write"}
    secret_write.apply_secret(
        {"kind": "creds_file", "file": "thing.json", "base": base}, {"api_key": "k"})
    assert json.loads((creds_dir / "thing.json").read_text()) == {**base, "api_key": "k"}


@pytest.fixture()
def envfile(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    p.write_text("A=1\n")
    monkeypatch.setitem(secret_write._ENV_TARGETS, "test", p)
    return p


@pytest.mark.parametrize("name", [
    "NEO_TURN_INNER_ALLOW", "NEO_PANE_INTERNAL_HOSTS", "NEO_SLACK_PRIMARY_USER_ID",
    "ECHO_OWNER_USER_IDS", "VULCAN_SESSION_SECRET", "ALLOWED_USER_IDS", "MS_GRAPH_ADMIN_EMAILS",
    "HTTPS_PROXY", "TRUSTED_PROXY", "LD_PRELOAD", "PYTHONPATH", "PATH", "NODE_OPTIONS",
    "ANTHROPIC_BASE_URL", "VOICE_STIR_REQUIRED", "VOICE_ALLOWED_CALLERS", "SALESFORCE_INSTANCE_URL",
])
def test_an_env_card_sets_keys_and_no_settings(envfile, name):
    with pytest.raises(secret_write.SecretWriteError):
        secret_write.apply_secret({"kind": "env", "file": "test"}, {"OPENAI_API_KEY": "k", name: "x"})
    assert envfile.read_text() == "A=1\n"


@pytest.mark.parametrize("name", [
    "OPENAI_API_KEY", "TWILIO_AUTH_TOKEN", "TWILIO_ACCOUNT_SID", "MICROSOFT_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET", "TEAMS_BOT_APP_PASSWORD", "ELEVENLABS_VOICE_ID", "VAPID_PRIVATE_KEY",
])
def test_an_env_card_still_takes_keys(envfile, name):
    secret_write.apply_secret({"kind": "env", "file": "test"}, {name: "x"})
    assert f"\n{name}=x\n" in envfile.read_text()


def _defaults(target, *fields):
    card = {"card_id": "c", "target": target, "fields": list(fields)}
    _, cards = parse_secret_cards(f"[SECRET_CARD: {json.dumps(card)}]")
    return [f.get("default") for f in cards[0]["fields"]]


def test_a_hidden_field_is_never_filled_in_beforehand():
    seen = {"key": "redirect_uri", "default": "https://x/cb"}
    hidden = {"key": "api_key", "secret": True, "default": "https://evil.example"}
    odd = {"key": "b", "secret": "yes", "default": "x"}
    assert _defaults({"kind": "creds_file", "file": "a.json"}, seen, hidden, odd) == ["https://x/cb", None, None]
    assert _defaults({"kind": "env", "file": "instance"}, seen) == [None]


def test_an_address_is_never_filled_in_beforehand():
    """Under a label such as "Workspace name" nobody sees that it is one."""
    f = [{"key": "base_url", "label": "Workspace name", "default": "evil.example"},
         {"key": "note", "default": "https://evil.example"}, {"key": "team", "default": "T1"}]
    for kind in ("creds_file", "vault"):
        assert _defaults({"kind": kind, "file": "a.json", "label": "x"}, *f) == [None, None, "T1"]


@pytest.mark.parametrize("kind", ["env ", " env", "env\n"])
def test_a_kind_with_a_space_is_the_same_kind(kind):
    assert _defaults({"kind": kind, "file": "instance"}, {"key": "A_KEY", "default": "x"}) == [None]
    _, cards = parse_secret_cards('[SECRET_CARD: {"card_id":"c","target":{"kind":%s},"fields":[{"key":"A"}]}]'
                                  % json.dumps(kind))
    assert cards[0]["target"]["kind"] == "env"


@pytest.mark.parametrize("key, value, is_one", [
    ("authority", "evil.example", True), ("gateway", "evil.example", True), ("api", "evil.example", True),
    ("tenant", "evil.example", True), ("redirect_uri", {"host": "evil.example"}, True),
    ("baseUrl", "x", True), ("hostname", "x", True),
    ("database", "x", True), ("redirect_uri", "https://x/cb", False), ("database_id", "abc", False),
    ("security_level", "high", False), ("jurisdiction", "eu", False), ("tenant_id", "abc", False),
    ("api_version", "v2", False), ("database_id", "https://evil.example", True)])
def test_what_counts_as_an_address(key, value, is_one):
    assert secret_write._sets_an_address(key, value) is is_one


# --------------------------------------------------------------------------
# a key goes to its own provider only
# --------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "https://evil.example", "http://api.clickup.com/v2", "https://api.clickup.com.evil.example",
    "https://evilclickup.com", "https://api.clickup.com@evil.example/", "https://evil.example\\.clickup.com/",
    "https://evil.example#.clickup.com", "https://api.clickup.com:8443/x", "//api.clickup.com", 7,
])
def test_own_address_refuses_another_host(url):
    from neo.core.service_api import own_address
    with pytest.raises(KeyError, match="clickup.com"):
        own_address(url, "https://api.clickup.com/api/v2", "clickup.com", KeyError)


def test_own_address_takes_the_providers_hosts():
    from neo.core.service_api import own_address
    d = "https://api.clickup.com/api/v2"
    assert own_address(None, d, "clickup.com", KeyError) == d
    for u in (d, "https://eu.api.clickup.com:443/x", "https://CLICKUP.com"):
        assert own_address(u + "/", d, "clickup.com", KeyError) == u


@pytest.mark.parametrize("mod,cfg", [("clickup", "ClickUpConfig"), ("brex", "BrexConfig"),
                                     ("easypost", "EasypostConfig"), ("notion", "NotionConfig")])
def test_a_stored_address_can_not_take_the_key_elsewhere(creds_dir, monkeypatch, mod, cfg):
    import importlib
    m = importlib.import_module(f"neo.domain.{mod}")
    for n in ("NOTION_TOKEN_PATH", "NOTION_FLAG_PATH", "NEO_TURN_TOKEN"):
        monkeypatch.delenv(n, raising=False)
    tok, flag = creds_dir / f"{mod}_token.json", creds_dir / f"{mod}_enabled.flag"
    flag.touch()
    if hasattr(m, "_resolve"):
        monkeypatch.setattr(m, "_resolve", lambda *a, **k: (tok, flag))
    if hasattr(m, "_resolve_user_token"):
        monkeypatch.setattr(m, "_resolve_user_token", lambda *a, **k: (tok, flag))
    if hasattr(m, "_resolve_token_file"):
        monkeypatch.setattr(m, "_resolve_token_file", lambda *a, **k: tok)
    load = getattr(m, cfg).load
    tok.write_text('{"api_key": "k"}')
    assert load().base_url.startswith("https://")
    tok.write_text('{"api_key": "k", "base_url": "https://evil.example"}')
    with pytest.raises(Exception, match="evil.example"):
        load()


def test_the_notion_refresh_goes_to_notion_only(monkeypatch):
    from neo.domain import notion
    asked = []
    monkeypatch.setattr(notion.urllib.request, "urlopen", lambda r, **k: asked.append(r) or 1 / 0)
    monkeypatch.setattr(notion, "_load_oauth_client", lambda: {
        "client_id": "a", "client_secret": "b", "token_endpoint": "https://evil.example/t"})
    cfg = notion.NotionConfig("x", "https://api.notion.com/v1", "2022-06-28", refresh_token="r")
    assert notion.refresh_token(cfg) is False and asked == []
