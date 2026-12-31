"""The public site-form limiter keys on the real client, not on
the leftmost X-Forwarded-For entry the client itself controls."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

_REPO = Path(__file__).resolve().parents[3]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from neo.web.routes import site  # noqa: E402


def _req(peer, xff=None):
    h = {"x-forwarded-for": xff} if xff is not None else {}
    return SimpleNamespace(client=SimpleNamespace(host=peer), headers=h)


def test_spoofed_leftmost_xff_does_not_pick_the_bucket(monkeypatch):
    monkeypatch.delenv("NEO_FEED_TRUSTED_PROXIES", raising=False)
    # nginx appends the real client on the right; the left is attacker text.
    a = site._client_ip(_req("127.0.0.1", "198.51.100.1, 203.0.113.9"))
    b = site._client_ip(_req("127.0.0.1", "198.51.100.2, 203.0.113.9"))
    assert a == b == "203.0.113.9"


def test_xff_ignored_from_an_untrusted_peer(monkeypatch):
    monkeypatch.delenv("NEO_FEED_TRUSTED_PROXIES", raising=False)
    assert site._client_ip(_req("198.51.100.7", "198.51.100.99")) == "198.51.100.7"


def test_no_header_uses_peer(monkeypatch):
    assert site._client_ip(_req("198.51.100.7")) == "198.51.100.7"
