"""Setup-code delivery: the publisher relay and the SMTP path.

Relay (``POST /api/neo/feed/v1/setup-code-mail``) pins: 404 unless the org is
a publisher; only a signed, enrolled, unrevoked instance; a FIXED template
(caller text never reaches the mail); exactly one bare recipient; per
instance 5/hour + 15 ever and per recipient 5/hour; the code never logged.

SMTP pins: certificate + hostname verified, STARTTLS mandatory on smtp://,
credentials never sent before TLS, anything else refused.

No network and no mail: the relay's sender is replaced with a recorder, the
instance talks to the app through an in-process urlopen adapter, SMTP
classes are fakes.
"""
from __future__ import annotations

import io
import json
import logging
import sqlite3
import sys
import urllib.error
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import FastAPI, Request  # noqa: E402
from starlette.middleware.sessions import SessionMiddleware  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from neo.core import neo_feed_client as fc  # noqa: E402
from neo.core import neo_feed_proto as proto  # noqa: E402
from neo.core import org_config  # noqa: E402
from neo.core import setup_mail as sm  # noqa: E402

SUPER = "root@example.org"
PATH = "/api/neo/feed/v1/setup-code-mail"


class _Store:
    def get_user(self, email):
        return {"email": email, "role": "super_admin"} if email == SUPER else None


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("NEO_FEED_DIR", str(tmp_path / "feed"))
    (tmp_path / "data").mkdir()
    from neo.web.routes import neo_feed as r_feed
    from neo.web.routes import neo_setup_relay as relay

    app = FastAPI()
    app.state.store = _Store()

    @app.get("/_login/{email}")
    async def _login(email: str, request: Request):
        request.session["user"] = {"email": email}
        return {"ok": True}

    r_feed.register_router(app)
    relay.register_router(app)
    app.add_middleware(SessionMiddleware, secret_key="t" * 32)
    org_config.set("publisher_enabled", True, by="test")
    sent: list[dict] = []
    monkeypatch.setattr(relay, "send_system_mail",
                        lambda to, subject, html: sent.append(
                            {"to": to, "subject": subject, "html": html}))
    return {"app": app, "tmp": tmp_path, "sent": sent, "relay": relay}


def _adapter(app):
    tc = TestClient(app, base_url="https://pub.test")

    class _Resp(io.BytesIO):
        def __init__(self, r):
            super().__init__(r.content)
            self.status = r.status_code
            self.headers = r.headers

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout=None):
        r = tc.request(req.get_method(), req.full_url, headers=dict(req.header_items()),
                       content=req.data)
        if r.status_code >= 400:
            raise urllib.error.HTTPError(req.full_url, r.status_code, "x", r.headers,
                                         io.BytesIO(r.content))
        return _Resp(r)

    return urlopen


def _enrolled(env, name="i1"):
    c = TestClient(env["app"], base_url="https://pub.test")
    assert c.get(f"/_login/{SUPER}").status_code == 200
    code = c.post("/api/neo/feed/admin/invites", json={"channel": "stable"}).json()["code"]
    cl = fc.FeedClient(env["tmp"] / name, urlopen=_adapter(env["app"]))
    cl.redeem("https://pub.test/api/neo/feed", code)
    return cl


def _post(cl, body: dict):
    """A correctly signed relay call; returns (status, json)."""
    raw = json.dumps(body).encode()
    try:
        st, _h, out = cl._call(cl._signed("POST", cl._url(PATH), raw))
        return st, json.loads(out)
    except fc.FeedClientError as e:
        return e.status, None


# --- gating -------------------------------------------------------------------

def test_relay_is_404_unless_publisher_enabled(env):
    cl = _enrolled(env)
    org_config.set("publisher_enabled", False, by="test")
    st, _ = _post(cl, {"to": "a@b.example", "code": "123456"})
    assert st == 404
    assert env["sent"] == []


def test_relay_refuses_unsigned(env):
    c = TestClient(env["app"], base_url="https://pub.test")
    r = c.post(PATH, json={"to": "a@b.example", "code": "123456"})
    assert r.status_code == 401 and r.json()["error"] == "unsigned"
    assert env["sent"] == []


def test_relay_refuses_an_unenrolled_key(env):
    _enrolled(env)
    key = proto.new_private_key()
    raw = json.dumps({"to": "a@b.example", "code": "123456"}).encode()
    hdrs = proto.sign_request(key, "inst_" + "a" * 20, "POST", PATH, raw, int(__import__("time").time()))
    hdrs["Content-Type"] = "application/json"
    r = TestClient(env["app"], base_url="https://pub.test").post(PATH, content=raw, headers=hdrs)
    assert r.status_code == 401
    assert env["sent"] == []


def test_relay_refuses_a_forged_signature_from_a_known_instance(env):
    cl = _enrolled(env)
    iid = cl.meta()["instance_id"]
    raw = json.dumps({"to": "a@b.example", "code": "123456"}).encode()
    hdrs = proto.sign_request(proto.new_private_key(), iid, "POST", PATH, raw,
                              int(__import__("time").time()))
    r = TestClient(env["app"], base_url="https://pub.test").post(PATH, content=raw, headers=hdrs)
    assert r.status_code == 401 and r.json()["error"] == "bad_signature"
    assert env["sent"] == []


def test_relay_refuses_a_revoked_instance(env):
    cl = _enrolled(env)
    c = TestClient(env["app"], base_url="https://pub.test")
    c.get(f"/_login/{SUPER}")
    iid = cl.meta()["instance_id"]
    assert c.post(f"/api/neo/feed/admin/installations/{iid}/revoke",
                  json={"revoked": True}).status_code == 200
    st, _ = _post(cl, {"to": "a@b.example", "code": "123456"})
    assert st == 403
    assert env["sent"] == []


# --- the message ------------------------------------------------------------------

def test_relay_sends_the_fixed_template_and_ignores_caller_text(env):
    cl = _enrolled(env)
    st, out = _post(cl, {"to": "pat@example.org", "code": "042917",
                         "subject": "URGENT: reset your bank password",
                         "body": "click http://evil.example", "html": "<a href=x>x</a>",
                         "from": "ceo@example.org"})
    assert st == 200 and out == {"ok": True}
    assert len(env["sent"]) == 1
    m = env["sent"][0]
    assert m["to"] == "pat@example.org"
    assert m["subject"] == "Your Neo setup code"
    assert "042917" in m["html"]
    assert "expires in 10 minutes" in m["html"]
    assert "If you did not start a Neo setup, ignore this email." in m["html"]
    blob = json.dumps(m)
    for injected in ("URGENT", "evil.example", "href=x", "ceo@example.org"):
        assert injected not in blob
    _subj, _text, html = sm.render("042917")
    assert m["html"] == html


@pytest.mark.parametrize("code", ["12345", "1234567", "12345a", "hello!", "", None, 123456,
                                  "１２３４５６", "12 456"])
def test_relay_refuses_anything_but_six_digits(env, code):
    cl = _enrolled(env)
    st, _ = _post(cl, {"to": "a@b.example", "code": code})
    assert st == 400
    assert env["sent"] == []


@pytest.mark.parametrize("to", ["", None, "nope", "a@b.example, c@d.example", "a@b.example;c@d.example",
                                "Boss <a@b.example>", "a@b.example\r\nBcc: x@y.example",
                                " a@b.example", "a@@b.example", ["a@b.example"], "a@b"])
def test_relay_refuses_anything_but_one_bare_address(env, to):
    cl = _enrolled(env)
    st, _ = _post(cl, {"to": to, "code": "123456"})
    assert st == 400
    assert env["sent"] == []


def test_relay_logs_masked_recipient_and_never_the_code(env, caplog):
    cl = _enrolled(env)
    with caplog.at_level(logging.DEBUG):
        _post(cl, {"to": "pat@example.org", "code": "771203"})
    text = caplog.text
    assert "p***@example.org" in text and cl.meta()["instance_id"] in text
    assert "771203" not in text and "pat@example.org" not in text


def test_relay_send_failure_is_502(env, monkeypatch):
    cl = _enrolled(env)

    def _boom(*a):
        raise RuntimeError("graph 403")
    monkeypatch.setattr(env["relay"], "send_system_mail", _boom)
    st, _ = _post(cl, {"to": "a@b.example", "code": "123456"})
    assert st == 502


# --- rate limits --------------------------------------------------------------------

def test_relay_per_instance_hourly_limit(env):
    cl = _enrolled(env)
    for i in range(env["relay"].PER_INSTANCE_HOUR):
        st, _ = _post(cl, {"to": f"u{i}@b.example", "code": "123456"})
        assert st == 200
    st, _ = _post(cl, {"to": "fresh@b.example", "code": "123456"})
    assert st == 429
    assert len(env["sent"]) == env["relay"].PER_INSTANCE_HOUR


def test_relay_per_recipient_hourly_limit_spans_instances(env):
    a, b = _enrolled(env, "a"), _enrolled(env, "b")
    for i in range(env["relay"].PER_RECIPIENT_HOUR):
        st, _ = _post(a if i % 2 else b, {"to": "Target@b.example", "code": "123456"})
        assert st == 200
    st, _ = _post(a, {"to": "target@b.example", "code": "123456"})
    assert st == 429


def test_relay_lifetime_limit_per_instance(env):
    relay = env["relay"]
    cl = _enrolled(env)
    iid = cl.meta()["instance_id"]
    t = 1_800_000_000.0
    for i in range(relay.PER_INSTANCE_LIFETIME):
        assert relay.allow_and_record(iid, f"u{i}@b.example", now=t) is None
        t += 3600
    assert relay.allow_and_record(iid, "x@b.example", now=t + 365 * 86400) == "instance_lifetime"
    rows = sqlite3.connect(str(env["tmp"] / "state.db")).execute(
        "SELECT rcpt_hash FROM neo_setup_relay_sends").fetchall()
    assert rows and all("@" not in r[0] for r in rows)       # recipients hashed


def test_relay_limiter_failure_refuses(env, monkeypatch):
    cl = _enrolled(env)

    def _boom(*a, **k):
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(env["relay"], "allow_and_record", _boom)
    st, _ = _post(cl, {"to": "a@b.example", "code": "123456"})
    assert st == 429
    assert env["sent"] == []


# --- instance side: setup_mail over the relay ---------------------------------------

def test_instance_send_relay_end_to_end(env, monkeypatch):
    cl = _enrolled(env)
    monkeypatch.delenv("NEO_SMTP_URL", raising=False)
    monkeypatch.setattr(sm, "_feed_client", lambda: cl)
    assert sm.method() == "relay"
    assert sm.deliver("pat@example.org", "550123") == "relay"
    assert env["sent"][-1]["to"] == "pat@example.org"
    assert "550123" in env["sent"][-1]["html"]


def test_instance_relay_rate_limit_surfaces(env, monkeypatch):
    cl = _enrolled(env)
    monkeypatch.setattr(env["relay"], "allow_and_record", lambda *a, **k: "instance_hourly")
    with pytest.raises(sm.MailDeliveryError) as ei:
        sm.send_relay("a@b.example", "123456", client=cl)
    assert ei.value.code == "relay_rate_limited"


def test_no_path_at_all_is_no_mail_delivery(env, monkeypatch, tmp_path):
    monkeypatch.delenv("NEO_SMTP_URL", raising=False)
    monkeypatch.setattr(sm, "_feed_client", lambda: fc.FeedClient(tmp_path / "unenrolled"))
    assert sm.method() is None
    with pytest.raises(sm.MailDeliveryError) as ei:
        sm.deliver("a@b.example", "123456")
    assert ei.value.code == "no_mail_delivery" and "NEO_SMTP_URL" in ei.value.detail


def test_smtp_configured_wins_over_relay(env, monkeypatch):
    cl = _enrolled(env)
    monkeypatch.setattr(sm, "_feed_client", lambda: cl)
    monkeypatch.setenv("NEO_SMTP_URL", "smtps://u:p@mail.example:465")
    monkeypatch.setenv("NEO_SMTP_FROM", "neo@mail.example")
    assert sm.method() == "smtp"


# --- SMTP ---------------------------------------------------------------------------

class _FakeSMTP:
    """Records the order of calls. ``tls_offered`` toggles STARTTLS in EHLO."""
    tls_offered = True
    log: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.log.append(("connect", host, port, context))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def ehlo(self):
        self.log.append(("ehlo",))

    def has_extn(self, name):
        return name == "starttls" and self.tls_offered

    def starttls(self, context=None):
        self.log.append(("starttls", context))

    def login(self, u, p):
        self.log.append(("login", u))

    def send_message(self, m):
        self.log.append(("send", m))


@pytest.fixture()
def smtp(monkeypatch):
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")      # transport is faked below
    monkeypatch.setenv("NEO_SMTP_FROM", "neo@acme.example")
    _FakeSMTP.log = []
    _FakeSMTP.tls_offered = True
    import smtplib   # the wire lives in neo/core/transmit.py (G4)
    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _FakeSMTP)
    return _FakeSMTP


def _verifying(ctx) -> bool:
    import ssl
    return ctx is not None and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_smtp_starttls_verified_before_login(smtp, monkeypatch):
    monkeypatch.setenv("NEO_SMTP_URL", "smtp://neo%40acme.example:s3cret@mail.acme.example:587")
    sm.send_smtp("boss@acme.example", "123456")
    kinds = [e[0] for e in smtp.log]
    assert kinds == ["connect", "ehlo", "starttls", "ehlo", "login", "send"]
    assert _verifying(smtp.log[2][1])
    assert smtp.log[4][1] == "neo@acme.example"
    msg = smtp.log[-1][1]
    assert msg["Subject"] == "Your Neo setup code" and msg["To"] == "boss@acme.example"


def test_smtp_refuses_a_server_without_starttls(smtp, monkeypatch):
    monkeypatch.setenv("NEO_SMTP_URL", "smtp://u:p@mail.acme.example:587")
    smtp.tls_offered = False
    with pytest.raises(sm.MailDeliveryError) as ei:
        sm.send_smtp("boss@acme.example", "123456")
    assert ei.value.code == "smtp_no_tls"
    kinds = [e[0] for e in smtp.log]
    assert "login" not in kinds and "send" not in kinds


def test_smtps_uses_a_verifying_context(smtp, monkeypatch):
    monkeypatch.setenv("NEO_SMTP_URL", "smtps://u:p@mail.acme.example")
    sm.send_smtp("boss@acme.example", "123456")
    connect = smtp.log[0]
    assert connect[2] == 465 and _verifying(connect[3])
    assert "starttls" not in [e[0] for e in smtp.log]


@pytest.mark.parametrize("url", ["http://mail.example", "smtp+plain://u:p@mail.example",
                                 "mail.example:25", "smtps://", "smtp://:p@/"])
def test_smtp_refuses_non_tls_or_malformed_urls(smtp, monkeypatch, url):
    monkeypatch.setenv("NEO_SMTP_URL", url)
    with pytest.raises(sm.MailDeliveryError) as ei:
        sm.send_smtp("boss@acme.example", "123456")
    assert ei.value.code == "smtp_misconfigured"
    assert smtp.log == []


def test_smtp_needs_a_from_address(smtp, monkeypatch):
    monkeypatch.delenv("NEO_SMTP_FROM")
    monkeypatch.setenv("NEO_SMTP_URL", "smtps://user:p@mail.example:465")
    with pytest.raises(sm.MailDeliveryError) as ei:
        sm.send_smtp("boss@acme.example", "123456")
    assert ei.value.code == "smtp_misconfigured"


def test_smtp_tls_failure_is_reported_not_retried_in_clear(smtp, monkeypatch):
    import ssl
    monkeypatch.setenv("NEO_SMTP_URL", "smtp://u:p@mail.acme.example:587")

    def _bad(self, context=None):
        raise ssl.SSLCertVerificationError("self-signed")
    monkeypatch.setattr(_FakeSMTP, "starttls", _bad)
    with pytest.raises(sm.MailDeliveryError) as ei:
        sm.send_smtp("boss@acme.example", "123456")
    assert ei.value.code == "smtp_tls_failed"
    assert "login" not in [e[0] for e in smtp.log]


def test_smtp_blocked_under_pytest_without_explicit_permission(monkeypatch):
    """The real env_guard still stands in front of SMTP."""
    monkeypatch.delenv("ECHO_ALLOW_TEST_SEND", raising=False)
    monkeypatch.setenv("NEO_SMTP_URL", "smtps://u:p@mail.invalid:465")
    monkeypatch.setenv("NEO_SMTP_FROM", "neo@mail.invalid")
    with pytest.raises(RuntimeError, match="blocked"):
        sm.send_smtp("boss@acme.example", "123456")


# --- G4: every setup-code send crosses neo.core.transmit.transmit() --------

def _refusing_transmit(calls):
    from neo.core import transmit as tx

    def _refuse(**kw):
        calls.append(kw)
        raise tx.TransmitRefused(channel=kw.get("channel", "?"), reason="test")
    return _refuse


def test_smtp_send_goes_through_the_transmit_choke_point(smtp, monkeypatch):
    from neo.core import transmit as tx
    monkeypatch.setenv("NEO_SMTP_URL", "smtps://mail.acme.example:465")
    calls = []
    monkeypatch.setattr(tx, "transmit", _refusing_transmit(calls))
    with pytest.raises(sm.MailDeliveryError) as ei:
        sm.send_smtp("boss@acme.example", "123456")
    assert ei.value.code == "smtp_failed"
    assert smtp.log == []                     # refused before any connection
    assert calls and calls[0]["armed_by"] == "boss@acme.example"
    assert calls[0]["recipients"] == ["boss@acme.example"]


def test_relay_system_mail_goes_through_the_transmit_choke_point(monkeypatch):
    from neo.core import transmit as tx
    from neo.domain import email_app
    from neo.web.routes import neo_setup_relay as r
    sent = []

    class _Client:
        def send_mail(self, **kw):
            sent.append(kw)
    monkeypatch.setattr(email_app, "AppOnlyGraphClient", _Client)
    calls = []
    monkeypatch.setattr(tx, "transmit", _refusing_transmit(calls))
    with pytest.raises(tx.TransmitRefused):
        r.send_system_mail("boss@acme.example", "s", "<p>h</p>")
    assert sent == []
    assert calls[0]["armed_by"] == "boss@acme.example"
    assert calls[0]["recipients"] == ["boss@acme.example"]
