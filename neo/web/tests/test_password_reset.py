"""Forgot password / reset: one test per guard.

Enumeration, token strength + hashing, expiry, single use, newest-voids-older,
rate limits, password policy, lockout cleared, must_change cleared, the
changed notice, the Host header cannot pick the link, the password-sign-in
gate, SSO-only members get nothing, no token/link/address in logs, the relay
body carries nothing but the link, the publisher's binding + limits, the root
spool + its drain, and the root CLI.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
for _p in (str(ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import org_config as oc  # noqa: E402
from neo.core import password_reset as pr  # noqa: E402
from neo.core import passwords as pw  # noqa: E402
from neo.core import setup_mail as sm  # noqa: E402

ADMIN = "boss@example.net"
MEMBER = "pat@example.net"
SSO = "sso@example.net"
STRANGER = "nobody@example.net"
OLD = "old password one two"
NEW = "brand new password 42"
BASE = "https://neo.example.org"


@pytest.fixture(autouse=True)
def _fresh_limiters():
    from neo.web.routes import password_auth as pa
    lims = (pw.EMAIL_LIMITER, pw.ADDR_LIMITER, pa.FORGOT_ADDR_LIMITER,
            pa.FORGOT_EMAIL_LIMITER, pa.RESET_ADDR_LIMITER)
    for lim in lims:
        lim._hits.clear()
    yield
    for lim in lims:
        lim._hits.clear()


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "pw.db"))
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_PUBLIC_URL", BASE)
    monkeypatch.delenv("NEO_SMTP_URL", raising=False)
    monkeypatch.delenv("ECHO_PRIMARY_USER", raising=False)
    monkeypatch.delenv("VULCAN_ALLOWED_EMAILS", raising=False)
    monkeypatch.delenv("VULCAN_ALLOWED_DOMAINS", raising=False)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_CLIENT_ID", raising=False)
    import neo.web.app as m
    a = m.create_app()
    s = a.state.store
    for email, role in ((ADMIN, "super_admin"), (MEMBER, "member"), (SSO, "member")):
        s.upsert_user(email, email.split("@")[0], "invite")
        s.set_user_role(email, role)
    pw.set_password(ADMIN, OLD, by="test", db=s)
    pw.set_password(MEMBER, OLD, by="test", db=s)
    return a


@pytest.fixture
def mails(monkeypatch):
    sent: list[dict] = []
    monkeypatch.setattr(pr, "deliver", lambda to, kind, link=None, **kw: (
        sent.append({"to": to, "kind": kind, "link": link}) or "smtp"))
    return sent


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _forgot(client, email, **kw):
    return client.post("/forgot", data={"email": email}, **kw)


def _token(link: str) -> str:
    return link.split("token=", 1)[1]


def _reset(client, token, new=NEW, confirm=None):
    return client.post("/reset", data={"token": token, "password": new,
                                       "confirm": new if confirm is None else confirm},
                       follow_redirects=False)


def _signin(client, email, password):
    return client.post("/auth/password/login", json={"email": email, "password": password})


# ---------------------------------------------------------------- the page + gate

def test_login_page_offers_forgot_password(client):
    r = client.get("/login")
    assert r.status_code == 200 and 'href="/forgot"' in r.text and "Forgot password?" in r.text


def test_every_reset_route_is_404_when_password_sign_in_is_off(app, client, mails):
    oc.set("auth_password_enabled", False, by="test", db=app.state.store)
    assert client.get("/forgot").status_code == 404
    assert _forgot(client, ADMIN).status_code == 404
    assert client.get("/reset?token=" + "a" * 43).status_code == 404
    assert _reset(client, "a" * 43).status_code == 404
    assert mails == []
    assert 'href="/forgot"' not in client.get("/login").text


# ---------------------------------------------------------------- enumeration

def test_same_reply_for_member_sso_only_and_stranger(client, mails):
    replies = [_forgot(client, e) for e in (ADMIN, SSO, STRANGER)]
    assert {r.status_code for r in replies} == {200}
    assert replies[0].text == replies[1].text == replies[2].text
    assert "If that email has a" in replies[0].text and "we sent a reset link" in replies[0].text
    j = [client.post("/forgot", json={"email": e}).json() for e in (MEMBER, SSO, STRANGER)]
    assert j[0] == j[1] == j[2]
    # Only the members WITH a password got mail: never the SSO-only member.
    assert [m["to"] for m in mails] == [ADMIN, MEMBER]
    assert all(m["kind"] == "reset" for m in mails)


def test_mail_is_sent_after_the_reply_not_before(app, client, monkeypatch):
    # The lookup + mint + send run as a background task, so the reply cannot
    # be timed to tell a member from a stranger.
    from neo.web.routes import password_auth as pa
    calls = []
    monkeypatch.setattr(pa, "_send_reset", lambda e, db: calls.append(e))
    r = _forgot(client, STRANGER)
    assert r.status_code == 200 and calls == [STRANGER]       # scheduled for a stranger too


def test_removed_member_with_a_leftover_password_row_gets_nothing(app, client, mails):
    with sqlite3.connect(os.environ["NEO_STATE_DB"]) as c:
        c.execute("DELETE FROM users WHERE lower(email) = ?", (MEMBER,))
    assert _forgot(client, MEMBER).status_code == 200
    assert mails == []


# ---------------------------------------------------------------- the token

def test_token_is_strong_and_only_its_hash_is_stored(app):
    raw = pr.mint(ADMIN)
    assert len(raw) == 43 and pr._TOKEN_RE.match(raw)            # 256 bits
    with sqlite3.connect(os.environ["NEO_STATE_DB"]) as c:
        dump = "\n".join(c.iterdump())
    assert raw not in dump and pr._sha(raw) in dump


def test_token_expires_after_30_minutes(app):
    t0 = 1_800_000_000
    assert pr.TOKEN_TTL_SECS == 30 * 60
    raw = pr.mint(ADMIN, now=t0)
    assert pr.lookup(raw, now=t0 + pr.TOKEN_TTL_SECS - 1) == ADMIN
    assert pr.lookup(raw, now=t0 + pr.TOKEN_TTL_SECS) is None
    with pytest.raises(pr.ResetError):
        pr.consume(raw, NEW, now=t0 + pr.TOKEN_TTL_SECS + 5)
    assert pw.verify(ADMIN, OLD)


def test_token_is_single_use(app, client, mails):
    _forgot(client, ADMIN)
    tok = _token(mails[-1]["link"])
    assert _reset(client, tok).status_code == 303
    r = _reset(client, tok, new="yet another password 9")
    assert r.status_code == 400 and "invalid or has expired" in r.text
    assert pw.verify(ADMIN, NEW) and not pw.verify(ADMIN, "yet another password 9")


def test_newest_token_voids_older_ones(app, client, mails):
    _forgot(client, ADMIN)
    _forgot(client, ADMIN)
    old, new = _token(mails[0]["link"]), _token(mails[1]["link"])
    assert old != new
    assert _reset(client, old).status_code == 400
    assert _reset(client, new).status_code == 303


def test_unknown_or_malformed_tokens_are_refused(app, client):
    for t in ("", "short", "a" * 43, "../../etc", "a" * 44):
        assert pr.lookup(t) is None
        assert _reset(client, t).status_code == 400
    assert client.get("/reset?token=" + "b" * 43).status_code == 400


def test_member_removed_after_the_mail_cannot_use_the_link(app):
    raw = pr.mint(MEMBER)
    with sqlite3.connect(os.environ["NEO_STATE_DB"]) as c:
        c.execute("DELETE FROM users WHERE lower(email) = ?", (MEMBER,))
    with pytest.raises(pr.ResetError):
        pr.consume(raw, NEW)


# ---------------------------------------------------------------- the reset itself

def test_reset_page_is_password_manager_friendly_and_private(app, client):
    raw = pr.mint(ADMIN)
    r = client.get(f"/reset?token={raw}")
    assert r.status_code == 200
    assert 'autocomplete="username"' in r.text and f'value="{ADMIN}"' in r.text
    assert r.text.count('autocomplete="new-password"') == 2
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "no-referrer"


def test_policy_failure_and_mismatch_do_not_burn_the_link(app, client, mails):
    _forgot(client, ADMIN)
    tok = _token(mails[-1]["link"])
    r = _reset(client, tok, new="short", confirm="short")
    assert r.status_code == 400 and "at least" in r.text
    r = _reset(client, tok, new=NEW, confirm=NEW + "x")
    assert r.status_code == 400 and "match" in r.text
    assert pw.verify(ADMIN, OLD)
    assert _reset(client, tok).status_code == 303                 # still usable


def test_policy_is_the_same_as_change_own_password(app):
    raw = pr.mint(ADMIN)
    with pytest.raises(pw.PasswordError):
        pr.consume(raw, "x" * (pw.MIN_LENGTH - 1))
    with pytest.raises(pw.PasswordError):
        pr.consume(raw, "x" * (pw.MAX_LENGTH + 1))
    assert pr.consume(raw, "x" * pw.MIN_LENGTH) == ADMIN


def test_success_sets_password_clears_must_change_and_notifies(app, client, mails):
    pw.set_password(ADMIN, OLD, by="admin", must_change=True)
    _forgot(client, ADMIN)
    r = _reset(client, _token(mails[-1]["link"]))
    assert r.status_code == 303 and r.headers["location"] == "/login?reset=done"
    assert not pw.must_change(ADMIN)
    assert _signin(client, ADMIN, NEW).status_code == 200
    assert _signin(client, ADMIN, OLD).status_code == 401
    assert mails[-1] == {"to": ADMIN, "kind": "changed", "link": None}
    assert "Your password was changed" in client.get("/login?reset=done").text


def test_success_clears_the_sign_in_lockout(app, client, mails):
    for _ in range(pw.EMAIL_LIMITER.limit):
        _signin(client, ADMIN, "wrong password guess")
    assert _signin(client, ADMIN, OLD).status_code == 429       # locked out
    _forgot(client, ADMIN)
    assert _reset(client, _token(mails[-1]["link"])).status_code == 303
    assert _signin(client, ADMIN, NEW).status_code == 200


# ---------------------------------------------------------------- rate limits

def test_forgot_is_rate_limited_per_address(app, client, mails):
    from neo.web.routes import password_auth as pa
    for i in range(pa.FORGOT_ADDR_LIMITER.limit):
        assert _forgot(client, f"x{i}@example.net").status_code == 200
    r = _forgot(client, ADMIN)
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert mails == []


def test_forgot_is_rate_limited_per_email_silently(app, client, mails):
    from neo.web.routes import password_auth as pa
    replies = []
    for i in range(pa.FORGOT_EMAIL_LIMITER.limit + 2):
        pa.FORGOT_ADDR_LIMITER._hits.clear()                     # isolate the email limit
        replies.append(_forgot(client, ADMIN))
    assert {r.status_code for r in replies} == {200}
    assert len({r.text for r in replies}) == 1                   # same neutral page
    assert len(mails) == pa.FORGOT_EMAIL_LIMITER.limit


def test_bad_tokens_are_rate_limited_per_address(app, client):
    from neo.web.routes import password_auth as pa
    for _ in range(pa.RESET_ADDR_LIMITER.limit):
        assert _reset(client, "c" * 43).status_code == 400
    good = pr.mint(ADMIN)
    assert _reset(client, good).status_code == 429
    assert pw.verify(ADMIN, OLD)


# ---------------------------------------------------------------- the link

def test_link_uses_the_configured_origin_not_the_host_header(app, mails):
    c = TestClient(app, base_url="https://evil.example.com")
    _forgot(c, ADMIN, headers={"X-Forwarded-Host": "evil.example.com"})
    [m] = mails
    assert m["link"].startswith(BASE + "/reset?token=")
    assert "evil" not in m["link"] and pr.valid_link(m["link"])


def test_no_public_origin_means_no_mail(app, client, monkeypatch, mails):
    monkeypatch.delenv("VULCAN_PUBLIC_URL")
    assert _forgot(client, ADMIN).status_code == 200
    assert mails == []


def test_reset_mail_template():
    link = f"{BASE}/reset?token={'d' * 43}"
    subject, text, html = pr.render("reset", link)
    assert "Neo" in subject and f'<a href="{link}">' in html
    assert "ignore this email" in text and "ignore this email" in html
    for body in (subject, text, html, *pr.render("changed")):
        assert "—" not in body and "–" not in body
    for bad in ("https://x.io/reset?token=short", "javascript:alert(1)",
                f"https://x.io/evil?token={'d' * 43}", f"{link}&x=1"):
        with pytest.raises(pr.ResetError):
            pr.render("reset", bad)


# ---------------------------------------------------------------- nothing secret in logs

def test_no_token_link_or_clear_address_in_logs(app, client, caplog, monkeypatch):
    sent = []
    monkeypatch.setattr(sm, "relay_enrolled", lambda *a, **k: False)
    monkeypatch.setenv("NEO_SMTP_URL", "smtp://mail.example.net:25")
    monkeypatch.setattr(sm, "send_smtp_message",
                        lambda to, subject, text, html, **kw: sent.append(text))
    caplog.set_level(logging.DEBUG)
    _forgot(client, ADMIN)
    _forgot(client, STRANGER)
    [text] = sent
    link = next(w for w in text.split() if w.startswith(BASE))
    tok = _token(link)
    assert _reset(client, tok).status_code == 303
    _reset(client, tok)                                          # a refused reuse logs too
    logs = caplog.text
    assert logs                                                   # it did log
    assert tok not in logs and link not in logs
    assert ADMIN not in logs and STRANGER not in logs
    assert "b***@example.net" in logs


# ---------------------------------------------------------------- delivery paths

class _FakeFeed:
    def __init__(self):
        self.bodies = []

    def enrolled(self):
        return True

    def _url(self, path):
        return "https://pub.test" + path

    def _signed(self, method, url, body):
        return (method, url, body)

    def _call(self, req):
        self.bodies.append(json.loads(req[2]))
        return 200, {}, b'{"ok": true}'


def test_relay_body_is_only_recipient_kind_and_link():
    link = f"{BASE}/reset?token={'e' * 43}"
    f = _FakeFeed()
    pr.send_relay(ADMIN, "reset", link, client=f)
    pr.send_relay(ADMIN, "changed", None, client=f)
    assert f.bodies[0] == {"to": ADMIN, "kind": "reset", "link": link}
    assert json.dumps(f.bodies[0]).count("e" * 43) == 1           # the link, nothing else
    assert f.bodies[1] == {"to": ADMIN, "kind": "changed"}


def test_deliver_order_smtp_then_publisher_then_relay_then_spool(app, monkeypatch, tmp_path):
    link = f"{BASE}/reset?token={'f' * 43}"
    seen = []
    monkeypatch.setattr(sm, "send_smtp_message", lambda *a, **k: seen.append("smtp"))
    monkeypatch.setattr(pr, "send_relay", lambda *a, **k: seen.append("relay"))
    from neo.web.routes import neo_setup_relay as relay
    monkeypatch.setattr(relay, "send_system_mail", lambda *a, **k: seen.append("publisher"))
    monkeypatch.setattr(sm, "relay_enrolled", lambda *a, **k: True)
    monkeypatch.setenv("NEO_SMTP_URL", "smtp://m.example.net")
    assert pr.deliver(ADMIN, "reset", link) == "smtp"
    monkeypatch.delenv("NEO_SMTP_URL")
    oc.set("publisher_enabled", True, by="test")
    assert pr.deliver(ADMIN, "reset", link) == "relay"
    oc.set("publisher_enabled", False, by="test")
    assert pr.deliver(ADMIN, "reset", link) == "relay"
    assert seen == ["smtp", "publisher", "relay"]
    monkeypatch.setattr(sm, "relay_enrolled", lambda *a, **k: False)
    with pytest.raises(sm.MailDeliveryError):                    # no spool dir: nothing
        pr.deliver(ADMIN, "reset", link)
    pr.spool_dir().mkdir(parents=True)
    assert pr.deliver(ADMIN, "reset", link) == "spool"
    [f] = list(pr.spool_dir().glob("*.json"))
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert json.loads(f.read_text())["link"] == link


def test_smtp_blocked_off_prod_is_a_delivery_error(monkeypatch):
    monkeypatch.setenv("NEO_SMTP_URL", "smtp://m.example.net")

    def blocked(*a, **k):
        raise RuntimeError("email sends are disabled outside prod")
    monkeypatch.setattr(sm, "send_smtp_message", blocked)
    with pytest.raises(sm.MailDeliveryError) as e:
        pr.deliver(ADMIN, "changed")
    assert e.value.code == "send_blocked"


def test_spool_drain_relays_and_drops_stale_or_malformed(app, monkeypatch):
    import time as _t
    d = pr.spool_dir()
    d.mkdir(parents=True)
    link = f"{BASE}/reset?token={'g' * 43}"
    now = int(_t.time())
    (d / "1-a.json").write_text(json.dumps({"to": ADMIN, "kind": "reset", "link": link, "at": now}))
    (d / "2-b.json").write_text(json.dumps({"to": ADMIN, "kind": "reset", "link": link,
                                            "at": now - pr.TOKEN_TTL_SECS - 1}))
    (d / "3-c.json").write_text("{not json")
    (d / "4-d.json").write_text(json.dumps({"to": "mailbox1050@mail.example, mailbox1051@mail.example", "kind": "changed", "at": now}))
    (d / "5-e.json").write_text(json.dumps({"to": ADMIN, "kind": "reset",
                                            "link": "https://evil.io/x", "at": now}))
    sent = []
    monkeypatch.setattr(pr, "send_relay", lambda *a: sent.append(a))
    out = pr.drain_spool()
    assert out == {"sent": 1, "dropped": 4, "failed": 0}
    assert sent == [(ADMIN, "reset", link)]
    assert list(d.iterdir()) == []                                # every file consumed


def test_spool_is_capped(app, monkeypatch):
    monkeypatch.setattr(sm, "relay_enrolled", lambda *a, **k: False)
    d = pr.spool_dir()
    d.mkdir(parents=True)
    for i in range(pr.SPOOL_MAX):
        (d / f"{i}.json").write_text("{}")
    with pytest.raises(sm.MailDeliveryError) as e:
        pr.deliver(ADMIN, "changed")
    assert e.value.code == "spool_full"


# ---------------------------------------------------------------- root CLI

def test_cli_prints_a_working_link_and_refuses_strangers(app, capsys, monkeypatch):
    monkeypatch.setenv("NEO_SETUP_ALLOW_NONROOT", "1")
    assert pr.main(["link", ADMIN.upper()]) == 0
    out = capsys.readouterr().out
    link = next(w for w in out.split() if w.startswith(BASE))
    assert pr.lookup(_token(link)) == ADMIN
    assert pr.main(["link", SSO]) == 3
    assert pr.main(["link", STRANGER]) == 3
    oc.set("auth_password_enabled", False, by="test")
    assert pr.main(["link", ADMIN]) == 3


def test_cli_is_root_only(app, monkeypatch, capsys):
    monkeypatch.delenv("NEO_SETUP_ALLOW_NONROOT", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert pr.main(["link", ADMIN]) == 3
    assert "run as root" in capsys.readouterr().err


def test_units_and_wrapper_are_wired():
    inst = ROOT / "neo" / "install"
    path_unit = (inst / "units" / "neo-password-mail.path").read_text()
    assert "PathExistsGlob=@NEO_DATA@/password-mail/*.json" in path_unit
    svc = (inst / "units" / "neo-password-mail.service").read_text()
    assert "ExecStart=/usr/local/bin/neo-setup password-mail" in svc
    wrapper = (inst / "neo-setup").read_text()
    assert "reset-password)" in wrapper and "runuser -u" in wrapper
    sh = (inst / "install.sh").read_text()
    assert '"$NEO_DATA/password-mail"' in sh and "neo-password-mail.path" in sh


# ---------------------------------------------------------------- publisher relay route

from neo.web.tests.test_neo_email_install import (  # noqa: E402,F401  (pub is a fixture)
    _email_enrolled, pub)

PW_PATH = "/api/neo/feed/v1/password-mail"


def _post_pw(cl, body):
    from neo.core import neo_feed_client as fc
    try:
        st, _h, out = cl._call(cl._signed("POST", cl._url(PW_PATH), json.dumps(body).encode()))
        return st, json.loads(out)
    except fc.FeedClientError as e:
        return e.status, None


LINK = f"{BASE}/reset?token={'h' * 43}"


def test_relay_mails_a_reset_link_to_the_bound_address_only(pub):
    cl = _email_enrolled(pub)
    st, out = _post_pw(cl, {"to": ADMIN, "kind": "reset", "link": LINK})
    assert st == 200 and out == {"ok": True}
    st, _ = _post_pw(cl, {"to": "attacker@example.com", "kind": "reset", "link": LINK})
    assert st == 403
    st, _ = _post_pw(cl, {"to": ADMIN, "kind": "changed", "link": "ignored"})
    assert st == 200
    [m1, m2] = pub["sent"]
    assert m1["to"] == ADMIN and f'<a href="{LINK}">' in m1["html"]
    assert m1["payload_ref"] == "neo-password-reset"
    assert m2["subject"] == "Your Neo password was changed" and "ignored" not in m2["html"]


@pytest.mark.parametrize("kind,link", [
    ("reset", "https://evil.io/phish"), ("reset", None), ("reset", LINK + "&a=1"),
    ("setup", LINK), ("", LINK)])
def test_relay_refuses_anything_but_a_reset_link(pub, kind, link):
    cl = _email_enrolled(pub)
    st, _ = _post_pw(cl, {"to": ADMIN, "kind": kind, "link": link})
    assert st == 400 and pub["sent"] == []


def test_relay_is_rate_limited_per_recipient(pub):
    from neo.web.routes import neo_setup_relay as relay
    cl = _email_enrolled(pub)
    codes = [_post_pw(cl, {"to": ADMIN, "kind": "changed"})[0]
             for _ in range(relay.PW_PER_RECIPIENT_HOUR + 1)]
    assert codes[-1] == 429 and codes[:-1] == [200] * relay.PW_PER_RECIPIENT_HOUR


def test_relay_limiter_per_instance():
    import tempfile
    from neo.web.routes import neo_setup_relay as relay
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "f.db")
        for i in range(relay.PW_PER_INSTANCE_HOUR):
            assert relay.allow_password_mail("i1", f"u{i}@x.io", db_path=db, now=1000.0) is None
        assert relay.allow_password_mail("i1", "mailbox1052@mail.example", db_path=db, now=1000.0) == "instance_hourly"
        assert relay.allow_password_mail("i1", "mailbox1052@mail.example", db_path=db, now=5000.0) is None


def test_relay_is_404_unless_publisher(pub):
    cl = _email_enrolled(pub)
    oc.set("publisher_enabled", False, by="test")
    st, _ = _post_pw(cl, {"to": ADMIN, "kind": "changed"})
    assert st == 404 and pub["sent"] == []
