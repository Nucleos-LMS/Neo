"""Credential shape + slug seam.

``org_token`` checked a vault value only with ``startswith(prefix)``,
and only when the STORED record declared a prefix:
  * ``"xoxb-abc\\r\\nX-Injected: 1"`` came back as the bot token;
  * a stored slack record that lost ``prefix`` let ``xoxp-…`` act as the bot.
The whole value must be one token, and the SHIPPED declaration's prefix is a
floor no stored record can lower.

``re.match`` with ``$`` admits a trailing newline (``'slack\\n'`` was
registrable), and a member could register an app named "Slack" with the slack
icon beside the real one.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
for _p in (str(_REPO),):
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)
os.environ.setdefault("VULCAN_ENV", "dev")

# Tests import the tree they live in: purge a deployed ``neo`` the venv .pth
# may already have imported.
import neo as _neo_probe  # noqa: E402
if Path(_neo_probe.__file__).resolve().parent.parent != _REPO:
    for _m in [k for k in list(sys.modules)
               if k == "neo" or k.startswith("neo.") or k == "slack_api"]:
        del sys.modules[_m]
del _neo_probe

ENV_BOT = "xoxb-from-env"


def test_modules_are_this_tree():
    from neo.domain import app_credentials, org_apps, app_git
    for m in (app_credentials, org_apps, app_git):
        assert Path(m.__file__).resolve().is_relative_to(_REPO)


# ---------------------------------------------------------------------------
# credential shape
# ---------------------------------------------------------------------------

@pytest.fixture()
def probe(monkeypatch):
    """The eval's three readers of the slack bot token, over a fake vault and
    an optionally overridden STORED slack record."""
    from neo.channels.slack import slack_api
    from neo.core import app_secrets
    from neo.domain import app_credentials, org_apps, app_seed
    from neo.channels.slack import apps as slack_apps

    monkeypatch.setenv("SLACK_BOT_TOKEN", ENV_BOT)
    vault: dict = {}
    monkeypatch.setattr(app_secrets, "get", lambda name: vault.get(name, ""))
    shipped = json.loads(json.dumps(app_seed.seeds()["slack"]["spec"]))
    stored = {"spec": shipped}
    monkeypatch.setattr(
        org_apps, "get_spec",
        lambda slug, org="default": stored["spec"] if slug == "slack" else None)

    def run(vault_val, spec=None):
        vault.clear()
        if vault_val is not None:
            vault["app:slack:bot"] = vault_val
        stored["spec"] = spec if spec is not None else shipped
        return {
            "neo.channels.slack.slack_api.bot_token": slack_api.bot_token(),
            "apps.bot_token(echo)": slack_apps.bot_token(slack_apps.ECHO),
            "org_token": app_credentials.org_token(
                "slack", "bot", env_fallback="SLACK_BOT_TOKEN"),
        }
    run.shipped = shipped
    return run


def test_crlf_in_vault_token_is_refused(probe):
    got = probe("xoxb-abc\r\nX-Injected: 1")
    assert all(v == ENV_BOT for v in got.values()), got


@pytest.mark.parametrize("bad", ["xoxb-a b", "xoxb-a\tb", "xoxb-a\nb",
                                 "xoxb-a\x00b", "xoxb-é"])
def test_any_embedded_whitespace_or_control_refused(probe, bad):
    assert all(v == ENV_BOT for v in probe(bad).values())


def test_stored_record_without_prefix_keeps_shipped_floor(probe):
    spec = json.loads(json.dumps(probe.shipped))
    spec["org_credentials"]["bot"].pop("prefix", None)
    got = probe("xoxp-user-token-in-the-bot-slot", spec=spec)
    assert all(v == ENV_BOT for v in got.values()), got
    # ...and a well-shaped bot token still works under that record
    got = probe("xoxb-from-the-vault", spec=spec)
    assert all(v == "xoxb-from-the-vault" for v in got.values()), got


# The behaviours that already passed stay exactly as they were.
def test_wrong_prefix_still_refused(probe):
    assert all(v == ENV_BOT for v in probe("xoxp-user-token").values())


def test_right_prefix_still_used(probe):
    assert all(v == "xoxb-from-the-vault"
               for v in probe("xoxb-from-the-vault").values())


def test_absent_still_env(probe):
    assert all(v == ENV_BOT for v in probe(None).values())


def test_undeclared_still_ignores_vault(probe):
    spec = dict(probe.shipped)
    spec.pop("org_credentials", None)
    assert all(v == ENV_BOT
               for v in probe("xoxb-from-the-vault", spec=spec).values())


def test_env_and_legacy_must_be_one_token(monkeypatch):
    from neo.core import app_secrets
    from neo.domain import app_credentials as ac
    vault = {"legacy:x": "xoxb-ok\r\nX: 1"}
    monkeypatch.setattr(app_secrets, "get", lambda name: vault.get(name, ""))
    monkeypatch.setenv("INPUT_LANE_ENV", "xoxb-env\nX: 1")
    assert ac.org_token("nosuch", "bot", legacy_secret="legacy:x",
                        env_fallback="INPUT_LANE_ENV") == ""
    vault["legacy:x"] = "  xoxb-legacy  "
    assert ac.org_token("nosuch", "bot", legacy_secret="legacy:x",
                        env_fallback="INPUT_LANE_ENV") == "xoxb-legacy"


# ---------------------------------------------------------------------------
# slug seam
# ---------------------------------------------------------------------------

@pytest.fixture()
def org_apps(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "f12.db"))
    from neo.domain import org_apps as oa
    importlib.reload(oa)
    return oa


def _spec(slug, **kw):
    base = {"slug": slug, "display_name": "Acme Thing", "kind": "api_key",
            "identity_mode": "org", "category": "Productivity", "icon": "acme"}
    base.update(kw)
    return base


@pytest.mark.parametrize("slug", ["slack\n", "acme_app\n", "acme\r", "acme\n\n"])
def test_trailing_newline_slug_refused(org_apps, slug):
    assert org_apps.validate_spec(_spec(slug))
    with pytest.raises(ValueError):
        org_apps.add_app(_spec(slug), created_by="member@example.com",
                         visibility="org")
    assert org_apps.get_spec(slug) is None


def test_app_git_slug_refuses_trailing_newline():
    from neo.domain import app_git
    with pytest.raises(Exception):
        app_git.repo_path("slack\n")
    assert str(app_git.repo_path("acme_app")).endswith("acme_app/git") or \
        "acme_app" in str(app_git.repo_path("acme_app"))


@pytest.mark.parametrize("over", [
    {"display_name": "Slack"}, {"display_name": "  sLaCk "},
    {"display_name": "Slack (search + your DMs)"}, {"display_name": "Ｓｌａｃｋ"},
    {"icon": "slack"}, {"icon": "SLACK"},
])
def test_member_lookalike_of_shipped_app_refused(org_apps, over):
    for slug in ("slack_", "s1ack"):
        spec = _spec(slug, **over)
        assert any("reserved" in e for e in org_apps.validate_spec(spec)), spec
        with pytest.raises(ValueError, match="reserved"):
            org_apps.add_app(spec, created_by="member@example.com",
                             visibility="org")


def test_honest_distinct_app_still_allowed(org_apps):
    spec = _spec("acme_app", display_name="Slackline Tracker", icon="acme")
    assert org_apps.validate_spec(spec) == []
    org_apps.add_app(spec, created_by="member@example.com", visibility="org")
    assert org_apps.get_spec("acme_app")["display_name"] == "Slackline Tracker"


def test_shipped_record_itself_still_valid(org_apps):
    from neo.domain import app_seed
    spec = app_seed.seeds()["slack"]["spec"]
    assert not any("reserved" in e for e in org_apps.validate_spec(dict(spec)))
