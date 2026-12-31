"""A Microsoft client-secret rotation is a SECRET_CARD, not a terminal job.

The Entra app's only secret expired; fixing it meant
editing two .env files + a creds JSON and restarting three units. The card
writes credentials/microsoft_app_secret.json and every reader resolves the
secret at use time, so the new value is live with no edit and no restart.
"""
import json
from pathlib import Path

import pytest

from neo.core import ms_app_secret, secret_write


@pytest.fixture
def creds(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.delenv("M365_OAUTH_CLIENT_PATH", raising=False)
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "expired-env")
    return tmp_path


def _card_save(value):
    return secret_write.apply_secret(
        {"kind": "creds_file", "file": ms_app_secret.ROTATED_FILE},
        {"client_secret": value})


def test_env_used_until_rotated(creds):
    assert ms_app_secret.client_secret() == "expired-env"


def test_card_rotation_wins_and_rotates_again(creds):
    _card_save("new-1")
    assert ms_app_secret.client_secret() == "new-1"
    _card_save("new-2")   # the next expiry is the same card, not a terminal
    assert ms_app_secret.client_secret() == "new-2"


def test_m365_file_fallback(creds, monkeypatch):
    monkeypatch.delenv("MICROSOFT_CLIENT_SECRET")
    (creds / "m365_oauth_client.json").write_text(
        json.dumps({"client_secret": "from-file"}))
    assert ms_app_secret.client_secret() == "from-file"


def test_registry_refresh_form_uses_rotated(creds):
    from neo.core import integrations_registry as reg
    _card_save("rotated")
    _, form = reg._ms_graph_refresh_form(None, {}, "rt")
    assert form["client_secret"] == "rotated"


def test_login_provider_and_registry_use_rotated(creds):
    from neo.web import auth
    _card_save("rotated")
    oauth = auth.build_oauth()
    assert oauth.create_client("microsoft").client_secret == "rotated"


def test_no_reader_bypasses_the_resolver():
    """Mutation guard: a new raw env read would silently ignore rotations."""
    root = Path(__file__).resolve().parents[3]
    allowed = {"neo/core/ms_app_secret.py", "neo/domain/ms_graph.py"}
    bad = []
    for p in (root / "neo").rglob("*.py"):
        rel = p.relative_to(root).as_posix()
        if "/tests/" in rel or rel in allowed:
            continue
        if 'environ.get("MICROSOFT_CLIENT_SECRET"' in p.read_text(errors="ignore"):
            bad.append(rel)
    assert not bad, f"read the secret via neo.core.ms_app_secret: {bad}"



def test_graph_app_only_mint_sends_vault_secret(creds, monkeypatch):
    """The vault held the new secret and sign-in used it, but
    GraphClient read the rotated FILE only and kept sending the expired one
    (AADSTS7000222). The mint must send whatever client_secret() resolves."""
    import urllib.parse
    from neo.core import app_secrets
    from neo.domain import ms_graph
    _card_save("stale-file")
    monkeypatch.setattr(app_secrets, "get",
                        lambda name: "from-vault" if name == "microsoft_app" else "")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "cid")
    monkeypatch.setenv("MICROSOFT_TENANT_ID", "tid")
    sent = {}

    def fake_http(self, method, url, data=None, headers=None, **kw):
        sent.update(urllib.parse.parse_qs(data.decode()))
        return 200, '{"access_token":"x","expires_in":3600}', {}

    monkeypatch.setattr(ms_graph.GraphClient, "_http_request", fake_http)
    try:
        ms_graph.GraphAppOnlyClient()._mint()
    except Exception:
        pass
    assert sent.get("client_secret") == ["from-vault"]
