"""No signer may fall back to a constant secret.

A box without VULCAN_SESSION_SECRET used to sign attachment links, app-UI
viewer tokens and app-install tokens with the literal "dev-insecure", and
approval links with "echo-approval-dev-secret-change-me". Anyone reading the
source could mint them. These tests forge tokens with the old constants and
require that nothing accepts them.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import time
from pathlib import Path

from itsdangerous import URLSafeTimedSerializer

ROOT = Path(__file__).resolve().parents[3]
OLD = ("dev-insecure", "echo-approval-dev-secret-change-me")


def test_signing_secret_is_env_or_random_never_constant(monkeypatch):
    from neo.core import config
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "configured")
    assert config.signing_secret() == "configured"
    monkeypatch.delenv("VULCAN_SESSION_SECRET")
    s = config.signing_secret()
    assert s not in OLD and len(s) >= 32
    assert config.signing_secret() == s  # stable within the process


def test_forged_app_ui_token_refused(monkeypatch):
    monkeypatch.delenv("VULCAN_SESSION_SECRET", raising=False)
    from neo.web.routes import app_ui
    forged = URLSafeTimedSerializer("dev-insecure", salt="echo-app-ui").dumps(
        ["any_app", "victim@example.com"])
    assert app_ui.read_token(forged) is None
    assert app_ui.read_token(app_ui.mint_token("any_app", "a@example.com")) == (
        "any_app", "a@example.com")


def test_forged_attachment_sig_refused(monkeypatch):
    monkeypatch.delenv("VULCAN_SESSION_SECRET", raising=False)
    from neo.web.routes import api

    class Store:
        def attachment_public_share(self, tn, fn):
            return {"created_at": 7}

    forged = URLSafeTimedSerializer("dev-insecure", salt=api._ATTACH_SALT).dumps([5, "x.pdf", 7])
    assert api._verify_attach(forged, Store()) is None
    assert api._verify_attach(api._sign_attach(5, "x.pdf", 7), Store()) == (5, "x.pdf")


def test_forged_approval_token_refused():
    from neo.core import approvals
    payload = f"req-1|{int(time.time()) + 600}"
    sig = hmac.new(OLD[1].encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    import base64
    forged = base64.urlsafe_b64encode(f"{payload}|{sig}".encode()).decode().rstrip("=")
    if approvals._SECRET != OLD[1]:
        assert approvals.verify_token(forged) is None
    assert approvals._SECRET not in OLD
    assert approvals.verify_token(approvals.mint_token("req-1")) == "req-1"


def test_no_constant_secret_fallback_in_source():
    pat = re.compile(r'or\s+"(dev-insecure|[\w-]*change-me)"')
    hits = []
    for top in ("neo", "tools"):
        for p in (ROOT / top).rglob("*.py"):
            if "/tests/" in str(p) or "/.venv/" in str(p) or "node_modules" in str(p):
                continue
            try:
                txt = p.read_text(errors="ignore")
            except OSError:
                continue
            if pat.search(txt):
                hits.append(str(p.relative_to(ROOT)))
    assert hits == [], hits
