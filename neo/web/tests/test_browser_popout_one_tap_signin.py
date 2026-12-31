"""The pop-out sign-in window gets the pane's one-tap sign-in + code.

Avery: signing in to Entra from a connect card's
popped-out window meant opening the key list for the username, opening it
AGAIN for the password, and then typing the authenticator code by hand --
that window (neo/web/static/browser_session.js) only knew Fill/Copy, while the
right pane already ran the whole sign-in over the SAME socket protocol
(vault_signin -> otp_wanted -> vault_otp, neo/web/vault_signin.py). Microsoft
entries also didn't match login.microsoftonline.com because the page matched
on the bare registrable domain instead of the pane's site families.

These run the page's real helper code in node with stubbed DOM/network.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_JS = (Path(__file__).resolve().parents[3] / "neo" / "web" / "static" / "browser_session.js").read_text()
_HTML = (Path(__file__).resolve().parents[1] / "templates" / "browser_session.html").read_text()

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _between(start: str, end: str) -> str:
    i = _JS.index(start)
    j = _JS.index(end, i)
    return _JS[i:j]


def _helpers() -> str:
    # registrable/hostOf + the FAMILIES helpers, then the one-tap flow.
    return (_between("  function registrable(host)", "  function matchesForHost(host)")
            + _between("  var signinEntry = null;", "  // --- back / forward"))


def _run(script: str) -> dict:
    harness = """
var sent = [], notes = [], panel = {open: false, note: ''}, store = {};
var localStorage = {getItem: function (k) { return store[k] || null; }, setItem: function (k, v) { store[k] = v; }};
var ws = {readyState: 1};
function send(o) { sent.push(o); }
function setNote(t) { notes.push(t); }
function setVaultNote(t) { panel.note = t; }
function flash(t) { notes.push(t); }
function openVaultPanel() { panel.open = true; }
function closeVaultPanel() { panel.open = false; }
var currentHost = 'login.microsoftonline.com', bannerDismissedFor = null, vaultEntries = [];
var REVEAL = {}, OTP = {};
function revealEntry(id) { return Promise.resolve(REVEAL[id]); }
function fetch(url) {
  var id = decodeURIComponent(url.split('/')[3]);
  return Promise.resolve({json: function () { return Promise.resolve(OTP[id] ? {ok: true, code: OTP[id], expires_in: 20} : {ok: false, error: 'no_totp'}); }});
}
""" + _helpers() + script + """
setTimeout(function () { console.log(JSON.stringify({sent: sent, notes: notes, panel: panel, out: typeof OUT === 'undefined' ? null : OUT})); }, 20);
"""
    p = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout.strip().splitlines()[-1])


ADM = {"id": "68", "kind": "login", "url": "https://admin.microsoft.com", "label": "Microsoft admin",
       "username": "adm@example.com", "has_password": True, "has_totp": True}


def test_microsoft_hosts_are_one_family():
    r = _run("""var OUT = [familyOf('login.microsoftonline.com'), familyOf('admin.microsoft.com'),
      familyOf('portal.azure.com'), familyOf('accounts.google.com')];""")
    assert r["out"] == ["microsoft", "microsoft", "microsoft", "google.com"]


def test_one_tap_sends_vault_signin_with_both_halves():
    r = _run("""REVEAL['68'] = {username: 'adm@example.com', password: 'pw'};
      signInEntry(%s);""" % json.dumps(ADM))
    assert r["sent"] == [{"t": "vault_signin", "username": "adm@example.com", "password": "pw"}]


def test_otp_wanted_answers_with_the_signin_entrys_code():
    r = _run("""REVEAL['68'] = {username: 'adm@example.com', password: 'pw'}; OTP['68'] = '123456';
      signInEntry(%s); setTimeout(onOtpWanted, 5);""" % json.dumps(ADM))
    assert r["sent"][-1] == {"t": "vault_otp", "code": "123456"}


def test_otp_wanted_with_several_authenticators_asks_which():
    a = dict(ADM, id="1"); b = dict(ADM, id="2", url="https://portal.azure.com")
    r = _run("vaultEntries = %s; onOtpWanted();" % json.dumps([a, b]))
    assert r["panel"]["open"] is True and r["sent"] == []


def test_otp_wanted_with_no_authenticator_releases_the_server():
    r = _run("onOtpWanted();")
    assert r["sent"] == [{"t": "vault_otp", "code": ""}]


def test_code_button_types_code_when_no_signin_is_waiting():
    r = _run("OTP['68'] = '654321'; sendCode(%s);" % json.dumps(ADM))
    assert r["sent"] == [{"t": "txt", "v": "654321"}]


def test_label_usernames_are_code_only():
    r = _run("""var OUT = [totpOnly({has_totp: true, username: 'Example admin'}),
      canSignIn({username: 'Example admin'}), canSignIn({username: 'a@b.com'})];""")
    assert r["out"] == [True, False, True]


def test_socket_messages_are_wired():
    assert re.search(r'msg\.t === "otp_wanted"\)\s*\{\s*onOtpWanted\(\)', _JS)
    assert 'msg.t === "signin_result"' in _JS
    assert "browser_session.js?v=14" in _HTML
