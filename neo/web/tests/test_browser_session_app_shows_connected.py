"""A runtime browser_session app is Connected once its sign-in is captured.

Connecting a new app must also list it under Connected apps. The capture wrote
<slug>_browser_cookies.json and told the task "has been reconnected", but
status_for only read the record's token_file (<slug>_token.json), so the row
stayed Disconnected and the Apps grid never listed it under Connected apps.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
for p in (str(_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.core import integrations_registry as reg  # noqa: E402


class _Conns:
    def __init__(self, d: Path):
        self.d = d

    def token_path(self, user, slug, **_):
        return self.d / f"{slug}_token.json"

    def flag_path(self, user, slug, **_):
        return self.d / f"{slug}_enabled.flag"


@pytest.fixture()
def creds(tmp_path, monkeypatch):
    monkeypatch.setattr(reg, "_connections", lambda: _Conns(tmp_path))
    manifest: set[str] = set()
    import neo.core.secret_write as sw
    monkeypatch.setattr(sw, "_card_wrote", lambda f: f in manifest)
    try:
        from neo.core import secret_write as ssw
        monkeypatch.setattr(ssw, "_card_wrote", lambda f: f in manifest)
    except Exception:  # noqa: BLE001
        pass
    return tmp_path, manifest


def _app(kind="browser_session"):
    return reg.Integration(
        slug="apple_developer", display_name="Apple Developer", kind=kind,
        token_file="apple_developer_token.json",
        flag_file="apple_developer_enabled.flag",
    )


def test_captured_session_reads_connected(creds):
    d, manifest = creds
    assert reg.status_for(_app(), "owner@example.com")["status"] == "disconnected"
    # What social_browser._write_session_blob does on a successful capture.
    (d / "apple_developer_browser_cookies.json").write_text(json.dumps([{"name": "x"}]))
    manifest.add("apple_developer_browser_cookies.json")
    row = reg.status_for(_app(), "owner@example.com")
    assert row["status"] == "connected", row
    assert row["token_present"] is True


def test_session_file_without_the_capture_manifest_stays_gated(creds):
    """A cookies file nobody captured through the card/stream path does not
    self-authorize; the flag gate still applies."""
    d, _ = creds
    (d / "apple_developer_browser_cookies.json").write_text("{}")
    assert reg.status_for(_app(), "owner@example.com")["status"] == "disconnected"


def test_other_kinds_do_not_borrow_a_cookie_file(creds):
    d, manifest = creds
    (d / "apple_developer_browser_cookies.json").write_text("{}")
    manifest.add("apple_developer_browser_cookies.json")
    assert reg.status_for(_app("api_key"), "owner@example.com")["status"] == "disconnected"
