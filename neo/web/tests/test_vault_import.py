"""Bitwarden export -> vault import.

Covers the parser (JSON, CSV, encrypted refusal, TOTP, cards), the merge
(re-import is idempotent, a changed password updates in place, nothing is
deleted), OWNER ISOLATION (an import never matches, updates or reveals
another owner's entry), and the /vault/import route (session + CSRF, guest
refusal, size cap, and no secret value in the response HTML or the logs).

Hermetic: every test runs on a throwaway creds dir (key + flag + store
under tmp_path). All "secrets" below are fake sentinels.
"""
from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("cryptography")

from neo.core import vault  # noqa: E402
from neo.core import vault_import as vi  # noqa: E402

ALEX = "alex@example.com"     # primary user (connections.is_primary default)
OTHER = "other@example.com"

PW1 = "pw-SENTINEL-one-7f3a"
PW2 = "pw-SENTINEL-two-91bc"
CARD = "4111111111111111"
CVV = "987"
SEED = "JBSWY3DPEHPK3PXP"


def _export(items, folders=None, **top):
    return json.dumps({"encrypted": False, "folders": folders or [],
                       "items": items, **top}).encode()


def _login(id_, name, user, pw, uris=(), totp=None, folder=None):
    return {"id": id_, "type": 1, "name": name, "folderId": folder,
            "notes": None,
            "login": {"username": user, "password": pw, "totp": totp,
                      "uris": [{"match": None, "uri": u} for u in uris]}}


SAMPLE = _export(
    [
        _login("bw-1", "GitHub", "alex", PW1,
               uris=["https://github.com/login?x=1", "https://gist.github.com"],
               totp=f"otpauth://totp/GitHub:alex?secret={SEED}&issuer=GitHub",
               folder="f1"),
        _login("bw-2", "Bank", "alex@example.com", PW2, uris=["portal.example.com"]),
        {"id": "bw-3", "type": 3, "name": "Amex",
         "card": {"cardholderName": "Alex A", "brand": "Amex", "number": CARD,
                  "expMonth": "4", "expYear": "2029", "code": CVV}},
        {"id": "bw-4", "type": 2, "name": "Wifi", "notes": "note-SENTINEL",
         "secureNote": {"type": 0}},
        {"id": "bw-5", "type": 4, "name": "Me", "identity": {}},
        {"id": "bw-6", "type": 5, "name": "Key", "sshKey": {}},
        _login("bw-7", "Empty", "", "", uris=[]),
    ],
    folders=[{"id": "f1", "name": "Work"}],
)


@pytest.fixture
def creds(monkeypatch, tmp_path):
    from cryptography.fernet import Fernet
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    (d / "vault_master.key").write_bytes(Fernet.generate_key())
    (d / "vault_enabled.flag").write_text("")
    return d


def _store():
    return vault._load_store()


# ---------------------------------------------------------------- parser


def test_parse_json_logins_cards_notes_and_skips():
    r = vi.parse_export(SAMPLE)
    kinds = [i.kind for i in r.items]
    assert kinds == ["login", "login", "card", "note"]
    gh = r.items[0]
    assert gh.username == "alex" and gh.password == PW1
    assert gh.totp_secret == SEED            # otpauth:// -> bare seed
    assert gh.origins == ["https://github.com", "https://gist.github.com"]
    assert gh.folder == "Work"
    assert r.items[1].origins == ["https://portal.example.com"]
    card = r.items[2]
    assert (card.card_number, card.cvv, card.exp_month, card.exp_year,
            card.cardholder) == (CARD, CVV, "4", "2029", "Alex A")
    assert r.skipped["identity (no vault type for it)"] == 1
    assert r.skipped["SSH key (no vault type for it)"] == 1
    assert r.skipped["login with no username or password"] == 1


def test_encrypted_json_is_refused():
    blob = json.dumps({"encrypted": True, "passwordProtected": True,
                       "data": "2.xxx"}).encode()
    with pytest.raises(vi.ImportRejected) as e:
        vi.parse_export(blob)
    assert "encrypted" in str(e.value).lower()
    blob2 = json.dumps({"encrypted": True, "encKeyValidation_DO_NOT_EDIT": "2.x",
                        "data": "2.y"}).encode()
    with pytest.raises(vi.ImportRejected):
        vi.parse_export(blob2)


def test_not_bitwarden_is_refused():
    for blob in (b"", b"hello,world\n1,2\n", b"[1,2]", b"\xff\xfe\x00"):
        with pytest.raises(vi.ImportRejected):
            vi.parse_export(blob)


def test_parse_csv():
    text = (
        "folder,favorite,type,name,notes,fields,reprompt,login_uri,"
        "login_username,login_password,login_totp\n"
        f'Work,1,login,GitHub,,,0,"https://github.com,https://gist.github.com",alex,{PW1},{SEED}\n'
        ",,note,Wifi,note-SENTINEL,,0,,,,\n"
        ",,login,Nothing,,,0,https://x.example,,,\n"
    )
    r = vi.parse_export(("﻿" + text).encode())   # BOM tolerated
    assert [i.kind for i in r.items] == ["login", "note"]
    gh = r.items[0]
    assert gh.password == PW1 and gh.totp_secret == SEED and gh.folder == "Work"
    assert gh.origins == ["https://github.com", "https://gist.github.com"]
    assert r.skipped["login with no username or password"] == 1


@pytest.mark.parametrize("raw,seed,warn", [
    ("jbsw y3dp ehpk 3pxp", SEED, None),
    (f"otpauth://totp/x?secret={SEED}&algorithm=SHA256", SEED, True),
    ("steam://ABCDEF", "", True),
    ("not base32 !!", "", True),
    ("", "", None),
])
def test_parse_totp(raw, seed, warn):
    s, w = vi.parse_totp(raw)
    assert s == seed
    assert bool(w) == bool(warn)


# ---------------------------------------------------------------- merge


def test_import_twice_is_idempotent(creds):
    r1 = vi.import_export(SAMPLE, ALEX, owner_is_primary=True)
    assert r1.counts() == {"added": 4, "updated": 0, "unchanged": 0, "skipped": 3}
    n = len(_store())
    r2 = vi.import_export(SAMPLE, ALEX, owner_is_primary=True)
    assert r2.counts() == {"added": 0, "updated": 0, "unchanged": 4, "skipped": 3}
    assert len(_store()) == n
    gh = next(e for e in _store() if e["label"] == "GitHub")
    assert gh["owner"] == ALEX and gh["password"] == PW1
    assert gh["totp_secret"] == SEED
    assert gh["url"] == "https://github.com"
    assert gh["urls"] == ["https://gist.github.com"]
    assert gh["import_source"] == "bitwarden" and gh["import_ref"] == "bw-1"


def test_csv_reimport_is_idempotent(creds):
    text = (
        "folder,favorite,type,name,notes,fields,reprompt,login_uri,"
        "login_username,login_password,login_totp\n"
        f",,login,GitHub,,,0,https://github.com,alex,{PW1},\n"
    ).encode()
    assert vi.import_export(text, ALEX).counts()["added"] == 1
    assert vi.import_export(text, ALEX).counts()["unchanged"] == 1
    assert len(_store()) == 1


def test_changed_password_updates_in_place(creds):
    vi.import_export(SAMPLE, ALEX)
    changed = SAMPLE.replace(PW1.encode(), b"pw-SENTINEL-new-0000")
    r = vi.import_export(changed, ALEX)
    assert [x["label"] for x in r.updated] == ["GitHub"]
    gh = [e for e in _store() if e["label"] == "GitHub"]
    assert len(gh) == 1 and gh[0]["password"] == "pw-SENTINEL-new-0000"


def test_matches_hand_entered_login_by_site_and_username(creds):
    vault.add_entry("gh (manual)", "login", url="https://github.com/login",
                    username="ALEX", password="old", owner=ALEX)
    r = vi.import_export(SAMPLE, ALEX)
    assert "GitHub" in [x["label"] for x in r.updated]
    gh = [e for e in _store() if e.get("username", "").lower() == "alex"]
    assert len(gh) == 1 and gh[0]["password"] == PW1
    assert gh[0]["label"] == "gh (manual)"      # label is the human's, kept


def test_blank_export_value_never_wipes_stored_one(creds):
    vault.add_entry("Bank", "login", url="https://portal.example.com",
                    username="alex@example.com", password="kept", owner=ALEX)
    blob = _export([_login("z", "Bank", "alex@example.com", "",
                           uris=["https://portal.example.com"], totp=SEED)])
    vi.import_export(blob, ALEX)
    bank = [e for e in _store() if e["label"] == "Bank"]
    assert len(bank) == 1 and bank[0]["password"] == "kept"
    assert bank[0]["totp_secret"] == SEED


def test_never_deletes(creds):
    vault.add_entry("Only here", "login", url="https://only.example",
                    username="u", password="p", owner=ALEX)
    vi.import_export(SAMPLE, ALEX)
    assert any(e["label"] == "Only here" for e in _store())


def test_owner_isolation(creds):
    """Another owner's identical login is neither matched nor modified, and
    a legacy unowned entry is not a candidate for a non-primary importer."""
    vault.add_entry("GitHub", "login", url="https://github.com",
                    username="alex", password="others-secret", owner=OTHER)
    vault.add_entry("Legacy", "login", url="https://portal.example.com",
                    username="alex@example.com", password="legacy-secret")
    before = {e["id"]: dict(e) for e in _store()}
    r = vi.import_export(SAMPLE, ALEX, owner_is_primary=False)
    assert r.counts()["added"] == 4 and r.counts()["updated"] == 0
    after = {e["id"]: e for e in _store()}
    for eid, e in before.items():
        assert after[eid] == e, f"another owner's entry {eid} was modified"
    assert all(e["owner"] == ALEX for eid, e in after.items() if eid not in before)
    # And a reimport by OTHER only ever touches OTHER's entries.
    vi.import_export(SAMPLE, OTHER)
    mine = [e for e in _store() if e["owner"] == ALEX]
    assert {e["password"] for e in mine if e["kind"] == "login"} == {PW1, PW2}


def test_import_requires_owner(creds):
    with pytest.raises(vault.VaultError):
        vi.import_export(SAMPLE, "")


# ---------------------------------------------------------------- route


pytest.importorskip("authlib")


class _FakeOAuthClient:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path, creds):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "vault-import.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    from fastapi.testclient import TestClient
    return TestClient(app, base_url="https://testserver")


def _signin(client, app, email=ALEX):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _csrf(client):
    page = client.get("/vault")
    assert page.status_code == 200, page.text
    assert 'action="/vault/import"' in page.text
    m = re.search(r'action="/vault/import".*?name="csrf_token" value="([^"]+)"',
                  page.text, re.S)
    return m.group(1)


def _post(client, token, blob=SAMPLE, name="bitwarden_export.json"):
    data = {"csrf_token": token} if token is not None else {}
    return client.post("/vault/import", data=data,
                       files={"export_file": (name, blob, "application/json")},
                       follow_redirects=False)


def test_route_requires_session(client):
    r = _post(client, "anything")
    assert r.status_code == 302 and r.headers["location"] == "/login"
    assert _store() == []


def test_route_requires_csrf(client, app):
    _signin(client, app)
    _csrf(client)
    assert _post(client, "wrong").status_code == 403
    assert _post(client, None).status_code == 403
    assert _store() == []


def test_route_imports_and_leaks_no_secret(client, app, caplog):
    caplog.set_level(logging.DEBUG)
    _signin(client, app)
    token = _csrf(client)
    r = _post(client, token)
    assert r.status_code == 200, r.text
    assert "Added 4" in r.text and "Skipped 3" in r.text
    assert "GitHub" in r.text and "alex@example.com" in r.text
    assert "ending 1111" in r.text
    for secret in (PW1, PW2, CARD, CVV, SEED, "note-SENTINEL"):
        if secret == CVV:
            assert f">{CVV}<" not in r.text
            continue
        assert secret not in r.text, f"secret leaked into the response: {secret}"
        assert secret not in caplog.text, f"secret leaked into the logs: {secret}"
    assert all(e["owner"] == ALEX for e in _store())
    # Same file again: no duplicates.
    r2 = _post(client, token)
    assert "Added 0" in r2.text and "Unchanged 4" in r2.text
    assert len(_store()) == 4


def test_route_encrypted_export_message(client, app):
    _signin(client, app)
    token = _csrf(client)
    r = _post(client, token, blob=json.dumps({"encrypted": True, "data": "x"}).encode())
    assert r.status_code == 400
    assert "encrypted Bitwarden export" in r.text
    assert _store() == []


def test_route_size_cap(client, app, monkeypatch):
    from neo.web.routes import vault as vr
    _signin(client, app)
    token = _csrf(client)
    big = b"{" + b" " * (vr.IMPORT_MAX_BYTES + vr._IMPORT_BODY_SLACK) + b"}"
    r = _post(client, token, blob=big)
    assert r.status_code == 413
    assert _store() == []


def test_route_member_imports_into_own_entries_only(client, app):
    vault.add_entry("GitHub", "login", url="https://github.com",
                    username="alex", password="alex-own", owner=ALEX)
    _signin(client, app, OTHER)
    token = _csrf(client)
    assert _post(client, token).status_code == 200
    alex = [e for e in _store() if e["owner"] == ALEX]
    assert len(alex) == 1 and alex[0]["password"] == "alex-own"
    assert len([e for e in _store() if e["owner"] == OTHER]) == 4


def test_upload_never_spools_to_disk():
    from neo.web.routes import vault as vr
    assert vr._InMemoryMultiPart.spool_max_size > (
        vr.IMPORT_MAX_BYTES + vr._IMPORT_BODY_SLACK)


# ------------------------------------------------------------- LastPass
# Synthetic LastPass CSV export (Advanced Options > Export). Every value is a
# fake sentinel.

import csv as _csv  # noqa: E402
import io as _io  # noqa: E402

LP_PW1 = "lp-SENTINEL-pw-a1"
LP_PW2 = "lp-SENTINEL-pw-b2"
LP_CARD = "5555444433331111"
LP_CVV = "321"
LP_HEADER = ["url", "username", "password", "totp", "extra", "name", "grouping", "fav"]


def _lp(rows) -> bytes:
    buf = _io.StringIO()
    w = _csv.writer(buf, lineterminator="\r\n")
    w.writerow(LP_HEADER)
    for r in rows:
        w.writerow([r.get(k, "") for k in LP_HEADER])
    return buf.getvalue().encode()


LP_SAMPLE = _lp([
    {"url": "https://accounts.acme.example/login", "username": "alex",
     "password": LP_PW1, "totp": SEED, "extra": "lp-note-SENTINEL",
     "name": "Acme &amp; Co", "grouping": "Work\\Ops", "fav": "1"},
    {"url": "https://shop.example.com", "username": "alex@example.com",
     "password": LP_PW2, "name": "Shop", "grouping": ""},
    {"url": "http://sn", "extra": "wifi-SENTINEL\nsecond line",
     "name": "Wifi", "grouping": "Home"},
    {"url": "http://sn",
     "extra": ("NoteType:Credit Card\nLanguage:en-US\nName on Card:Alex A\n"
               "Type:Mastercard\nNumber:" + LP_CARD + "\nSecurity Code:" + LP_CVV +
               "\nStart Date:,\nExpiration Date:March,2030\nNotes:"),
     "name": "Mastercard", "grouping": ""},
    {"url": "http://sn", "extra": "", "name": "Blank note"},
    {"url": "https://nothing.example", "name": "No creds"},
])


def test_lastpass_parse_logins_notes_cards():
    res = vi.parse_export(LP_SAMPLE)
    assert res.source == "lastpass"
    by = {i.label: i for i in res.items}
    assert set(by) == {"Acme & Co", "Shop", "Wifi", "Mastercard"}
    acme = by["Acme & Co"]
    assert acme.kind == "login" and acme.username == "alex"
    assert acme.password == LP_PW1 and acme.totp_secret == SEED
    assert acme.origins == ["https://accounts.acme.example"]
    assert acme.folder == "Work\\Ops" and acme.note == "lp-note-SENTINEL"
    assert by["Shop"].note == ""
    wifi = by["Wifi"]
    assert wifi.kind == "note" and wifi.note == "wifi-SENTINEL\nsecond line"
    assert wifi.folder == "Home"
    mc = by["Mastercard"]
    assert mc.kind == "card" and mc.card_number == LP_CARD and mc.cvv == LP_CVV
    assert (mc.exp_month, mc.exp_year, mc.cardholder, mc.brand) == ("3", "2030", "Alex A", "Mastercard")
    assert res.skipped == {"empty secure note": 1, "login with no username or password": 1}


def test_lastpass_password_is_never_unescaped():
    # LastPass escapes "&" in names; a password containing "&amp;" is literal.
    res = vi.parse_export(_lp([{"url": "https://a.example", "username": "u",
                                "password": "x&amp;y", "name": "A&amp;B"}]))
    assert res.items[0].label == "A&B" and res.items[0].password == "x&amp;y"


def test_format_picker_and_detection():
    assert vi.parse_export(LP_SAMPLE, "lastpass").source == "lastpass"
    assert vi.parse_export(SAMPLE, "auto").source == "bitwarden"
    assert vi.parse_export(SAMPLE, "bitwarden").source == "bitwarden"
    with pytest.raises(vi.ImportRejected) as e:
        vi.parse_export(SAMPLE, "lastpass")          # Bitwarden JSON picked as LastPass
    assert str(e.value) == vi.NOT_LASTPASS_MSG
    with pytest.raises(vi.ImportRejected) as e:
        vi.parse_export(LP_SAMPLE, "bitwarden")      # LastPass CSV picked as Bitwarden
    assert str(e.value) == vi.NOT_BITWARDEN_MSG
    with pytest.raises(vi.ImportRejected) as e:
        vi.parse_export(b"a,b,c\n1,2,3\n", "auto")
    assert str(e.value) == vi.NOT_AN_EXPORT_MSG
    with pytest.raises(vi.ImportRejected):
        vi.parse_export(LP_SAMPLE, "1password")


def test_lastpass_import_twice_is_idempotent_and_keeps_login_notes(creds):
    r1 = vi.import_export(LP_SAMPLE, ALEX, owner_is_primary=True)
    assert r1.counts() == {"added": 4, "updated": 0, "unchanged": 0, "skipped": 2}
    store = _store()
    acme = next(e for e in store if e["label"] == "Acme & Co")
    assert acme["note"] == "lp-note-SENTINEL" and acme["password"] == LP_PW1
    assert acme["import_source"] == "lastpass" and acme["folder"] == "Work\\Ops"
    assert vault._redact(acme)["has_note"] is True
    r2 = vi.import_export(LP_SAMPLE, ALEX, owner_is_primary=True)
    assert r2.counts() == {"added": 0, "updated": 0, "unchanged": 4, "skipped": 2}
    assert len(_store()) == 4


def test_lastpass_changed_password_updates_in_place(creds):
    vi.import_export(LP_SAMPLE, ALEX, owner_is_primary=True)
    changed = LP_SAMPLE.replace(LP_PW1.encode(), b"lp-SENTINEL-pw-NEW")
    r = vi.import_export(changed, ALEX, owner_is_primary=True)
    assert r.counts()["updated"] == 1 and len(_store()) == 4
    acme = next(e for e in _store() if e["label"] == "Acme & Co")
    assert acme["password"] == "lp-SENTINEL-pw-NEW"
    assert acme["note"] == "lp-note-SENTINEL"


def test_lastpass_merges_with_the_same_login_from_bitwarden(creds):
    # Moving from Bitwarden to LastPass (or back) must not duplicate a login.
    vi.import_export(_export([_login("bw-9", "Shop", "alex@example.com", "old-pw",
                                     uris=["https://shop.example.com"])]),
                     ALEX, owner_is_primary=True)
    vi.import_export(LP_SAMPLE, ALEX, owner_is_primary=True)
    shops = [e for e in _store() if e.get("username") == "alex@example.com"]
    assert len(shops) == 1 and shops[0]["password"] == LP_PW2


def test_lastpass_owner_isolation(creds):
    vault.add_entry("Shop", "login", url="https://shop.example.com",
                    username="alex@example.com", password="alex-own", owner=ALEX)
    vi.import_export(LP_SAMPLE, OTHER)
    alex = [e for e in _store() if e["owner"] == ALEX]
    assert len(alex) == 1 and alex[0]["password"] == "alex-own"
    assert len([e for e in _store() if e["owner"] == OTHER]) == 4


def test_route_lastpass_upload_with_picker_leaks_no_secret(client, app, caplog):
    caplog.set_level(logging.DEBUG)
    _signin(client, app)
    page = client.get("/vault").text
    assert 'name="format"' in page and 'value="lastpass"' in page
    token = _csrf(client)
    r = client.post("/vault/import", data={"csrf_token": token, "format": "lastpass"},
                    files={"export_file": ("lastpass_export.csv", LP_SAMPLE, "text/csv")},
                    follow_redirects=False)
    assert r.status_code == 200, r.text
    assert "Added 4" in r.text and "Skipped 2" in r.text
    assert "ending 1111" in r.text
    for secret in (LP_PW1, LP_PW2, LP_CARD, SEED, "lp-note-SENTINEL", "wifi-SENTINEL"):
        assert secret not in r.text, f"secret leaked into the response: {secret}"
        assert secret not in caplog.text, f"secret leaked into the logs: {secret}"
    assert f">{LP_CVV}<" not in r.text
    # Auto-detect (no picker field) takes the same file.
    r2 = client.post("/vault/import", data={"csrf_token": token},
                     files={"export_file": ("lastpass_export.csv", LP_SAMPLE, "text/csv")},
                     follow_redirects=False)
    assert "Unchanged 4" in r2.text
    # Wrong pick is refused with the LastPass message and writes nothing new.
    r3 = client.post("/vault/import", data={"csrf_token": token, "format": "lastpass"},
                     files={"export_file": ("bw.json", SAMPLE, "application/json")},
                     follow_redirects=False)
    assert r3.status_code == 400 and "LastPass export" in r3.text
    assert len(_store()) == 4
