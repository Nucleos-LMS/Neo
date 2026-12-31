"""The split setup code: the emailed link is one half,
the code printed in the installer's terminal is the other.

Pins:
  code      format, alphabet, >= 30 bits, from ``secrets``, normalization,
            only an HMAC stored, malformed code meta fails closed;
  channels  the code is never in the mail (SMTP or relay request body),
            never in the rendered template, never logged;
  attempts  constant-time compare, CODE_MAX_ATTEMPTS then burned, burn
            survives a web resend, ``neo-setup code`` refuses a burned link;
  proof     bound to the token AND the code, expires, required by every
            wizard endpoint that reads prefill or completes setup;
  resend    root resend = new link + new code; web resend keeps the code,
            never prints one, refuses a printed/burned/missing code;
  migration a pre-code emailed link fails closed with the resend fix; a
            completed instance is untouched.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re

import pytest

from neo.core import passwords as pw
from neo.core import setup_link as sl
from neo.core import setup_mail as sm

from .test_neo_email_install import (  # noqa: F401 — fixtures
    ADMIN, PASSWORD, _complete, _emailed, _prove, box, cli, wiz)

PROOF = "X-Neo-Setup-Proof"


def _code_from(out: str) -> str:
    [code] = re.findall(r"\b[2-9A-Z]{4}-[2-9A-Z]{3}\b", out)
    return code


# =============================================================================
# the code
# =============================================================================

def test_code_format_and_entropy():
    assert not set("0O1IL") & set(sl.CODE_ALPHABET)
    assert len(set(sl.CODE_ALPHABET)) == len(sl.CODE_ALPHABET)
    assert sl.CODE_LEN * math.log2(len(sl.CODE_ALPHABET)) >= 30
    seen = set()
    for _ in range(200):
        c = sl.new_code()
        assert len(c) == sl.CODE_LEN + 1 and c[4] == "-"
        assert all(ch in sl.CODE_ALPHABET for ch in c.replace("-", ""))
        seen.add(c)
    assert len(seen) == 200


def test_code_uses_secrets(monkeypatch):
    calls = []
    real = sl.secrets.choice
    monkeypatch.setattr(sl.secrets, "choice", lambda seq: calls.append(1) or real(seq))
    sl.new_code()
    assert len(calls) == sl.CODE_LEN


@pytest.mark.parametrize("typed,want", [
    ("k7qm-4mx", "K7QM4MX"), (" K7QM 4MX ", "K7QM4MX"), ("K7QM4MX", "K7QM4MX"),
    ("K7QM-4M", None), ("K7QM-4MO", None), ("K7QM-4M0", None), ("", None), (None, None),
    (12345678, None), ("K" * 100, None)])
def test_normalize_code(typed, want):
    assert sl.normalize_code(typed) == want


def test_only_an_hmac_of_the_code_is_stored(box):
    raw, code = sl.mint_link(box, kind="private", base="", via="email")
    text = sl.meta_path(box).read_text()
    m = json.loads(text)
    assert code not in text and sl.normalize_code(code) not in text
    assert len(m["code_salt"]) == 32 and len(m["code_mac"]) == 64
    assert m["token_sha"] == hashlib.sha256(raw.encode()).hexdigest()


def test_printed_link_has_no_setup_code(box):
    raw, code = sl.mint_link(box, kind="private", base="", via="terminal")
    assert code is None and "code_mac" not in json.loads(sl.meta_path(box).read_text())
    assert sl.split_required(box) is False


@pytest.mark.parametrize("field,val", [("code_mac", "zz"), ("code_salt", 5),
                                       ("code_mac", "0" * 63)])
def test_malformed_code_meta_fails_closed(box, field, val):
    raw, _ = sl.mint_link(box, kind="private", base="", via="email")
    m = json.loads(sl.meta_path(box).read_text())
    m[field] = val
    sl.meta_path(box).write_text(json.dumps(m))
    assert sl.token_state(box, raw) == "bad"
    assert sl.split_required(box) is False
    with pytest.raises(sl.SetupLinkError):
        sl.verify_code(box, "AAAA-AAA")


# =============================================================================
# the code never leaves the terminal
# =============================================================================

class _Relay:
    bodies: list = []

    def __init__(self):
        pass

    def enrolled(self):
        return True

    def _url(self, p):
        return p

    def _signed(self, method, url, body):
        _Relay.bodies.append(body)
        return (method, url, body)

    def _call(self, req):
        return 200, {}, b"{}"


def test_relay_request_body_never_contains_the_code(box, monkeypatch, capsys, caplog):
    monkeypatch.setenv("NEO_SETUP_ALLOW_NONROOT", "1")
    monkeypatch.setattr(sl, "method", lambda: "relay")
    import neo.core.neo_feed_client as fcmod
    monkeypatch.setattr(fcmod, "FeedClient", _Relay)
    _Relay.bodies = []
    caplog.set_level(logging.DEBUG)
    assert sl.main(["send", "--kind", "direct", "--base", "https://203-0-113-7.sslip.io"]) == 0
    code = _code_from(capsys.readouterr().out)
    [body] = _Relay.bodies
    req = json.loads(body)
    assert set(req) == {"to", "kind", "link"}
    for c in (code, sl.normalize_code(code), code.lower()):
        assert c not in body.decode()
        assert c not in caplog.text
    # what the publisher renders from that body has no code either
    for part in sl.render(req["kind"], req["link"]):
        assert code not in part and sl.normalize_code(code) not in part


def test_smtp_mail_never_contains_the_code_and_says_where_it_is(box, monkeypatch, capsys, caplog):
    monkeypatch.setenv("NEO_SETUP_ALLOW_NONROOT", "1")
    monkeypatch.setattr(sl, "method", lambda: "smtp")
    sent = []
    monkeypatch.setattr(sm, "send_smtp_message", lambda *a, **k: sent.append((a, k)))
    caplog.set_level(logging.DEBUG)
    assert sl.main(["send", "--kind", "private"]) == 0
    code = _code_from(capsys.readouterr().out)
    [(args, kw)] = sent
    blob = json.dumps([args, kw])
    assert code not in blob and sl.normalize_code(code) not in blob
    assert code not in caplog.text and sl.normalize_code(code) not in caplog.text
    _to, _subject, text, html = args
    assert "sudo neo-setup code" in text and "<code>sudo neo-setup code</code>" in html
    assert "setup code that was shown in your terminal" in text


@pytest.mark.parametrize("kind", ["direct", "private"])
def test_template_tells_both_kinds_about_the_code(kind):
    link = (f"https://203-0-113-7.sslip.io/setup?token={'a' * 48}" if kind == "direct"
            else f"http://localhost:8080/setup?token={'a' * 48}")
    _s, text, html = sl.render(kind, link)
    for part in (text, html):
        assert "You'll also need the setup code" in part.replace("&#x27;", "'")
        assert "—" not in part and "–" not in part


def test_send_never_hands_the_code_to_deliver(box, monkeypatch):
    seen = []
    monkeypatch.setattr(sl, "deliver", lambda *a: seen.append(a) or "relay")
    _o, _d, code = sl.send(box, kind="private", base="")
    assert code and len(seen[0]) == 3
    assert all(code not in str(x) and sl.normalize_code(code) not in str(x) for x in seen[0])


# =============================================================================
# verify, attempts, burn
# =============================================================================

def test_right_code_gives_a_proof_any_spelling(box):
    raw, code = sl.mint_link(box, kind="private", base="", via="email")
    proof = sl.verify_code(box, code.lower().replace("-", " "))
    assert sl.check_proof(box, proof)
    assert proof not in sl._state_path(box, sl.PROOF_FILE).read_text()


def test_code_compare_is_constant_time(box, monkeypatch):
    raw, code = sl.mint_link(box, kind="private", base="", via="email")
    calls = []
    real = sl.hmac.compare_digest
    monkeypatch.setattr(sl.hmac, "compare_digest", lambda a, b: calls.append((a, b)) or real(a, b))
    m = json.loads(sl.meta_path(box).read_text())
    with pytest.raises(sl.SetupLinkError):
        sl.verify_code(box, "AAAA-AAA" if code != "AAAA-AAA" else "BBBB-BBB")
    assert any(m["code_mac"] in pair for pair in calls)


def test_ten_wrong_codes_burn_it_even_for_the_right_one(box):
    raw, code = sl.mint_link(box, kind="private", base="", via="email")
    wrong = "AAAA-AAA" if code != "AAAA-AAA" else "BBBB-BBB"
    for i in range(sl.CODE_MAX_ATTEMPTS - 1):
        with pytest.raises(sl.SetupLinkError) as ei:
            sl.verify_code(box, wrong)
        assert ei.value.code == "wrong_code"
        assert ei.value.extra["attempts_left"] == sl.CODE_MAX_ATTEMPTS - 1 - i
    with pytest.raises(sl.SetupLinkError) as ei:
        sl.verify_code(box, wrong)
    assert ei.value.code == "code_burned" and "sudo neo-setup resend" in ei.value.detail
    with pytest.raises(sl.SetupLinkError) as ei:
        sl.verify_code(box, code)
    assert ei.value.code == "code_burned"
    assert sl.code_state(box) == "burned"


def test_garbage_counts_as_a_wrong_try(box):
    sl.mint_link(box, kind="private", base="", via="email")
    with pytest.raises(sl.SetupLinkError):
        sl.verify_code(box, "not a code")
    assert json.loads(sl._state_path(box, sl.ATTEMPTS_FILE).read_text())["attempts"] == 1


def test_unreadable_attempt_state_fails_closed(box):
    raw, code = sl.mint_link(box, kind="private", base="", via="email")
    sl._state_path(box, sl.ATTEMPTS_FILE).write_text("{nope")
    with pytest.raises(sl.SetupLinkError) as ei:
        sl.verify_code(box, code)
    assert ei.value.code == "state_unreadable"


def test_burn_survives_a_web_resend(cli):
    sl.main(["send", "--kind", "private"])
    m = json.loads(sl.meta_path(cli["tf"]).read_text())
    for _ in range(sl.CODE_MAX_ATTEMPTS - 1):
        with pytest.raises(sl.SetupLinkError):
            sl.verify_code(cli["tf"], "ZZZZ-ZZZ")
    sha = sl.read_token_sha(cli["tf"])
    sl.request_path(cli["tf"]).write_text(json.dumps({"token_sha": sha}))
    assert sl.main(["resend", "--from-request"]) == 0       # keeps the code ...
    m2 = json.loads(sl.meta_path(cli["tf"]).read_text())
    assert m2["code_mac"] == m["code_mac"] and m2["token_sha"] != m["token_sha"]
    with pytest.raises(sl.SetupLinkError) as ei:            # ... and its count
        sl.verify_code(cli["tf"], "ZZZZ-ZZZ")
    assert ei.value.code == "code_burned"


def test_a_burned_link_cannot_be_web_resent_or_given_a_new_code(cli, capsys):
    sl.main(["send", "--kind", "private"])
    for _ in range(sl.CODE_MAX_ATTEMPTS):
        with pytest.raises(sl.SetupLinkError):
            sl.verify_code(cli["tf"], "ZZZZ-ZZZ")
    n = len(cli["mails"])
    sl.request_path(cli["tf"]).write_text(json.dumps({"token_sha": sl.read_token_sha(cli["tf"])}))
    assert sl.main(["resend", "--from-request"]) == 3
    assert sl.main(["code"]) == 3
    assert len(cli["mails"]) == n
    capsys.readouterr()
    assert sl.main(["resend"]) == 0                          # root at the terminal: fresh start
    code = _code_from(capsys.readouterr().out)
    assert sl.code_state(cli["tf"]) == "ok"
    assert sl.check_proof(cli["tf"], sl.verify_code(cli["tf"], code))


# =============================================================================
# proofs
# =============================================================================

def test_proof_dies_with_a_new_code_or_a_new_link(cli, capsys):
    sl.main(["send", "--kind", "private"])
    code = _code_from(capsys.readouterr().out)
    p = sl.verify_code(cli["tf"], code)
    assert sl.check_proof(cli["tf"], p)
    assert sl.main(["code"]) == 0
    new = _code_from(capsys.readouterr().out)
    assert not sl.check_proof(cli["tf"], p)
    with pytest.raises(sl.SetupLinkError):
        sl.verify_code(cli["tf"], code)                      # old code is dead
    p2 = sl.verify_code(cli["tf"], new)
    assert sl.main(["resend"]) == 0
    assert not sl.check_proof(cli["tf"], p2)


def test_proof_is_bound_to_the_token_even_with_the_same_code(cli):
    sl.main(["send", "--kind", "private"])
    tf = cli["tf"]
    # forge: a proof file naming the right code but an old token
    p = "x" * 43
    m = json.loads(sl.meta_path(tf).read_text())
    sl._state_path(tf, sl.PROOF_FILE).write_text(json.dumps({
        "token_sha": "0" * 64, "code_id": m["code_salt"],
        "proof_sha": hashlib.sha256(p.encode()).hexdigest(), "expires_at": 10 ** 11}))
    assert not sl.check_proof(tf, p)
    sl._state_path(tf, sl.PROOF_FILE).write_text(json.dumps({
        "token_sha": m["token_sha"], "code_id": m["code_salt"],
        "proof_sha": hashlib.sha256(p.encode()).hexdigest(), "expires_at": 10 ** 11}))
    assert sl.check_proof(tf, p)
    assert not sl.check_proof(tf, p + "y") and not sl.check_proof(tf, "") and not sl.check_proof(tf, None)
    # ... and to the code: same token, a proof naming another code is dead
    sl._state_path(tf, sl.PROOF_FILE).write_text(json.dumps({
        "token_sha": m["token_sha"], "code_id": "f" * 32,
        "proof_sha": hashlib.sha256(p.encode()).hexdigest(), "expires_at": 10 ** 11}))
    assert not sl.check_proof(tf, p)


def test_a_burn_voids_a_proof_already_issued(box):
    raw, code = sl.mint_link(box, kind="private", base="", via="email")
    p = sl.verify_code(box, code)
    for _ in range(sl.CODE_MAX_ATTEMPTS):
        with pytest.raises(sl.SetupLinkError):
            sl.verify_code(box, "ZZZZ-ZZZ" if code != "ZZZZ-ZZZ" else "YYYY-YYY")
    assert sl._state_path(box, sl.PROOF_FILE).exists()
    assert not sl.check_proof(box, p)


def test_code_cli_wipes_the_old_count_and_proof(cli, capsys):
    sl.main(["send", "--kind", "private"])
    code = _code_from(capsys.readouterr().out)
    sl.verify_code(cli["tf"], code)
    with pytest.raises(sl.SetupLinkError):
        sl.verify_code(cli["tf"], "ZZZZ-ZZZ" if code != "ZZZZ-ZZZ" else "YYYY-YYY")
    assert sl.main(["code"]) == 0
    capsys.readouterr()
    for name in (sl.ATTEMPTS_FILE, sl.PROOF_FILE):
        assert not sl._state_path(cli["tf"], name).exists()


def test_proof_expires(box):
    raw, code = sl.mint_link(box, kind="private", base="", via="email")
    p = sl.verify_code(box, code, now=1000)
    assert sl.check_proof(box, p, now=1000 + sl.PROOF_TTL_SECS - 1)
    assert not sl.check_proof(box, p, now=1000 + sl.PROOF_TTL_SECS)


# =============================================================================
# resend + the code CLI
# =============================================================================

def test_root_resend_prints_a_new_code(cli, capsys):
    sl.main(["send", "--kind", "private"])
    first = _code_from(capsys.readouterr().out)
    assert sl.main(["resend"]) == 0
    out = capsys.readouterr().out
    second = _code_from(out)
    assert out.startswith(f"Check {ADMIN} to finish setup. You'll need this code: ")
    assert sl.normalize_code(second) and second != first
    with pytest.raises(sl.SetupLinkError):
        sl.verify_code(cli["tf"], first)


def test_web_resend_keeps_the_code_and_never_prints_one(cli, capsys):
    sl.main(["send", "--kind", "private"])
    code = _code_from(capsys.readouterr().out)
    sl.request_path(cli["tf"]).write_text(json.dumps({"token_sha": sl.read_token_sha(cli["tf"])}))
    assert sl.main(["resend", "--from-request"]) == 0
    out = capsys.readouterr()
    assert "unchanged" in out.out
    assert not re.search(r"[2-9A-Z]{4}-[2-9A-Z]{3}", out.out + out.err)
    assert sl.check_proof(cli["tf"], sl.verify_code(cli["tf"], code))   # same code, new link


def test_web_resend_of_a_printed_link_needs_root(cli, capsys):
    sl.main(["send", "--kind", "private", "--print"])
    out = capsys.readouterr().out
    raw = out.split("token=")[1].split()[0]
    with pytest.raises(sl.SetupLinkError) as ei:
        sl.request_resend(cli["tf"], raw)
    assert ei.value.code == "needs_root"
    sl.request_path(cli["tf"]).write_text(json.dumps({"token_sha": sl.read_token_sha(cli["tf"])}))
    assert sl.main(["resend", "--from-request"]) == 3
    assert cli["mails"] == []


def test_code_cli_refuses_without_an_emailed_link(cli, capsys):
    assert sl.main(["code"]) == 3                            # nothing open
    sl.main(["send", "--kind", "private", "--print"])
    assert sl.main(["code"]) == 3                            # printed link
    capsys.readouterr()


# =============================================================================
# migration
# =============================================================================

def _pre_code_link(tf):
    raw, _ = sl.mint_link(tf, kind="private", base="", via="email")
    m = json.loads(sl.meta_path(tf).read_text())
    m.pop("code_salt"), m.pop("code_mac")
    sl.meta_path(tf).write_text(json.dumps(m))
    return raw


def test_pre_code_link_fails_closed_with_the_fix(box):
    raw = _pre_code_link(box)
    assert sl.token_state(box, raw) == "ok" and sl.split_required(box) is True
    assert sl.code_state(box) == "missing"
    with pytest.raises(sl.SetupLinkError) as ei:
        sl.verify_code(box, "AAAA-AAA")
    assert ei.value.code == "code_missing" and "sudo neo-setup resend" in ei.value.detail
    with pytest.raises(sl.SetupLinkError):
        sl.request_resend(box, raw)


def test_pre_code_link_in_the_wizard(wiz):
    raw = _pre_code_link(wiz["tf"])
    st = wiz["client"].get("/api/first-run/status", params={"token": raw}).json()
    assert st["setup_code_state"] == "missing" and "defaults" not in st
    r = _complete(wiz, raw)
    assert r.status_code == 403 and r.json()["error"] == "setup_code_missing"
    assert "sudo neo-setup resend" in r.json()["detail"]
    r = wiz["client"].post("/api/first-run/verify-setup-code", json={"token": raw, "code": "AAAA-AAA"})
    assert r.status_code == 403 and r.json()["error"] == "setup_code_missing"


def test_pre_code_link_root_code_cli_rescues_it(cli, capsys):
    raw = _pre_code_link(cli["tf"])
    assert sl.main(["code"]) == 0
    code = _code_from(capsys.readouterr().out)
    assert sl.token_state(cli["tf"], raw) == "ok"
    assert sl.check_proof(cli["tf"], sl.verify_code(cli["tf"], code))


def test_completed_instance_is_untouched(wiz):
    raw, code = _emailed(wiz)
    h = _prove(wiz, raw, code)
    assert _complete(wiz, raw, headers=h).status_code == 200
    for name in (sl.ATTEMPTS_FILE, sl.PROOF_FILE):
        assert not sl._state_path(wiz["tf"], name).exists()
    st = wiz["client"].get("/api/first-run/status", params={"token": raw}).json()
    assert st["open"] is False and "setup_code_required" not in st
    r = wiz["client"].post("/api/first-run/verify-setup-code", json={"token": raw, "code": code})
    assert r.status_code == 403 and r.json()["error"] == "setup_closed"


# =============================================================================
# the wizard: every endpoint past the code step needs the proof
# =============================================================================

@pytest.mark.parametrize("path,body", [
    ("/api/first-run/admin-email", {"admin_email": ADMIN}),
    ("/api/first-run/send-code", {}),
    ("/api/first-run/verify-code", {"code": "123456"}),
    ("/api/first-run/complete", {}),
])
def test_every_endpoint_needs_the_proof(wiz, path, body):
    raw, code = _emailed(wiz)
    for h in (None, {PROOF: "forged"}, {PROOF: ""}):
        r = wiz["client"].post(path, json={"token": raw, **body}, headers=h)
        assert r.status_code == 403 and r.json()["error"] == "setup_code_required", (path, r.text)
    good = _prove(wiz, raw, code)
    r = wiz["client"].post(path, json={"token": raw, **body}, headers=good)
    assert r.json().get("error") != "setup_code_required"


def test_wizard_wrong_code_then_burn(wiz):
    raw, code = _emailed(wiz)
    wrong = "AAAA-AAA" if code != "AAAA-AAA" else "BBBB-BBB"
    for i in range(sl.CODE_MAX_ATTEMPTS - 1):
        r = wiz["client"].post("/api/first-run/verify-setup-code", json={"token": raw, "code": wrong})
        assert r.status_code == 400 and r.json()["error"] == "wrong_code"
        assert "setup_proof" not in r.json()
        pw.ADDR_LIMITER._hits.clear()          # the per-code count, not the per-client one
    r = wiz["client"].post("/api/first-run/verify-setup-code", json={"token": raw, "code": wrong})
    assert r.status_code == 403 and r.json()["error"] == "setup_code_burned"
    pw.ADDR_LIMITER._hits.clear()
    r = wiz["client"].post("/api/first-run/verify-setup-code", json={"token": raw, "code": code})
    assert r.status_code == 403 and r.json()["error"] == "setup_code_burned"
    st = wiz["client"].get("/api/first-run/status", params={"token": raw}).json()
    assert st["setup_code_state"] == "burned" and "defaults" not in st
    r = wiz["client"].post("/api/first-run/resend-link", json={"token": raw})
    assert r.status_code == 409 and r.json()["reason"] == "code_burned"


def test_wizard_code_guesses_are_rate_limited_per_client(wiz, monkeypatch):
    monkeypatch.setattr(pw.ADDR_LIMITER, "limit", 3)
    raw, code = _emailed(wiz)
    for _ in range(3):
        r = wiz["client"].post("/api/first-run/verify-setup-code",
                               json={"token": raw, "code": "AAAA-AAA" if code != "AAAA-AAA" else "BBBB-BBB"})
        assert r.status_code == 400
    r = wiz["client"].post("/api/first-run/verify-setup-code", json={"token": raw, "code": code})
    assert r.status_code == 429 and "setup_proof" not in r.json()


def test_wizard_wrong_token_hides_the_code_question(wiz):
    raw, code = _emailed(wiz)
    r = wiz["client"].post("/api/first-run/verify-setup-code",
                           json={"token": "f" * 48, "code": code})
    assert r.status_code == 403 and r.json()["error"] == "bad_setup_token"
    assert not sl._state_path(wiz["tf"], sl.PROOF_FILE).exists()
    st = wiz["client"].get("/api/first-run/status", params={"token": "f" * 48}).json()
    assert st == {"open": True, "token_valid": False}


def test_wizard_web_resend_keeps_the_code(wiz):
    raw, code = _emailed(wiz)
    r = wiz["client"].post("/api/first-run/resend-link", json={"token": raw})
    assert r.status_code == 200, r.text
    m = json.loads(sl.meta_path(wiz["tf"]).read_text())
    raw2, _ = sl.mint_link(wiz["tf"], kind="private", base="", via="email", keep_code=True)
    assert json.loads(sl.meta_path(wiz["tf"]).read_text())["code_mac"] == m["code_mac"]
    _prove(wiz, raw2, code)


def test_printed_link_keeps_the_emailed_code_and_needs_no_setup_code(wiz):
    raw, code = sl.mint_link(wiz["tf"], kind="private", base="", via="terminal")
    st = wiz["client"].get("/api/first-run/status", params={"token": raw}).json()
    assert "setup_code_required" not in st and st["email_code_required"] is True
    r = wiz["client"].post("/api/first-run/verify-setup-code", json={"token": raw, "code": "AAAA-AAA"})
    assert r.status_code == 409
    r = _complete(wiz, raw)
    assert r.status_code == 403 and r.json()["error"] == "email_not_verified"


def test_wizard_never_logs_the_code_or_proof(wiz, caplog):
    caplog.set_level(logging.DEBUG)
    raw, code = _emailed(wiz)
    h = _prove(wiz, raw, code)
    assert _complete(wiz, raw, headers=h).status_code == 200
    for s in (code, sl.normalize_code(code), h[PROOF]):
        assert s not in caplog.text


def test_status_with_proof_is_full(wiz):
    raw, code = _emailed(wiz)
    h = _prove(wiz, raw, code)
    st = wiz["client"].get("/api/first-run/status", params={"token": raw}, headers=h).json()
    assert st["setup_code_verified"] is True and st.get("admin_email_pinned") is True
    assert PASSWORD not in json.dumps(st)


# =============================================================================
# `neo-setup link` says what the code step will really do (install-gaps)
# =============================================================================

@pytest.mark.parametrize("how,env,console,says,never", [
    ("smtp", "prod", False, "sent to the admin email", "show-code"),
    ("relay", "staging", False, "sent to the admin email", "show-code"),
    ("smtp", "staging", False, "holds all outbound mail", "sent to the admin email"),
    (None, "prod", True, "sudo neo-setup show-code", "sent to the admin email"),
    (None, "prod", False, "cannot send email", "sent to the admin email"),
])
def test_printed_link_note_matches_the_mail_this_server_has(monkeypatch, how, env, console, says, never):
    from neo.core import setup_code
    monkeypatch.setattr(sl, "method", lambda: how)
    monkeypatch.setattr(setup_code, "required", lambda: True)
    monkeypatch.setattr(setup_code, "console_allowed", lambda: console)
    monkeypatch.setenv("VULCAN_ENV", env)
    note = sl.printed_link_note()
    assert says in note and never not in note


def test_link_cli_promises_no_email_without_mail(cli, capsys, monkeypatch):
    from neo.core import setup_code
    monkeypatch.setattr(sl, "method", lambda: None)
    monkeypatch.setattr(setup_code, "required", lambda: True)
    monkeypatch.setattr(setup_code, "console_allowed", lambda: True)
    sl.main(["send", "--kind", "private", "--print"])
    capsys.readouterr()
    assert sl.main(["link"]) == 0
    out = capsys.readouterr().out
    assert "show-code" in out and "sent to the admin email" not in out
