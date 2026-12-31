"""Org administration and Neo's release/update plane are human
taps -- a turn token (or an injection riding one) cannot call them."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from neo.web import turn_auth  # noqa: E402


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/org/members"),
    ("PATCH", "/api/org/members/someone@example.com"),
    ("DELETE", "/api/org/members/someone@example.com"),
    ("POST", "/api/org/domains"),
    ("DELETE", "/api/org/domains/example.com"),
    ("POST", "/api/org/apps/acme/permissions"),
    ("POST", "/api/org//apps/acme/permissions/"),
    ("POST", "/api/change-requests/42/build"),
    ("PUT", "/api/neo/updates/settings"),
    ("POST", "/api/neo/updates/install"),
    ("POST", "/api/neo/updates/reboot"),
    ("PATCH", "/api/org/config"),
    ("POST", "/api/neo/releases/publish-stable"),
    ("POST", "/api/neo/releases/key/rotate"),
])
def test_admin_writes_are_human_taps(method, path):
    assert turn_auth.is_human_tap(method, path)


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/org/apps"),                    # creating an app stays allowed
    ("GET", "/api/org/members"),
    ("GET", "/api/org/apps/acme/permissions"),
    ("GET", "/api/neo/updates/status"),
    ("GET", "/api/org/config"),
    ("GET", "/api/neo/releases"),
    ("POST", "/api/org/apps/acme/share"),
])
def test_reads_and_app_create_stay_open(method, path):
    assert not turn_auth.is_human_tap(method, path)
