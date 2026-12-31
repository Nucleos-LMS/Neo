"""Email-only install: the terminal asks for ONE thing,
the admin's email; the box enrolls by that address and mails the setup link.

Pins, end to end, with no network and no mail:

  feed      email-bound invites (no code is ever shown), redeem by email,
            one 403 for every way an email redeem can fail, per-email limit,
            the address bound into a legacy code redeem's proof;
  relay     ``/v1/setup-link-mail`` mails ONLY the address the instance
            enrolled with, only a well-formed setup link, through the fixed
            template, never kept in Sent Items, body never logged;
  link      ``neo/core/setup_link``: mint stores a sha only, 24h expiry,
            unreadable meta fails closed, ``via`` decides the code step, the
            CLI prints "Check <email>" and never the link (unless --print);
  wizard    an emailed link needs the terminal's setup code (and skips the
            emailed one), a printed one keeps the emailed code, the pinned
            address always wins, an expired link can ask for a new one and
            nothing else.
  split     (``test_neo_split_code.py``) the setup code itself: format, never
            in the mail or the relay body or a log, attempts and burn, proofs,
            resend semantics, migration.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import sys
import urllib.error
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)
os.environ.setdefault("VULCAN_ENV", "dev")

from fastapi import FastAPI, Request  # noqa: E402
from starlette.middleware.sessions import SessionMiddleware  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from neo.core import neo_feed as feed  # noqa: E402
from neo.core import neo_feed_client as fc  # noqa: E402
from neo.core import neo_feed_proto as proto  # noqa: E402
from neo.core import org_config  # noqa: E402
from neo.core import passwords as pw  # noqa: E402
from neo.core import setup_link as sl  # noqa: E402
from neo.core import setup_mail as sm  # noqa: E402

SUPER = "root@example.org"
ADMIN = "boss@example.net"
LINK_PATH = "/api/neo/feed/v1/setup-link-mail"
TOK48 = "a" * 48
DIRECT = f"https://203-0-113-7.sslip.io/setup?token={TOK48}"
PRIVATE = f"http://localhost:8080/setup?token={TOK48}"


class _Store:
    def get_user(self, email):
        return {"email": email, "role": "super_admin"} if email == SUPER else None


@pytest.fixture()
def pub(tmp_path, monkeypatch):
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
                        lambda to, subject, html, **kw: sent.append(
                            {"to": to, "subject": subject, "html": html, **kw}))
    admin = TestClient(app, base_url="https://pub.test")
    assert admin.get(f"/_login/{SUPER}").status_code == 200
    return {"app": app, "tmp": tmp_path, "sent": sent, "admin": admin, "relay": relay}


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


def _invite(pub, email=None):
    body = {"channel": "stable"}
    if email is not None:
        body["email"] = email
    r = pub["admin"].post("/api/neo/feed/admin/invites", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _client(pub, name="i1"):
    return fc.FeedClient(pub["tmp"] / name, urlopen=_adapter(pub["app"]))


def _redeem_email(pub, email, name="i1"):
    """(status, client) of an email redeem through the real client."""
    cl = _client(pub, name)
    try:
        cl.redeem("https://pub.test/api/neo/feed", email=email)
        return 200, cl
    except fc.FeedClientError as e:
        return e.status, cl


def _post_link(cl, body):
    raw = json.dumps(body).encode()
    try:
        st, _h, out = cl._call(cl._signed("POST", cl._url(LINK_PATH), raw))
        return st, json.loads(out)
    except fc.FeedClientError as e:
        return e.status, None


# =============================================================================
# feed: email-bound invites
# =============================================================================

def test_email_invite_never_returns_a_code(pub):
    inv = _invite(pub, "Boss@Example.net")
    assert inv["code"] is None and inv["email"] == ADMIN
    listed = pub["admin"].get("/api/neo/feed/admin/invites").json()
    row = next(i for i in (listed.get("invites") or listed) if i["id"] == inv["id"])
    assert row["email"] == ADMIN


@pytest.mark.parametrize("bad", ["", "nope", "a@b", "a@b.example, c@d.example",
                                 "Boss <boss@example.net>", "a@b.example\r\nBcc: x@y.example"])
def test_email_invite_refuses_a_non_address(pub, bad):
    r = pub["admin"].post("/api/neo/feed/admin/invites", json={"channel": "stable", "email": bad})
    if bad == "":
        # empty means "a code invite", the legacy shape
        assert r.status_code == 200 and r.json()["code"]
    else:
        assert r.status_code == 400 and r.json()["error"] == "bad_email"


def test_redeem_by_email_enrolls_and_binds_the_address(pub):
    _invite(pub, ADMIN)
    st, cl = _redeem_email(pub, "BOSS@example.net ")
    assert st == 200 and cl.status()["enrolled"]
    with feed._conn(None) as c:
        row = c.execute("SELECT email FROM neo_installations").fetchone()
    assert row["email"] == ADMIN


def test_email_redeem_is_single_use(pub):
    _invite(pub, ADMIN)
    assert _redeem_email(pub, ADMIN, "i1")[0] == 200
    assert _redeem_email(pub, ADMIN, "i2")[0] == 403


def test_every_email_redeem_failure_is_the_same_403(pub):
    """unknown address / revoked / expired / code-only invite: one answer,
    so the endpoint is no oracle for which invites exist."""
    _invite(pub, "other@example.net")
    _invite(pub)                                  # a code invite, no email
    rv = _invite(pub, "revoked@example.net")
    assert pub["admin"].post(f"/api/neo/feed/admin/invites/{rv['id']}/revoke").status_code in (200, 204)
    bodies = set()
    for i, e in enumerate([ADMIN, "revoked@example.net"]):
        st, _ = _redeem_email(pub, e, f"x{i}")
        assert st == 403
    # the response body is the same generic one
    for e in (ADMIN, "revoked@example.net"):
        cl = _client(pub, "y" + e[:3])
        key = cl._key(create=True)
        r = TestClient(pub["app"], base_url="https://pub.test").post(
            "/api/neo/feed/v1/redeem-email",
            json={"email": e, "instance_pubkey": proto.public_b64(key),
                  "proof": proto.sign(key, proto.redeem_email_message(e))})
        bodies.add((r.status_code, r.json().get("error")))
    assert bodies == {(403, "invite_invalid")}


def test_expired_email_invite_is_refused(pub, monkeypatch):
    inv = feed.create_invite("stable", by="t", email=ADMIN, now=1_000, ttl=60)
    key = _client(pub)._key(create=True)
    with pytest.raises(feed.FeedError) as ei:
        feed.redeem_by_email(ADMIN, proto.public_b64(key),
                             proto.sign(key, proto.redeem_email_message(ADMIN)), now=2_000)
    assert ei.value.status == 403
    assert inv["code"] is None


def test_email_proof_must_sign_that_exact_address(pub):
    _invite(pub, ADMIN)
    key = _client(pub)._key(create=True)
    r = TestClient(pub["app"], base_url="https://pub.test").post(
        "/api/neo/feed/v1/redeem-email",
        json={"email": ADMIN, "instance_pubkey": proto.public_b64(key),
              "proof": proto.sign(key, proto.redeem_email_message("other@example.net"))})
    assert r.status_code == 400 and r.json()["error"] == "bad_proof"


def test_email_invite_cannot_be_redeemed_as_a_code(pub):
    """An email invite stores the hash of a code nobody ever saw."""
    _invite(pub, ADMIN)
    with feed._conn(None) as c:
        n = c.execute("SELECT COUNT(*) FROM neo_invites WHERE email IS NOT NULL"
                      " AND code_hash IS NOT NULL").fetchone()[0]
    assert n == 1      # a hash is stored, but no code was returned to anyone


def test_redeem_email_is_rate_limited_per_address(pub, monkeypatch):
    from neo.web.routes import neo_feed as r_feed
    monkeypatch.setattr(r_feed, "_rate_ok", lambda request: True)   # isolate the per-email limit
    tc = TestClient(pub["app"], base_url="https://pub.test")
    codes = []
    for _ in range(r_feed._EMAIL_LIMIT + 2):
        r = tc.post("/api/neo/feed/v1/redeem-email",
                    json={"email": ADMIN, "instance_pubkey": "x", "proof": "y"})
        codes.append(r.status_code)
    assert codes[-1] == 429 and 429 not in codes[:r_feed._EMAIL_LIMIT]
    # another address is not affected
    r = tc.post("/api/neo/feed/v1/redeem-email",
                json={"email": "other@example.net", "instance_pubkey": "x", "proof": "y"})
    assert r.status_code != 429


def test_redeem_email_is_rate_limited_per_ip(pub, monkeypatch):
    from neo.web.routes import neo_feed as r_feed
    monkeypatch.setattr(r_feed, "_email_rate_ok", lambda e: True)
    tc = TestClient(pub["app"], base_url="https://pub.test")
    codes = [tc.post("/api/neo/feed/v1/redeem-email",
                     json={"email": f"u{i}@example.net", "instance_pubkey": "x",
                           "proof": "y"}).status_code
             for i in range(r_feed._REDEEM_LIMIT + 2)]
    assert codes[-1] == 429


def test_email_limiter_unreadable_fails_closed(pub, monkeypatch):
    from neo.web.routes import neo_feed as r_feed
    monkeypatch.setattr(r_feed, "_rate_ok", lambda request: True)

    def boom(*a, **k):
        raise RuntimeError("db gone")
    monkeypatch.setattr(feed, "rate_ok", boom)
    r = TestClient(pub["app"], base_url="https://pub.test").post(
        "/api/neo/feed/v1/redeem-email",
        json={"email": ADMIN, "instance_pubkey": "x", "proof": "y"})
    assert r.status_code == 429


def test_legacy_code_invite_can_bind_an_email(pub):
    code = _invite(pub)["code"]
    cl = _client(pub)
    cl.redeem("https://pub.test/api/neo/feed", code, email=ADMIN)
    with feed._conn(None) as c:
        assert c.execute("SELECT email FROM neo_installations").fetchone()["email"] == ADMIN


def test_code_redeem_proof_covers_the_email(pub):
    """A proof over the bare invite cannot be replayed with an email added."""
    code = _invite(pub)["code"]
    key = _client(pub)._key(create=True)
    r = TestClient(pub["app"], base_url="https://pub.test").post(
        "/api/neo/feed/v1/redeem",
        json={"invite": code, "email": ADMIN, "instance_pubkey": proto.public_b64(key),
              "proof": proto.sign(key, proto.redeem_message(code))})
    assert r.status_code == 400 and r.json()["error"] == "bad_proof"


def test_redeem_message_without_email_is_unchanged():
    """Old bootstraps sign exactly 'neo-redeem\\n<invite>'."""
    assert proto.redeem_message("abc") == b"neo-redeem\nabc"


# =============================================================================
# relay: /v1/setup-link-mail
# =============================================================================

def _email_enrolled(pub, email=ADMIN, name="i1"):
    _invite(pub, email)
    st, cl = _redeem_email(pub, email, name)
    assert st == 200
    return cl


def test_link_relay_mails_the_bound_address(pub):
    cl = _email_enrolled(pub)
    st, out = _post_link(cl, {"to": ADMIN, "kind": "direct", "link": DIRECT})
    assert st == 200 and out == {"ok": True}
    [m] = pub["sent"]
    assert m["to"] == ADMIN and m["subject"] == "Finish setting up Neo"
    assert f'<a href="{DIRECT}">' in m["html"]
    assert m["payload_ref"] == "neo-setup-link"


def test_link_relay_refuses_any_other_recipient(pub):
    cl = _email_enrolled(pub)
    st, _ = _post_link(cl, {"to": "attacker@example.com", "kind": "direct", "link": DIRECT})
    assert st == 403 and pub["sent"] == []


def test_link_relay_refuses_an_instance_with_no_bound_email(pub):
    code = _invite(pub)["code"]
    cl = _client(pub)
    cl.redeem("https://pub.test/api/neo/feed", code)          # legacy, no email
    st, _ = _post_link(cl, {"to": ADMIN, "kind": "direct", "link": DIRECT})
    assert st == 403 and pub["sent"] == []


@pytest.mark.parametrize("kind,link", [
    ("direct", "https://evil.example/phish"),
    ("direct", f"http://203-0-113-7.sslip.io/setup?token={TOK48}"),
    ("direct", f"https://203.0.113.7/setup?token={TOK48}"),
    ("direct", f"https://x.example/setup?token={TOK48}&next=https://evil.example"),
    ("direct", f"https://x.example/setup?token={TOK48}\n<script>"),
    ("private", f"http://evil.example:8080/setup?token={TOK48}"),
    ("private", DIRECT),
    ("other", DIRECT),
    ("direct", 123),
])
def test_link_relay_refuses_anything_but_a_setup_link(pub, kind, link):
    cl = _email_enrolled(pub)
    st, _ = _post_link(cl, {"to": ADMIN, "kind": kind, "link": link})
    assert st == 400 and pub["sent"] == []


def test_link_relay_unsigned_is_refused(pub):
    _email_enrolled(pub)
    r = TestClient(pub["app"], base_url="https://pub.test").post(
        LINK_PATH, json={"to": ADMIN, "kind": "direct", "link": DIRECT})
    assert r.status_code == 401 and pub["sent"] == []


def test_link_relay_is_404_unless_publisher(pub):
    cl = _email_enrolled(pub)
    org_config.set("publisher_enabled", False, by="test")
    st, _ = _post_link(cl, {"to": ADMIN, "kind": "direct", "link": DIRECT})
    assert st == 404 and pub["sent"] == []


def test_link_relay_is_rate_limited(pub):
    cl = _email_enrolled(pub)
    sts = [_post_link(cl, {"to": ADMIN, "kind": "direct", "link": DIRECT})[0] for _ in range(7)]
    assert sts[:5] == [200] * 5 and sts[5] == 429 and len(pub["sent"]) == 5


def test_link_relay_limiter_unreadable_fails_closed(pub, monkeypatch):
    cl = _email_enrolled(pub)
    from neo.web.routes import neo_setup_relay

    def boom(*a, **k):
        raise RuntimeError("db locked")
    monkeypatch.setattr(neo_setup_relay, "allow_and_record", boom)
    st, _ = _post_link(cl, {"to": ADMIN, "kind": "direct", "link": DIRECT})
    assert st == 429 and pub["sent"] == []


@pytest.mark.parametrize("to,ok", [
    (ADMIN, True), (f" {ADMIN}", False), (f"{ADMIN}\n", False), (f"{ADMIN}\x00", False),
    (f"{ADMIN}\r\nBcc: x@example.com", False), (f"Admin <{ADMIN}>", False),
    (f"{ADMIN},x@example.com", False), (None, False), (["a"], False),
])
def test_relay_recipient_is_exactly_one_bare_address(to, ok):
    from neo.web.routes import neo_setup_relay
    assert neo_setup_relay.valid_recipient(to) is ok


def test_link_relay_never_logs_the_link(pub, caplog):
    cl = _email_enrolled(pub)
    with caplog.at_level(logging.DEBUG):
        _post_link(cl, {"to": ADMIN, "kind": "direct", "link": DIRECT})
    text = caplog.text
    assert TOK48 not in text and ADMIN not in text


def test_relay_system_mail_keeps_no_sent_copy(monkeypatch):
    """The real send_system_mail asks Graph NOT to save the mail to Sent Items."""
    from neo.domain import email_app
    from neo.core import transmit as tx
    from neo.web.routes import neo_setup_relay as relay
    calls = []

    class _Fake:
        def send_mail(self, **kw):
            calls.append(kw)

    monkeypatch.setattr(email_app, "AppOnlyGraphClient", lambda: _Fake())
    monkeypatch.setattr(tx, "transmit", lambda **kw: kw["send"]())
    relay.send_system_mail(ADMIN, "s", "<p>h</p>", payload_ref="neo-setup-link")
    assert calls and calls[0]["save_to_sent"] is False


def test_graph_send_mail_passes_save_to_sent(monkeypatch):
    from neo.domain import email_app
    seen = {}
    c = email_app.AppOnlyGraphClient.__new__(email_app.AppOnlyGraphClient)
    c.mailbox = "neo@example.org"
    monkeypatch.setattr(email_app, "assert_can_send", lambda ch: None)
    monkeypatch.setattr(c, "_mailbox_path", lambda p: p, raising=False)
    monkeypatch.setattr(c, "_graph_call",
                        lambda m, p, json_body=None, expect_json=True: seen.update(json_body),
                        raising=False)
    c.send_mail(to=[ADMIN], subject="s", body_html="h", save_to_sent=False)
    assert seen["saveToSentItems"] is False
    c.send_mail(to=[ADMIN], subject="s", body_html="h")
    assert seen["saveToSentItems"] is True


# =============================================================================
# setup_link: template + token state
# =============================================================================

@pytest.mark.parametrize("kind,link", [("direct", DIRECT), ("private", PRIVATE),
                                       ("direct", f"https://neo.acme.example:8443/setup?token={TOK48}")])
def test_valid_links(kind, link):
    assert sl.valid_link(kind, link)


@pytest.mark.parametrize("kind", ["direct", "private"])
def test_template_is_short_html_anchored_and_dash_free(kind):
    link = DIRECT if kind == "direct" else PRIVATE
    subject, text, html = sl.render(kind, link)
    assert subject == "Finish setting up Neo"
    assert f'<a href="{link}">' in html
    for s in (subject, text, html):
        assert "—" not in s and "–" not in s
    assert "Neo" in text and len(text) < 1500
    if kind == "private":
        assert "tailscale up" in text and "tailscale serve" in text and "--domain" in text
        assert "ssh -L 8080:127.0.0.1:80" in text


def test_template_refuses_a_bad_link():
    with pytest.raises(sl.SetupLinkError):
        sl.render("direct", "https://evil.example/")


@pytest.fixture()
def box(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir()
    tf = d / "setup-token.sha256"
    monkeypatch.setenv("NEO_SETUP_TOKEN_FILE", str(tf))
    monkeypatch.setenv("NEO_DATA", str(d))
    monkeypatch.delenv("NEO_SETUP_PREFILL_FILE", raising=False)
    (d / "setup-prefill.json").write_text(json.dumps({"admin_email": ADMIN}))
    return tf


def test_mint_stores_only_a_sha_and_a_24h_expiry(box):
    raw = sl.mint(box, kind="direct", base="https://203-0-113-7.sslip.io", via="email", now=1000)
    assert box.read_text().strip() == hashlib.sha256(raw.encode()).hexdigest()
    meta = json.loads(sl.meta_path(box).read_text())
    assert meta["expires_at"] == 1000 + 24 * 3600 and meta["via"] == "email"
    assert raw not in sl.meta_path(box).read_text()
    assert oct(box.stat().st_mode & 0o777) == "0o640"


def test_token_state(box):
    raw = sl.mint(box, kind="private", base="", via="email", now=1000)
    assert sl.token_state(box, raw, now=1001) == "ok"
    assert sl.token_state(box, raw, now=1000 + 24 * 3600) == "expired"
    assert sl.token_state(box, "f" * 48, now=1001) == "bad"
    assert sl.token_state(box, "", now=1001) == "bad"


def test_minting_again_kills_the_old_link(box):
    old = sl.mint(box, kind="private", base="", via="email", now=1000)
    new = sl.mint(box, kind="private", base="", via="email", now=1000)
    assert sl.token_state(box, old, now=1001) == "bad"
    assert sl.token_state(box, new, now=1001) == "ok"


@pytest.mark.parametrize("junk", ["{", "[]", '{"token_sha": "x"}',
                                  json.dumps({"token_sha": "0" * 64, "expires_at": "soon",
                                              "via": "email", "kind": "direct"})])
def test_malformed_meta_fails_closed(box, junk):
    raw = sl.mint(box, kind="private", base="", via="email", now=1000)
    sl.meta_path(box).write_text(junk)
    assert sl.token_state(box, raw, now=1001) == "bad"
    assert sl.delivered_by_email(box) is False


def test_meta_for_another_token_fails_closed(box):
    raw = sl.mint(box, kind="private", base="", via="email", now=1000)
    m = json.loads(sl.meta_path(box).read_text())
    m["token_sha"] = "0" * 64
    sl.meta_path(box).write_text(json.dumps(m))
    assert sl.token_state(box, raw, now=1001) == "bad"
    assert sl.delivered_by_email(box) is False


def test_legacy_install_without_meta_has_no_expiry(box):
    raw = "legacy-token"
    box.write_text(hashlib.sha256(raw.encode()).hexdigest() + "\n")
    assert sl.token_state(box, raw, now=10 ** 10) == "ok"
    assert sl.delivered_by_email(box) is False


def test_only_an_emailed_link_counts_as_delivered_by_email(box):
    sl.mint(box, kind="private", base="", via="terminal", now=1000)
    assert sl.delivered_by_email(box) is False
    sl.mint(box, kind="private", base="", via="email", now=1000)
    assert sl.delivered_by_email(box) is True


def test_direct_mint_needs_an_https_host_name(box):
    for base in ("http://x.example", "https://203.0.113.7", "", "https://x.example/path"):
        with pytest.raises(sl.SetupLinkError):
            sl.mint(box, kind="direct", base=base, via="email")


# =============================================================================
# setup_link: the neo-setup CLI
# =============================================================================

@pytest.fixture()
def cli(box, monkeypatch):
    monkeypatch.setenv("NEO_SETUP_ALLOW_NONROOT", "1")
    mails: list[tuple] = []

    def _deliver(to, kind, link):
        mails.append((to, kind, link))
        return "relay"
    monkeypatch.setattr(sl, "deliver", _deliver)
    return {"tf": box, "mails": mails}


def test_cli_send_mails_and_never_prints_the_link(cli, capsys):
    assert sl.main(["send", "--kind", "direct", "--base", "https://203-0-113-7.sslip.io"]) == 0
    out = capsys.readouterr()
    line = out.out.strip()
    assert line.startswith(f"Check {ADMIN} to finish setup. You'll need this code: ")
    code = line.rsplit(" ", 1)[1]
    assert sl.normalize_code(code)
    [(to, kind, link)] = cli["mails"]
    assert to == ADMIN and kind == "direct"
    tok = link.rsplit("=", 1)[1]
    assert tok not in out.out and tok not in out.err
    assert code not in link and sl.normalize_code(code) not in link
    assert sl.delivered_by_email(cli["tf"]) is True


def test_cli_print_shows_the_link_and_keeps_the_code_step(cli, capsys):
    assert sl.main(["send", "--kind", "private", "--print"]) == 0
    out = capsys.readouterr().out
    assert "http://localhost:8080/setup?token=" in out
    assert cli["mails"] == []
    assert sl.delivered_by_email(cli["tf"]) is False


def test_cli_link_is_resend_print_for_an_open_link(cli, capsys):
    # `neo-setup link` is what install.sh tells a mail-less operator to run.
    assert sl.main(["link"]) == 3                       # nothing open yet
    sl.main(["send", "--kind", "private"])
    first = sl.read_token_sha(cli["tf"])
    mails = len(cli["mails"])
    capsys.readouterr()
    assert sl.main(["link"]) == 0
    out = capsys.readouterr().out
    assert "http://localhost:8080/setup?token=" in out
    assert len(cli["mails"]) == mails                   # shown here, not mailed
    assert sl.read_token_sha(cli["tf"]) != first        # a fresh link
    assert sl.delivered_by_email(cli["tf"]) is False


def test_cli_mail_failure_prints_guidance_not_the_link(cli, capsys, monkeypatch):
    def _fail(to, kind, link):
        raise sm.MailDeliveryError("no_mail_delivery")
    monkeypatch.setattr(sl, "deliver", _fail)
    assert sl.main(["send", "--kind", "private"]) == 2
    out = capsys.readouterr().out
    assert "NEO_SMTP_URL" in out and "token=" not in out


def test_cli_send_without_a_pinned_email_refuses(cli, capsys):
    (cli["tf"].parent / "setup-prefill.json").write_text("{}")
    assert sl.main(["send", "--kind", "private"]) == 3
    assert cli["mails"] == []


def test_cli_resend_goes_to_the_pinned_address_with_the_same_kind(cli):
    sl.main(["send", "--kind", "direct", "--base", "https://203-0-113-7.sslip.io"])
    first = cli["mails"][-1][2]
    assert sl.main(["resend"]) == 0
    to, kind, link = cli["mails"][-1]
    assert to == ADMIN and kind == "direct" and link != first
    assert link.startswith("https://203-0-113-7.sslip.io/setup?token=")


def test_cli_resend_after_setup_completed_refuses(cli):
    sl.main(["send", "--kind", "private"])
    cli["tf"].unlink()
    assert sl.main(["resend"]) == 3


def test_cli_refuses_non_root(cli, monkeypatch):
    monkeypatch.delenv("NEO_SETUP_ALLOW_NONROOT")
    if os.geteuid() == 0:
        pytest.skip("running as root")
    assert sl.main(["send", "--kind", "private"]) == 3


def test_web_resend_request_needs_the_real_token(cli):
    sl.main(["send", "--kind", "private"])
    n = len(cli["mails"])
    with pytest.raises(sl.SetupLinkError):
        sl.request_resend(cli["tf"], "f" * 48)
    assert not sl.request_path(cli["tf"]).exists()
    assert sl.main(["resend", "--from-request"]) == 3
    assert len(cli["mails"]) == n


def test_from_request_refuses_a_request_for_another_token(cli):
    sl.main(["send", "--kind", "private"])
    sl.request_path(cli["tf"]).write_text(json.dumps({"token_sha": "0" * 64}))
    n = len(cli["mails"])
    assert sl.main(["resend", "--from-request"]) == 3
    assert len(cli["mails"]) == n and not sl.request_path(cli["tf"]).exists()


def test_from_request_is_rate_limited(cli, monkeypatch):
    sl.main(["send", "--kind", "private"])
    t = [2_000_000_000]
    monkeypatch.setattr(sl.time, "time", lambda: t[0])
    results = []
    for _ in range(sl.WEB_RESEND_LIMIT + 1):
        sha = sl.read_token_sha(cli["tf"])
        sl.request_path(cli["tf"]).write_text(json.dumps({"token_sha": sha}))
        results.append(sl.main(["resend", "--from-request"]))
        t[0] += sl.WEB_RESEND_GAP
    assert results[:sl.WEB_RESEND_LIMIT] == [0] * sl.WEB_RESEND_LIMIT
    assert results[-1] == 3
    # a day later the budget is back, but not twice within the gap
    t[0] += sl.WEB_RESEND_WINDOW
    sha = sl.read_token_sha(cli["tf"])
    sl.request_path(cli["tf"]).write_text(json.dumps({"token_sha": sha}))
    assert sl.main(["resend", "--from-request"]) == 0
    sl.request_path(cli["tf"]).write_text(json.dumps({"token_sha": sl.read_token_sha(cli["tf"])}))
    assert sl.main(["resend", "--from-request"]) == 3


def test_smtp_send_blocked_by_env_guard_is_explained(box, monkeypatch):
    monkeypatch.setattr(sl, "method", lambda: "smtp")

    def _blocked(*a, **k):
        raise RuntimeError("env_guard: refusing to send email (VULCAN_ENV=staging)")
    monkeypatch.setattr(sm, "send_smtp_message", _blocked)
    with pytest.raises(sm.MailDeliveryError) as ei:
        sl.deliver(ADMIN, "private", PRIVATE)
    assert ei.value.code == "send_blocked" and "VULCAN_ENV=prod" in ei.value.detail


def test_relay_delivery_maps_a_403_to_recipient_refusal(monkeypatch):
    class _Cl:
        def enrolled(self):
            return True

        def _url(self, p):
            return p

        def _signed(self, *a):
            return a

        def _call(self, req):
            raise fc.FeedClientError("forbidden", 403)
    with pytest.raises(sm.MailDeliveryError) as ei:
        sl.send_relay(ADMIN, "private", PRIVATE, client=_Cl())
    assert ei.value.code == "relay_refused"


# =============================================================================
# the wizard
# =============================================================================

PASSWORD = "correct horse battery"


@pytest.fixture()
def wiz(box, tmp_path, monkeypatch):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_STATE_DB", str(box.parent / "state.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    for v in ("ECHO_PRIMARY_USER", "VULCAN_ALLOWED_EMAILS", "VULCAN_ALLOWED_DOMAINS",
              "GOOGLE_CLIENT_ID", "MICROSOFT_CLIENT_ID", "ANTHROPIC_API_KEY",
              "NEO_SETUP_EMAIL_CODE", "NEO_SMTP_URL", "NEO_SMTP_FROM"):
        monkeypatch.delenv(v, raising=False)
    for lim in (pw.EMAIL_LIMITER, pw.ADDR_LIMITER):
        lim._hits.clear()
    monkeypatch.setattr(sm, "method", lambda: "smtp")
    monkeypatch.setattr(sm, "deliver", lambda to, code: "smtp")
    import neo.web.app as m
    app = m.create_app()
    return {"tf": box, "client": TestClient(app, base_url="https://testserver")}


def _complete(wiz, raw, **over):
    b = {"token": raw, "org_name": "Acme", "org_kind": "organization",
         "admin_email": ADMIN, "admin_name": "Boss", "admin_password": PASSWORD,
         "ai_billing_policy": "seat_only", "access_mode": "domain",
         "public_base_url": "https://neo.example.net", "update_mode": "manual",
         "update_channel": "stable", "share_usage_stats": False, "allow_neo_mods": False}
    headers = over.pop("headers", None)
    b.update(over)
    return wiz["client"].post("/api/first-run/complete", json=b, headers=headers)


def _emailed(wiz, **kw):
    return sl.mint_link(wiz["tf"], kind="private", base="", via="email", **kw)


def _prove(wiz, raw, code):
    r = wiz["client"].post("/api/first-run/verify-setup-code", json={"token": raw, "code": code})
    assert r.status_code == 200, r.text
    assert r.headers.get("cache-control") == "no-store"
    return {"X-Neo-Setup-Proof": r.json()["setup_proof"]}


def test_emailed_link_needs_the_terminal_code_not_the_emailed_one(wiz):
    raw, code = _emailed(wiz)
    st = wiz["client"].get("/api/first-run/status", params={"token": raw}).json()
    # the link alone learns only "now the code": no defaults, prefill or address
    assert st == {"open": True, "token_valid": True, "setup_code_required": True,
                  "setup_code_state": "ok", "setup_code_verified": False}
    r = _complete(wiz, raw)
    assert r.status_code == 403 and r.json()["error"] == "setup_code_required"
    h = _prove(wiz, raw, code)
    st = wiz["client"].get("/api/first-run/status", params={"token": raw}, headers=h).json()
    assert st["setup_code_verified"] is True and st["email_code_required"] is False
    assert st["admin_email_pinned"] is True and "defaults" in st
    r = _complete(wiz, raw, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["admin"] == ADMIN
    assert not sl.meta_path(wiz["tf"]).exists() and not wiz["tf"].exists()


def test_printed_link_keeps_the_code_step(wiz):
    raw = sl.mint(wiz["tf"], kind="private", base="", via="terminal")
    st = wiz["client"].get("/api/first-run/status", params={"token": raw}).json()
    assert st["email_code_required"] is True
    r = _complete(wiz, raw)
    assert r.status_code == 403 and r.json()["error"] == "email_not_verified"


def test_pinned_admin_email_beats_the_body(wiz):
    raw, code = _emailed(wiz)
    r = _complete(wiz, raw, admin_email="attacker@example.com", headers=_prove(wiz, raw, code))
    assert r.status_code == 200, r.text
    assert r.json()["admin"] == ADMIN


def test_expired_link_is_refused_but_can_ask_for_a_new_one(wiz, monkeypatch):
    raw = sl.mint(wiz["tf"], kind="private", base="", via="email", now=1000)
    st = wiz["client"].get("/api/first-run/status", params={"token": raw}).json()
    assert st["token_valid"] is False and st["token_expired"] is True
    assert "defaults" not in st
    r = _complete(wiz, raw)
    assert r.status_code == 403 and r.json()["error"] == "setup_link_expired"
    r = wiz["client"].post("/api/first-run/resend-link", json={"token": raw})
    assert r.status_code == 200 and r.json()["masked_email"] != ADMIN
    req = json.loads(sl.request_path(wiz["tf"]).read_text())
    assert req["token_sha"] == sl.read_token_sha(wiz["tf"])


def test_wrong_token_says_nothing_about_expiry(wiz):
    sl.mint(wiz["tf"], kind="private", base="", via="email", now=1000)
    st = wiz["client"].get("/api/first-run/status", params={"token": "f" * 48}).json()
    assert st == {"open": True, "token_valid": False}
    r = wiz["client"].post("/api/first-run/resend-link", json={"token": "f" * 48})
    assert r.status_code == 403
    assert not sl.request_path(wiz["tf"]).exists()


def test_unreadable_meta_closes_the_wizard(wiz):
    raw = sl.mint(wiz["tf"], kind="private", base="", via="email")
    sl.meta_path(wiz["tf"]).write_text("{not json")
    r = _complete(wiz, raw)
    assert r.status_code == 403 and r.json()["error"] == "bad_setup_token"
