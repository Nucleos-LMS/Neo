"""First-run wizard, second factor: an emailed one-time code.

Pins the rule Avery set ("first require an emailed code, then
setup the initial password"): the installer's link ALONE no longer opens the
wizard. ``complete`` needs the nonce from a code mailed to the administrator
address the SERVER fixed, and creates THAT address whatever the body says.

No mail is ever sent: delivery is replaced with a recorder (or a fake SMTP
class), and env_guard blocks any real send under pytest anyway.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import org_config as oc  # noqa: E402
from neo.core import passwords as pw  # noqa: E402
from neo.core import setup_code as sc  # noqa: E402
from neo.core import setup_mail as sm  # noqa: E402

_REAL_METHOD, _REAL_DELIVER = sm.method, sm.deliver

RAW = "one-time-setup-token-abc123"
ADMIN = "boss@example.net"
PASSWORD = "correct horse battery"


class _Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def time(self):
        return self.t


@pytest.fixture(autouse=True)
def _fresh_limiters():
    for lim in (pw.EMAIL_LIMITER, pw.ADDR_LIMITER):
        lim._hits.clear()
    yield
    for lim in (pw.EMAIL_LIMITER, pw.ADDR_LIMITER):
        lim._hits.clear()


@pytest.fixture
def env(monkeypatch, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    creds = tmp_path / "creds"
    creds.mkdir()
    tok = data / "setup-token.sha256"
    tok.write_text(hashlib.sha256(RAW.encode()).hexdigest() + "\n")
    (data / "setup-prefill.json").write_text(json.dumps({"admin_email": ADMIN, "org_name": "Acme"}))
    monkeypatch.setenv("NEO_STATE_DB", str(data / "state.db"))
    monkeypatch.setenv("NEO_SETUP_TOKEN_FILE", str(tok))
    monkeypatch.setenv("NEO_DATA", str(data))
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    for v in ("ECHO_PRIMARY_USER", "VULCAN_ALLOWED_EMAILS", "VULCAN_ALLOWED_DOMAINS",
              "GOOGLE_CLIENT_ID", "MICROSOFT_CLIENT_ID", "ANTHROPIC_API_KEY",
              "NEO_SETUP_EMAIL_CODE", "NEO_SETUP_CONSOLE_CODE", "NEO_SMTP_URL", "NEO_SMTP_FROM",
              "NEO_SETUP_PREFILL_FILE"):
        monkeypatch.delenv(v, raising=False)
    clock = _Clock()
    monkeypatch.setattr(sc, "time", clock)
    sent: list[tuple[str, str]] = []

    def _deliver(to, code):
        sent.append((to, code))
        return "smtp"

    monkeypatch.setattr(sm, "method", lambda: "smtp")
    monkeypatch.setattr(sm, "deliver", _deliver)
    import neo.web.app as m
    app = m.create_app()
    return {"app": app, "tok": tok, "data": data, "clock": clock, "sent": sent,
            "client": TestClient(app, base_url="https://testserver")}


def _body(**over):
    b = {"token": RAW, "org_name": "Acme", "org_kind": "organization",
         "admin_email": ADMIN, "admin_name": "Boss", "admin_password": PASSWORD,
         "ai_billing_policy": "seat_only", "access_mode": "domain",
         "public_base_url": "https://neo.example.net", "update_mode": "manual",
         "update_channel": "stable", "share_usage_stats": False, "allow_neo_mods": False}
    b.update(over)
    return {k: v for k, v in b.items() if v is not None}


def _send(env, token=RAW):
    return env["client"].post("/api/first-run/send-code", json={"token": token})


def _verify(env, code, token=RAW):
    return env["client"].post("/api/first-run/verify-code", json={"token": token, "code": code})


def _verified_nonce(env) -> str:
    r = _send(env)
    assert r.status_code == 200, r.text
    code = env["sent"][-1][1]
    r = _verify(env, code)
    assert r.status_code == 200, r.text
    return r.json()["verification"]


def _wrong(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


def _nothing_written(env):
    store = env["app"].state.store
    assert store.list_users() == []
    assert oc.get("setup_completed", db=store) is False
    assert env["tok"].exists()


# --- status ---------------------------------------------------------------

def test_status_reports_masked_address_and_hides_the_full_one(env):
    st = env["client"].get("/api/first-run/status", params={"token": RAW}).json()
    assert st["email_code_required"] is True
    assert st["masked_email"] == "b***@example.net"
    assert st["email_source"] == "installer"
    assert st["email_verified"] is False and st["needs_email"] is False
    assert st["delivery"] == {"available": True, "method": "smtp"}
    assert ADMIN not in json.dumps(st)            # only masked before the code


def test_status_without_token_says_nothing_about_email(env):
    st = env["client"].get("/api/first-run/status").json()
    assert st == {"open": True, "token_valid": False}


def test_status_names_what_to_configure_when_no_delivery(env, monkeypatch):
    # With the console fallback turned off, a mail-less box still says what
    # to configure (the fallback itself: test_no_mail_server_holds_the_code_*).
    monkeypatch.setenv("NEO_SETUP_CONSOLE_CODE", "off")
    monkeypatch.setattr(sm, "method", lambda: None)
    st = env["client"].get("/api/first-run/status", params={"token": RAW}).json()
    assert st["delivery"]["available"] is False
    assert "NEO_SMTP_URL" in st["delivery"]["guidance"]
    assert "invite" in st["delivery"]["guidance"]


# --- the gate on complete -------------------------------------------------

@pytest.mark.parametrize("nonce", [None, "", "made-up", "x" * 300])
def test_complete_refused_without_a_valid_nonce(env, nonce):
    r = env["client"].post("/api/first-run/complete", json=_body(email_verification=nonce))
    assert r.status_code == 403 and r.json()["error"] == "email_not_verified"
    _nothing_written(env)


@pytest.mark.parametrize("nonce", ["", "made-up", None])
def test_a_live_verification_still_needs_ITS_nonce(env, nonce):
    """Someone else verified (a live verification exists); a guessed nonce or
    none at all must still be refused."""
    real = _verified_nonce(env)
    r = env["client"].post("/api/first-run/complete", json=_body(email_verification=nonce))
    assert r.status_code == 403 and r.json()["error"] == "email_not_verified"
    _nothing_written(env)
    assert real    # the genuine nonce was never sent


def test_nonce_is_bound_to_the_verified_address(env):
    """Verified as boss@, then the fixed address changed under the same link:
    the old verification does not carry over to the new address."""
    nonce = _verified_nonce(env)
    (env["data"] / "setup-prefill.json").write_text(json.dumps({"admin_email": "other@example.net"}))
    r = env["client"].post("/api/first-run/complete", json=_body(email_verification=nonce))
    assert r.status_code == 403 and r.json()["error"] == "email_not_verified"
    _nothing_written(env)


def test_link_plus_nonce_completes_and_uses_the_verified_address(env):
    c, store = env["client"], env["app"].state.store
    nonce = _verified_nonce(env)
    st = c.get("/api/first-run/status", params={"token": RAW}).json()
    assert st["email_verified"] is True
    r = c.post("/api/first-run/complete",
               json=_body(email_verification=nonce, admin_email="evil@attacker.example"))
    assert r.status_code == 200, r.text
    assert r.json()["admin"] == ADMIN
    assert store.get_user(ADMIN)["role"] == "super_admin"
    assert store.get_user("evil@attacker.example") is None
    assert oc.primary_user_email(db=store) == ADMIN
    assert pw.verify(ADMIN, PASSWORD, db=store)


def test_completion_deletes_token_prefill_and_every_state_file(env):
    nonce = _verified_nonce(env)
    d = env["data"]
    assert (d / sc.CODE_FILE).exists() and (d / sc.VERIFIED_FILE).exists()
    r = env["client"].post("/api/first-run/complete", json=_body(email_verification=nonce))
    assert r.status_code == 200, r.text
    for name in ("setup-token.sha256", "setup-prefill.json", *sc.STATE_FILES):
        assert not (d / name).exists(), name


def test_nonce_expires_after_30_minutes(env):
    nonce = _verified_nonce(env)
    env["clock"].t += sc.NONCE_TTL_SECS + 1
    r = env["client"].post("/api/first-run/complete", json=_body(email_verification=nonce))
    assert r.status_code == 403 and r.json()["error"] == "email_not_verified"
    _nothing_written(env)


def test_nonce_is_bound_to_the_setup_token(env):
    nonce = _verified_nonce(env)
    other = "a-fresh-installer-token"
    env["tok"].write_text(hashlib.sha256(other.encode()).hexdigest())
    r = env["client"].post("/api/first-run/complete",
                           json=_body(token=other, email_verification=nonce))
    assert r.status_code == 403 and r.json()["error"] == "email_not_verified"


def test_nonce_is_spent_by_the_submit(env, monkeypatch):
    nonce = _verified_nonce(env)
    from neo.core import secret_write
    # Make a write fail AFTER the nonce check; this path re-opens the wizard.
    real, broken = secret_write.apply_secret, {"on": True}

    def _boom(*a, **k):
        if broken["on"]:
            raise RuntimeError("vault down")
        return real(*a, **k)
    monkeypatch.setattr(secret_write, "apply_secret", _boom)
    key = "sk-ant-api03-" + "k" * 40
    body = _body(email_verification=nonce, ai_billing_policy="seat_then_api_key", api_key=key)
    r = env["client"].post("/api/first-run/complete", json=body)
    assert r.status_code == 500 and r.json()["error"] == "api_key_store_failed"
    broken["on"] = False
    r = env["client"].post("/api/first-run/complete", json=body)
    assert r.status_code == 403 and r.json()["error"] == "email_not_verified"


# --- codes ----------------------------------------------------------------

def test_send_never_echoes_the_code_and_stores_only_an_hmac(env):
    r = _send(env)
    assert r.status_code == 200, r.text
    code = env["sent"][-1][1]
    assert env["sent"][-1][0] == ADMIN
    assert len(code) == 6 and code.isdigit()
    j = r.json()
    assert code not in json.dumps(j)
    assert j["masked_email"] == "b***@example.net" and j["method"] == "smtp"
    raw = (env["data"] / sc.CODE_FILE).read_text()
    assert code not in raw
    st = json.loads(raw)
    import hmac as _h
    assert st["mac"] == _h.new(bytes.fromhex(st["salt"]), code.encode(), hashlib.sha256).hexdigest()


def test_state_files_are_0600(env):
    _verified_nonce(env)
    for name in (sc.CODE_FILE, sc.VERIFIED_FILE):
        mode = stat.S_IMODE((env["data"] / name).stat().st_mode)
        assert mode == 0o600, (name, oct(mode))


def test_five_wrong_codes_burn_it(env):
    _send(env)
    code = env["sent"][-1][1]
    for left in (4, 3, 2, 1):
        r = _verify(env, _wrong(code))
        assert r.status_code == 400 and r.json()["error"] == "wrong_code"
        assert r.json()["attempts_left"] == left
    r = _verify(env, _wrong(code))
    assert r.status_code == 429 and r.json()["error"] == "too_many_attempts"
    r = _verify(env, code)                         # even the right one, now
    assert r.status_code == 429 and r.json()["error"] == "too_many_attempts"


def test_malformed_code_counts_as_a_wrong_attempt(env):
    _send(env)
    r = _verify(env, "abc")
    assert r.status_code == 400 and r.json()["attempts_left"] == 4


def test_expired_code_refused(env):
    _send(env)
    code = env["sent"][-1][1]
    env["clock"].t += sc.CODE_TTL_SECS + 1
    r = _verify(env, code)
    assert r.status_code == 400 and r.json()["error"] == "expired"


def test_code_is_single_use(env):
    _send(env)
    code = env["sent"][-1][1]
    assert _verify(env, code).status_code == 200
    r = _verify(env, code)
    assert r.status_code == 400 and r.json()["error"] == "no_code"


def test_resend_replaces_the_old_code(env):
    _send(env)
    first = env["sent"][-1][1]
    env["clock"].t += sc.SEND_COOLDOWN_SECS + 1
    assert _send(env).status_code == 200
    second = env["sent"][-1][1]
    if first == second:                             # 1 in a million; retry once
        env["clock"].t += sc.SEND_COOLDOWN_SECS + 1
        _send(env)
        second = env["sent"][-1][1]
    r = _verify(env, first)
    assert r.status_code == 400 and r.json()["error"] == "wrong_code"
    assert _verify(env, second).status_code == 200


def test_resend_resets_the_attempt_counter(env):
    _send(env)
    code = env["sent"][-1][1]
    for _ in range(sc.MAX_ATTEMPTS):
        _verify(env, _wrong(code))
    env["clock"].t += sc.SEND_COOLDOWN_SECS + 1
    _send(env)
    assert _verify(env, env["sent"][-1][1]).status_code == 200


def test_send_cooldown_is_60_seconds(env):
    assert _send(env).status_code == 200
    r = _send(env)
    assert r.status_code == 429 and r.json()["error"] == "rate_limited"
    assert int(r.headers["Retry-After"]) == sc.SEND_COOLDOWN_SECS
    env["clock"].t += sc.SEND_COOLDOWN_SECS - 1
    assert _send(env).status_code == 429
    env["clock"].t += 2
    assert _send(env).status_code == 200
    assert len(env["sent"]) == 2


def test_five_sends_per_hour(env):
    for _ in range(sc.SENDS_PER_HOUR):
        assert _send(env).status_code == 200
        env["clock"].t += sc.SEND_COOLDOWN_SECS + 1
    r = _send(env)
    assert r.status_code == 429 and r.json()["error"] == "rate_limited"
    env["clock"].t += 3600
    assert _send(env).status_code == 200


def test_ten_sends_per_setup_token_then_never(env):
    for _ in range(sc.SENDS_PER_TOKEN):
        assert _send(env).status_code == 200
        env["clock"].t += 3600
    r = _send(env)
    assert r.status_code == 429 and r.json()["error"] == "send_limit_reached"
    # status tells the wizard no resend will ever come (not a countdown)
    st = env["client"].get("/api/first-run/status", params={"token": RAW}).json()
    assert st["resend_in"] == -1
    env["clock"].t += 30 * 86400
    assert _send(env).json()["error"] == "send_limit_reached"
    # a FRESH setup token (re-run installer) gets a fresh budget
    other = "fresh-token"
    env["tok"].write_text(hashlib.sha256(other.encode()).hexdigest())
    assert _send(env, token=other).status_code == 200


def test_code_is_bound_to_the_address_it_was_sent_to(env):
    """If the fixed address changes under the same link (installer rewrote the
    prefill), a code mailed to the OLD address proves nothing about the new one."""
    assert _send(env).status_code == 200
    code = env["sent"][-1][1]
    (env["data"] / "setup-prefill.json").write_text(json.dumps({"admin_email": "other@example.net"}))
    r = _verify(env, code)
    assert r.status_code == 400 and r.json()["error"] == "no_code"
    assert not (env["data"] / sc.VERIFIED_FILE).exists()


def test_send_requires_the_setup_token(env):
    r = _send(env, token="wrong")
    assert r.status_code == 403 and r.json()["error"] == "bad_setup_token"
    r = _verify(env, "123456", token="wrong")
    assert r.status_code == 403
    assert env["sent"] == []


def test_no_delivery_path_is_503_and_spends_no_budget(env, monkeypatch):
    monkeypatch.setenv("NEO_SETUP_CONSOLE_CODE", "off")
    monkeypatch.setattr(sm, "method", lambda: None)
    r = _send(env)
    assert r.status_code == 503 and r.json()["error"] == "no_mail_delivery"
    assert "NEO_SMTP_URL" in r.json()["detail"]
    assert not (env["data"] / sc.CODE_FILE).exists()
    # ...and the wizard still does not fall open
    r = env["client"].post("/api/first-run/complete", json=_body())
    assert r.status_code == 403 and r.json()["error"] == "email_not_verified"


def test_failed_delivery_stores_no_code(env, monkeypatch):
    def _boom(to, code):
        raise sm.MailDeliveryError("smtp_failed", "SMTPAuthenticationError")
    monkeypatch.setattr(sm, "deliver", _boom)
    r = _send(env)
    assert r.status_code == 502 and r.json()["error"] == "delivery_failed"
    st = json.loads((env["data"] / sc.CODE_FILE).read_text())
    assert "mac" not in st and len(st["sends"]) == 1      # attempt counted, no code


# --- the administrator address --------------------------------------------

def test_without_prefill_the_address_is_asked_once_and_pinned(env):
    (env["data"] / "setup-prefill.json").unlink()
    c = env["client"]
    st = c.get("/api/first-run/status", params={"token": RAW}).json()
    assert st["needs_email"] is True and st["masked_email"] == ""
    r = _send(env)
    assert r.status_code == 409 and r.json()["error"] == "needs_email"
    r = c.post("/api/first-run/admin-email", json={"token": RAW, "email": "Pat@Example.ORG"})
    assert r.status_code == 200 and r.json()["masked_email"] == "p***@example.org"
    f = env["data"] / sc.EMAIL_FILE
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    r = c.post("/api/first-run/admin-email", json={"token": RAW, "email": "evil@x.example"})
    assert r.status_code == 409 and r.json()["error"] == "email_fixed"
    _send(env)
    assert env["sent"][-1][0] == "pat@example.org"
    nonce = c.post("/api/first-run/verify-code",
                   json={"token": RAW, "code": env["sent"][-1][1]}).json()["verification"]
    r = c.post("/api/first-run/complete",
               json=_body(email_verification=nonce, admin_email="evil@x.example"))
    assert r.status_code == 200 and r.json()["admin"] == "pat@example.org"


def test_pin_refused_when_installer_fixed_the_address(env):
    r = env["client"].post("/api/first-run/admin-email",
                           json={"token": RAW, "email": "evil@x.example"})
    assert r.status_code == 409 and r.json()["error"] == "email_fixed"


def test_pin_requires_the_token_and_a_valid_address(env):
    (env["data"] / "setup-prefill.json").unlink()
    c = env["client"]
    assert c.post("/api/first-run/admin-email",
                  json={"token": "nope", "email": "a@b.example"}).status_code == 403
    for bad in ("", "not-an-email", "a@b.example, c@d.example", "A <a@b.example>"):
        r = c.post("/api/first-run/admin-email", json={"token": RAW, "email": bad})
        assert r.status_code == 400, bad
    assert not (env["data"] / sc.EMAIL_FILE).exists()


def test_a_pin_from_another_setup_token_is_ignored(env):
    (env["data"] / "setup-prefill.json").unlink()
    env["client"].post("/api/first-run/admin-email", json={"token": RAW, "email": "a@b.example"})
    other = "fresh-token"
    env["tok"].write_text(hashlib.sha256(other.encode()).hexdigest())
    st = env["client"].get("/api/first-run/status", params={"token": other}).json()
    assert st["needs_email"] is True


# --- fail closed ------------------------------------------------------------

@pytest.mark.parametrize("name", [sc.VERIFIED_FILE, sc.EMAIL_FILE])
def test_corrupt_gate_state_refuses_complete(env, name):
    nonce = _verified_nonce(env)
    if name == sc.EMAIL_FILE:
        # the pin is only consulted when the installer wrote no address
        (env["data"] / "setup-prefill.json").unlink()
    (env["data"] / name).write_text("{not json")
    r = env["client"].post("/api/first-run/complete", json=_body(email_verification=nonce))
    assert r.status_code == 503 and r.json()["error"] == "state_unreadable"
    _nothing_written(env)


@pytest.mark.parametrize("name", [sc.CODE_FILE, sc.EMAIL_FILE])
def test_corrupt_code_state_refuses_send_and_verify(env, name):
    _send(env)
    if name == sc.EMAIL_FILE:
        (env["data"] / "setup-prefill.json").unlink()
    (env["data"] / name).write_text("[1, 2]")
    env["clock"].t += 3600
    for r in (_send(env), _verify(env, env["sent"][-1][1])):
        assert r.status_code == 503 and r.json()["error"] == "state_unreadable"
    st = env["client"].get("/api/first-run/status", params={"token": RAW}).json()
    assert st["state_error"] == "state_unreadable"


def test_unreadable_state_fails_closed(env):
    if os.geteuid() == 0:
        pytest.skip("root reads 0000 files")
    _send(env)
    f = env["data"] / sc.CODE_FILE
    f.chmod(0)
    try:
        r = _verify(env, "123456")
        assert r.status_code == 503 and r.json()["error"] == "state_unreadable"
    finally:
        f.chmod(0o600)


# --- kill switch ------------------------------------------------------------

def test_kill_switch_off_restores_single_factor(env, monkeypatch):
    monkeypatch.setenv("NEO_SETUP_EMAIL_CODE", "off")
    st = env["client"].get("/api/first-run/status", params={"token": RAW}).json()
    assert st["email_code_required"] is False
    assert st["prefill"]["admin_email"] == ADMIN
    assert _send(env).status_code == 409
    # Even single-factor, the installer's pinned address wins over the body.
    r = env["client"].post("/api/first-run/complete", json=_body(admin_email="other@example.net"))
    assert r.status_code == 200, r.text
    assert r.json()["admin"] == ADMIN
    assert env["sent"] == []


@pytest.mark.parametrize("val", ["", "on", "yes", "required", "true"])
def test_anything_but_off_means_required(env, monkeypatch, val):
    monkeypatch.setenv("NEO_SETUP_EMAIL_CODE", val)
    r = env["client"].post("/api/first-run/complete", json=_body())
    assert r.status_code == 403 and r.json()["error"] == "email_not_verified"


# --- the real delivery path, transport faked ----------------------------------

def test_end_to_end_through_real_smtp_delivery(env, monkeypatch):
    """No mocked deliver(): NEO_SMTP_URL -> setup_mail.send_smtp -> fake
    SMTP_SSL. Proves the endpoint really hands the code to the mailer."""
    monkeypatch.setattr(sm, "method", _REAL_METHOD)     # un-patch the recorder
    monkeypatch.setattr(sm, "deliver", _REAL_DELIVER)
    monkeypatch.setenv("NEO_SMTP_URL", "smtps://neo%40acme.example:pw@mail.acme.example:465")
    monkeypatch.setenv("NEO_SMTP_FROM", "neo@acme.example")
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")
    msgs = []

    class FakeSSL:
        def __init__(self, host, port, timeout=None, context=None):
            assert context is not None and context.verify_mode.name == "CERT_REQUIRED"
            assert context.check_hostname is True

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, u, p):
            pass

        def send_message(self, m):
            msgs.append(m)

    import smtplib   # the wire lives in neo/core/transmit.py (G4)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSSL)
    r = _send(env)
    assert r.status_code == 200, r.text
    assert len(msgs) == 1 and msgs[0]["To"] == ADMIN
    assert msgs[0]["Subject"] == "Your Neo setup code"
    body = msgs[0].get_body(("plain",)).get_content()
    import re
    code = re.search(r"\b(\d{6})\b", body).group(1)
    assert _verify(env, code).status_code == 200


# --- no mail on this server: the code is held for `neo-setup show-code` -----
# Staging reinstall: a self-hosted box with no mail path
# could only finish setup with NEO_SETUP_EMAIL_CODE=off (factor gone).

def _show_code(env, monkeypatch, capsys) -> tuple[int, str]:
    from neo.core import setup_link
    monkeypatch.setenv("NEO_SETUP_ALLOW_NONROOT", "1")
    monkeypatch.setattr(setup_link, "time", env["clock"])
    capsys.readouterr()
    rc = setup_link.main(["show-code"])
    c = capsys.readouterr()
    return rc, c.out + c.err


def test_no_mail_server_holds_the_code_for_show_code(env, monkeypatch, capsys, caplog):
    monkeypatch.setattr(sm, "method", lambda: None)
    st = env["client"].get("/api/first-run/status", params={"token": RAW}).json()
    assert st["delivery"]["available"] is True and st["delivery"]["method"] == "console"
    assert "neo-setup show-code" in st["delivery"]["guidance"]
    rc, out = _show_code(env, monkeypatch, capsys)
    assert rc == 3 and "no code is waiting" in out
    with caplog.at_level("INFO"):
        r = _send(env)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["method"] == "console" and "neo-setup show-code" in j["detail"]
    assert env["sent"] == []                              # nothing was mailed
    held = env["data"] / sc.CONSOLE_FILE
    assert stat.S_IMODE(held.stat().st_mode) == 0o600
    code = json.loads(held.read_text())["code"]
    assert code not in json.dumps(j)                      # never returned...
    assert code not in caplog.text                        # ...never logged
    rc, out = _show_code(env, monkeypatch, capsys)
    assert rc == 0 and code in out and "b***@example.net" in out
    r = _verify(env, code)
    assert r.status_code == 200, r.text
    assert not held.exists()                              # single use
    r = env["client"].post("/api/first-run/complete",
                           json=_body(email_verification=r.json()["verification"]))
    assert r.status_code == 200, r.text


def test_held_code_expires_and_is_bound_to_the_token(env, monkeypatch, capsys):
    monkeypatch.setattr(sm, "method", lambda: None)
    assert _send(env).status_code == 200
    tsha = sc.token_digest(env["tok"])
    assert sc.read_console_code(env["data"], tsha) is not None
    assert sc.read_console_code(env["data"], "0" * 64) is None
    env["clock"].t += sc.CODE_TTL_SECS + 1
    assert sc.read_console_code(env["data"], tsha) is None
    rc, out = _show_code(env, monkeypatch, capsys)
    assert rc == 3


def test_mail_still_wins_where_it_works(env):
    r = _send(env)
    assert r.status_code == 200 and r.json()["method"] == "smtp"
    assert len(env["sent"]) == 1
    assert not (env["data"] / sc.CONSOLE_FILE).exists()


def test_the_wizards_own_payload_key_pins_the_address(env):
    """FirstRunPage.tsx posts {admin_email}; the API once read only {email}, so a
    server with no installer-recorded address could not get past step 1."""
    (env["data"] / "setup-prefill.json").unlink()
    r = env["client"].post("/api/first-run/admin-email",
                           json={"token": RAW, "admin_email": "Pat@Example.ORG"})
    assert r.status_code == 200 and r.json()["masked_email"] == "p***@example.org"
