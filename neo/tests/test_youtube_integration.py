"""Contract test for the YouTube video-upload integration.

Pins the wiring without needing a live Google token or a real upload:
  - the REGISTRY row exists as kind="oauth" in "Marketing & Social", slug
    google_youtube (so it inherits the Google refresh path), with the token +
    flag filenames the wrapper reads and the connect start route.
  - the wrapper is flag-gated: Config.load raises YouTubeDisabled with no flag,
    and again when the flag exists but no token is provisioned.
  - Config.load parses a provisioned token blob (the shape the connect flow
    writes) into the fields the client needs.
  - upload_video validates its inputs (missing file / title / bad privacy)
    before touching the network.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest


@pytest.fixture
def creds(monkeypatch, tmp_path):
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    return d


def test_registry_row_is_oauth_google_youtube(creds):
    from neo.core import integrations_registry as reg
    importlib.reload(reg)
    integ = reg.get_integration("google_youtube")
    assert integ is not None, "google_youtube missing from REGISTRY"
    assert integ.kind == "oauth"
    assert integ.category == "Marketing & Social"
    assert integ.token_file == "oauth_tokens_youtube.json"
    assert integ.flag_file == "google_youtube_enabled.flag"
    assert integ.start_route == "/auth/google/connect/google_youtube"
    assert integ.auto_refresh is True
    # slug starts with google_ so refresh_oauth_token routes it to the Google
    # refresh form rather than raising "No refresh handler".
    assert integ.slug.startswith("google_")


def test_marketing_category_in_order(creds):
    from neo.core import integrations_registry as reg
    importlib.reload(reg)
    assert "Marketing & Social" in reg.CATEGORY_ORDER


def test_wrapper_disabled_without_flag(creds):
    from neo.domain import youtube as yt
    importlib.reload(yt)
    with pytest.raises(yt.YouTubeDisabled):
        yt.YouTubeConfig.load("alex@example.com")


def test_wrapper_disabled_flag_but_no_token(creds):
    from neo.domain import youtube as yt
    importlib.reload(yt)
    (creds / yt.FLAG_FILENAME).write_text("")
    with pytest.raises(yt.YouTubeDisabled):
        yt.YouTubeConfig.load("alex@example.com")


def test_config_parses_provisioned_token(creds):
    from neo.domain import youtube as yt
    importlib.reload(yt)
    (creds / yt.FLAG_FILENAME).write_text("")
    (creds / yt.TOKEN_FILENAME).write_text(json.dumps({
        "access_token": "ya29.fake",
        "refresh_token": "1//fake",
        "scope": "openid https://www.googleapis.com/auth/youtube.upload",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "cid",
        "client_secret": "csecret",
        "expires_at": 9999999999,
        "account": "alex@example.com",
    }))
    cfg = yt.YouTubeConfig.load("alex@example.com")
    assert cfg.access_token == "ya29.fake"
    assert cfg.refresh_token == "1//fake"
    assert "https://www.googleapis.com/auth/youtube.upload" in cfg.scopes
    assert cfg.account == "alex@example.com"


@pytest.mark.allow_send
def test_upload_validates_inputs(creds, tmp_path):
    from neo.domain import youtube as yt
    importlib.reload(yt)
    cfg = yt.YouTubeConfig(
        access_token="t", refresh_token=None, client_id=None,
        client_secret=None, token_uri="https://oauth2.googleapis.com/token",
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
        expires_at=9999999999, account="alex@example.com",
    )
    client = yt.YouTubeClient(cfg)
    # missing file
    with pytest.raises(yt.YouTubeError):
        client.upload_video(tmp_path / "nope.mp4", "Title")
    # missing title
    vid = tmp_path / "v.mp4"
    vid.write_bytes(b"\x00\x00")
    with pytest.raises(yt.YouTubeError):
        client.upload_video(vid, "   ")
    # bad privacy
    with pytest.raises(yt.YouTubeError):
        client.upload_video(vid, "Title", privacy_status="semi-public")


def test_connect_target_registered_in_auth():
    """The Google secondary-identity connect flow must know google_youtube with
    the youtube.upload scope, else Connect can't grant the write scope."""
    from neo.web.routes import auth
    tgt = auth.GOOGLE_CONNECT_TARGETS.get("google_youtube")
    assert tgt is not None, "google_youtube not in GOOGLE_CONNECT_TARGETS"
    assert any("youtube.upload" in s for s in tgt["scopes"])
