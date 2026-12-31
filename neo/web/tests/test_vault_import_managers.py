"""Every leading password manager -> vault import (lane pwimport).

One synthetic fixture per format, an auto-detect table (each fixture lands on
exactly its parser), per-vendor refusal of encrypted exports, otpauth
extraction, idempotent re-import, owner isolation, and the /vault/import
route (format override, no secret in the response HTML or the logs).

Hermetic: a throwaway creds dir per test. Every "secret" is a fake sentinel.
"""
from __future__ import annotations

import io
import json
import logging
import re
import sys
import zipfile
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("cryptography")

from neo.core import vault  # noqa: E402
from neo.core import vault_import as vi  # noqa: E402

ALEX = "alex@example.com"
OTHER = "other@example.com"

PW = "pw-SENTINEL-mgr-5d2e"
PW2 = "pw-SENTINEL-mgr-b7c1"
SEED = "JBSWY3DPEHPK3PXP"
OTP = f"otpauth://totp/Example:alex?secret={SEED}&issuer=Example"
NOTE = "note-SENTINEL-mgr"


def _zip(members: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in members.items():
            z.writestr(name, body)
    return buf.getvalue()


# ---------------------------------------------------------------- fixtures
#
# Each fixture: (filename, bytes). Every one holds a GitHub login for "alex"
# with PW and the SEED authenticator where the format can carry one, plus a
# second login (bank, PW2), plus at least one non-login row to skip.

APPLE = ("Passwords.csv", (
    "Title,URL,Username,Password,Notes,OTPAuth\n"
    f"github.com (alex),https://github.com/login,alex,{PW},,{OTP}\n"
    f"portal.example.com,https://portal.example.com/,alex@example.com,{PW2},,\n"
    "empty.example,https://empty.example/,,,,\n"
).encode())

CHROME = ("Chrome Passwords.csv", (
    "name,url,username,password,note\n"
    f"github.com,https://github.com/session,alex,{PW},\n"
    f"portal.example.com,https://portal.example.com/login,alex@example.com,{PW2},\n"
    "android,android://xyz@com.example/,,,\n"
).encode())

EDGE = ("Microsoft Edge Passwords.csv", (     # older Chromium: no note column
    "name,url,username,password\n"
    f"github.com,https://github.com/,alex,{PW}\n"
).encode())

ONEP_CSV = ("1PasswordExport.csv", (
    "Title,Url,Username,Password,OTPAuth,Favorite,Archived,Tags,Notes\n"
    f"GitHub,https://github.com,alex,{PW},{OTP},false,false,,\n"
    f"Bank,https://portal.example.com,alex@example.com,{PW2},,false,false,,\n"
    f"Wifi,,,,,false,false,,{NOTE}\n"
).encode())


def _onep_item(uuid, cat, title, url="", user="", pw="", totp="", notes="",
               state="active"):
    fields = []
    if user:
        fields.append({"value": user, "name": "username", "fieldType": "T",
                       "designation": "username"})
    if pw:
        fields.append({"value": pw, "name": "password", "fieldType": "P",
                       "designation": "password"})
    sections = []
    if totp:
        sections.append({"title": "", "name": "add more", "fields": [
            {"title": "one-time password", "id": "TOTP_abc",
             "value": {"totp": totp}}]})
    return {"uuid": uuid, "favIndex": 0, "createdAt": 1, "updatedAt": 1,
            "state": state, "categoryUuid": cat,
            "details": {"loginFields": fields, "notesPlain": notes,
                        "sections": sections, "passwordHistory": []},
            "overview": {"title": title, "url": url,
                         "urls": [{"label": "", "url": url}] if url else [],
                         "tags": []}}


ONEP_DATA = {"accounts": [{"attrs": {"accountName": "Alex"}, "vaults": [{
    "attrs": {"uuid": "v1", "name": "Personal"},
    "items": [
        _onep_item("op-1", "001", "GitHub", "https://github.com", "alex", PW, OTP),
        _onep_item("op-2", "001", "Bank", "https://portal.example.com",
                   "alex@example.com", PW2),
        _onep_item("op-3", "003", "Wifi", notes=NOTE),
        _onep_item("op-4", "002", "Visa"),
        _onep_item("op-5", "001", "Old", "https://old.example", "o", "x",
                   state="archived"),
    ]}]}]}
ONEP_1PUX = ("1PasswordExport-ABC.1pux", _zip({
    "export.attributes": json.dumps({"version": 3}),
    "export.data": json.dumps(ONEP_DATA)}))

FIREFOX = ("logins.csv", (
    '"url","username","password","httpRealm","formActionOrigin","guid",'
    '"timeCreated","timeLastUsed","timePasswordChanged"\n'
    f'"https://github.com","alex","{PW}",,"https://github.com","{{ff-1}}",'
    '"1","1","1"\n'
    f'"https://portal.example.com","alex@example.com","{PW2}",,"",'
    '"{ff-2}","1","1","1"\n'
    '"chrome://FirefoxAccounts","alex@example.com","x",'
    '"Firefox Accounts credentials",,"{ff-3}","1","1","1"\n'
).encode())

_DASH_CRED = (
    "username,username2,username3,title,password,note,url,category,otpSecret\n"
    f"alex,,,GitHub,{PW},,https://github.com,Dev,{SEED}\n"
    f",alex@example.com,,Bank,{PW2},,https://portal.example.com,,\n"
)
DASHLANE_CSV = ("credentials.csv", _DASH_CRED.encode())
DASHLANE_ZIP = ("dashlane-export.zip", _zip({
    "credentials.csv": _DASH_CRED,
    "securenotes.csv": f"title,note,category\nWifi,{NOTE},\n",
    "payments.csv": "type,account_name,cc_number\npayment_card,Visa,4111111111111111\n",
    "ids.csv": "type,number,name\npassport,X1,Alex\n",
}))

KEEPER_CSV = ("keeper.csv", (                 # Keeper writes NO header row
    f"Work,GitHub,alex,{PW},https://github.com,,,TFC:Keeper,{OTP}\n"
    f",Bank,alex@example.com,{PW2},https://portal.example.com,,,\n"
).encode())
KEEPER_CSV_HEADED = ("export.csv", (
    "Folder,Title,Login,Password,Website Address,Notes,Shared Folder,TFC:Keeper\n"
    f"Work,GitHub,alex,{PW},https://github.com,,,{OTP}\n"
).encode())

KEEPER_JSON = ("keeper.json", json.dumps({"shared_folders": [], "records": [
    {"uid": "kp-1", "title": "GitHub", "login": "alex", "password": PW,
     "login_url": "https://github.com", "notes": "", "$type": "login",
     "custom_fields": {"$oneTimeCode::1": [OTP]}, "folders": [{"folder": "Work"}]},
    {"uid": "kp-2", "title": "Bank", "login": "alex@example.com",
     "password": PW2, "login_url": "https://portal.example.com", "$type": "login"},
    {"uid": "kp-3", "title": "Visa", "$type": "bankCard"},
]}).encode())

_NP_COLS = ("name,url,additional_urls,username,password,note,cardholdername,"
            "cardnumber,cvc,expirydate,zipcode,folder,full_name,phone_number,"
            "email,address1,address2,city,country,state,type,custom_fields").split(",")


def _np_row(**kv):
    import csv as _csv
    buf = io.StringIO()
    _csv.writer(buf, lineterminator="\n").writerow([kv.get(c, "") for c in _NP_COLS])
    return buf.getvalue()


NORDPASS = ("nordpass.csv", (
    ",".join(_NP_COLS) + "\n"
    + _np_row(name="GitHub", url="https://github.com",
              additional_urls='["https://gist.github.com"]', username="alex",
              password=PW, folder="Dev", type="password")
    + _np_row(name="Bank", url="https://portal.example.com",
              username="alex@example.com", password=PW2, type="password")
    + _np_row(name="Visa", cardholdername="Alex A", cardnumber="4111111111111111",
              cvc="123", expirydate="04/29", type="credit_card")
    + _np_row(name="Wifi", note=NOTE, type="note")
    + _np_row(name="Dev", type="folder")
).encode())

PROTON_CSV = ("Proton Pass_export.csv", (
    "type,name,url,autofillUrls,email,username,password,note,totp,createTime,modifyTime,vault\n"
    f"login,GitHub,https://github.com,[],,alex,{PW},,{OTP},1,1,Personal\n"
    f"login,Bank,https://portal.example.com,[],alex@example.com,,{PW2},,,1,1,Personal\n"
    "alias,Alias,,[],a@alias.example,,,,,1,1,Personal\n"
).encode())

PROTON_DATA = {"version": "1.21.0", "userId": "u",
               "vaults": {"share-1": {"name": "Personal", "items": [
    {"itemId": "pp-1", "state": 1, "data": {"type": "login",
        "metadata": {"name": "GitHub", "note": ""},
        "content": {"itemEmail": "", "itemUsername": "alex", "password": PW,
                    "urls": ["https://github.com"], "totpUri": ""},
        # the authenticator as an extra field (totpUri left blank)
        "extraFields": [{"fieldName": "2FA", "type": "totp",
                         "data": {"totpUri": OTP}}]}},
    {"itemId": "pp-2", "state": 1, "data": {"type": "login",
        "metadata": {"name": "Bank", "note": ""},
        "content": {"itemEmail": "alex@example.com", "password": PW2,
                    "urls": ["https://portal.example.com"], "totpUri": ""}}},
    {"itemId": "pp-3", "state": 2, "data": {"type": "login",
        "metadata": {"name": "Trashed"}, "content": {"password": "x"}}},
    {"itemId": "pp-4", "state": 1, "data": {"type": "creditCard",
        "metadata": {"name": "Visa"}, "content": {}}},
]}}}
PROTON_ZIP = ("Proton Pass_export_2026-11-25.zip",
              _zip({"Proton Pass/data.json": json.dumps(PROTON_DATA)}))

ROBOFORM = ("RoboForm-Export.csv", (
    "Name,Url,MatchUrl,Login,Pwd,Note,Folder,RfFieldsV2\n"
    f"GitHub,https://github.com/login,https://github.com,alex,{PW},,/Dev,\n"
    f"Bank,https://portal.example.com,,alex@example.com,{PW2},,,\n"
).encode())

ENPASS = ("enpass.json", json.dumps({"folders": [{"uuid": "f1", "title": "Dev"}],
                                     "items": [
    {"uuid": "en-1", "title": "GitHub", "category": "login", "note": "",
     "trashed": 0, "archived": 0, "folders": ["f1"], "fields": [
         {"type": "username", "label": "Username", "value": "alex", "deleted": 0},
         {"type": "password", "label": "Password", "value": PW, "deleted": 0},
         {"type": "url", "label": "Website", "value": "https://github.com", "deleted": 0},
         {"type": "totp", "label": "TOTP", "value": OTP, "deleted": 0}]},
    {"uuid": "en-2", "title": "Bank", "category": "login", "note": "",
     "trashed": 0, "fields": [
         {"type": "email", "label": "E-mail", "value": "alex@example.com", "deleted": 0},
         {"type": "password", "label": "Password", "value": PW2, "deleted": 0},
         {"type": "url", "label": "Website", "value": "https://portal.example.com", "deleted": 0}]},
    {"uuid": "en-3", "title": "Visa", "category": "creditcard", "trashed": 0, "fields": []},
]}).encode())

KEEPASSXC = ("Passwords.csv", (
    '"Group","Title","Username","Password","URL","Notes","TOTP","Icon",'
    '"Last Modified","Created"\n'
    f'"Root/Dev","GitHub","alex","{PW}","https://github.com","","{OTP}","0","",""\n'
    f'"Root","Bank","alex@example.com","{PW2}","https://portal.example.com","","","0","",""\n'
).encode())
KEEPASS2 = ("keepass.csv", (
    '"Account","Login Name","Password","Web Site","Comments"\n'
    f'"GitHub","alex","{PW}","https://github.com",""\n'
).encode())

BITWARDEN_CSV = ("bitwarden_export.csv", (
    "folder,favorite,type,name,notes,fields,reprompt,login_uri,"
    "login_username,login_password,login_totp\n"
    f",,login,GitHub,,,0,https://github.com,alex,{PW},{SEED}\n"
).encode())
BITWARDEN_JSON = ("bitwarden_export.json", json.dumps({
    "encrypted": False, "folders": [], "items": [
        {"id": "bw-1", "type": 1, "name": "GitHub", "notes": None,
         "login": {"username": "alex", "password": PW, "totp": OTP,
                   "uris": [{"uri": "https://github.com"}]}}]}).encode())

ONEP_CSV_HELP = ("1Password.csv", (           # header as named in 1Password's help
    "Title,Website,Username,Password,One-time password,Favorite,Archived,Tags,Notes\n"
    f"GitHub,https://github.com,alex,{PW},{OTP},false,false,,\n"
).encode())
ROBOFORM_OLD = ("RoboForm.csv", (
    "Name,URL,MatchUrl,Login,Password,Note,Folder,Rf_fields\n"
    f"GitHub,https://github.com,,alex,{PW},,,\n"
).encode())

LASTPASS = ("lastpass_export.csv", (
    "url,username,password,totp,extra,name,grouping,fav\n"
    f"https://github.com,alex,{PW},{OTP},,GitHub,Dev,0\n"
    f"https://example.org/login,sam,{PW2},,,Example,,0\n"
    f"http://sn,,,,{NOTE},Wifi,,0\n"
).encode())

# (fixture, expected parser key, carries the authenticator seed?)
TABLE = [
    (APPLE, "apple_csv", True),
    (CHROME, "chromium_csv", False),
    (EDGE, "chromium_csv", False),
    (ONEP_CSV, "onepassword_csv", True),
    (ONEP_CSV_HELP, "onepassword_csv", True),
    (ONEP_1PUX, "onepassword_1pux", True),
    (FIREFOX, "firefox_csv", False),
    (DASHLANE_CSV, "dashlane_csv", True),
    (DASHLANE_ZIP, "dashlane_zip", True),
    (KEEPER_CSV, "keeper_csv", True),
    (KEEPER_CSV_HEADED, "keeper_csv", True),
    (KEEPER_JSON, "keeper_json", True),
    (NORDPASS, "nordpass_csv", False),
    (PROTON_CSV, "protonpass_csv", True),
    (PROTON_ZIP, "protonpass_json", True),
    (ROBOFORM, "roboform_csv", False),
    (ROBOFORM_OLD, "roboform_csv", False),
    (ENPASS, "enpass_json", True),
    (KEEPASSXC, "keepass_csv", True),
    (KEEPASS2, "keepass_csv", False),
    (BITWARDEN_CSV, "bitwarden_csv", True),
    (BITWARDEN_JSON, "bitwarden_json", True),
    (LASTPASS, "lastpass_csv", True),
]
_IDS = [f"{t[1]}:{t[0][0]}" for t in TABLE]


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


# ---------------------------------------------------------------- detection


@pytest.mark.parametrize("fx,key,_has_totp", TABLE, ids=_IDS)
def test_detect_table(fx, key, _has_totp):
    name, blob = fx
    assert vi.detect_format(blob, name) == key


def test_every_format_has_a_fixture():
    covered = {k for _, k, _ in TABLE}
    missing = set(vi.MANAGERS) - covered
    assert not missing, f"formats with no fixture: {missing}"


@pytest.mark.parametrize("fx,key,has_totp", TABLE, ids=_IDS)
def test_each_fixture_parses_github_login(fx, key, has_totp):
    name, blob = fx
    r = vi.parse_export(blob, filename=name)
    assert r.fmt == key
    gh = [i for i in r.items if i.kind == "login" and i.username == "alex"]
    assert len(gh) == 1, [(i.label, i.username) for i in r.items]
    gh = gh[0]
    assert gh.password == PW
    assert "https://github.com" in gh.origins
    assert gh.totp_secret == (SEED if has_totp else "")


def test_second_logins_and_skips():
    r = vi.parse_export(NORDPASS[1], filename=NORDPASS[0])
    assert {i.label for i in r.items} == {"GitHub", "Bank", "Wifi"}
    gh = next(i for i in r.items if i.label == "GitHub")
    assert gh.origins == ["https://github.com", "https://gist.github.com"]
    assert gh.folder == "Dev"
    assert r.skipped["payment card (not imported)"] == 1

    r = vi.parse_export(ONEP_1PUX[1], filename=ONEP_1PUX[0])
    assert [i.kind for i in r.items] == ["login", "login", "note"]
    assert r.items[0].ref == "op-1" and r.items[0].folder == "Personal"
    assert r.skipped["payment card (not imported)"] == 1
    assert r.skipped["archived in 1Password"] == 1

    r = vi.parse_export(PROTON_ZIP[1], filename=PROTON_ZIP[0])
    bank = next(i for i in r.items if i.label == "Bank")
    assert bank.username == "alex@example.com" and bank.password == PW2
    assert r.skipped["in Proton Pass trash"] == 1

    r = vi.parse_export(PROTON_CSV[1], filename=PROTON_CSV[0])
    assert next(i for i in r.items if i.label == "Bank").username == "alex@example.com"
    assert r.skipped["email alias (no vault type for it)"] == 1

    r = vi.parse_export(DASHLANE_ZIP[1], filename=DASHLANE_ZIP[0])
    assert any(i.kind == "note" and i.label == "Wifi" for i in r.items)
    assert next(i for i in r.items if i.label == "Bank").username == "alex@example.com"
    assert r.skipped["payment card or bank account (not imported)"] == 1
    assert r.skipped["ID document (no vault type for it)"] == 1

    r = vi.parse_export(APPLE[1], filename=APPLE[0])
    assert r.skipped["login with no username or password"] == 1

    r = vi.parse_export(FIREFOX[1], filename=FIREFOX[0])
    assert {i.ref for i in r.items} == {"{ff-1}", "{ff-2}"}
    assert r.skipped["Firefox account sign-in (not a website)"] == 1

    r = vi.parse_export(KEEPASSXC[1], filename=KEEPASSXC[0])
    assert [i.folder for i in r.items] == ["Dev", ""]

    r = vi.parse_export(KEEPER_JSON[1], filename=KEEPER_JSON[0])
    assert r.items[0].folder == "Work" and r.items[0].ref == "kp-1"
    assert r.skipped["payment card or bank account (not imported)"] == 1

    r = vi.parse_export(ENPASS[1], filename=ENPASS[0])
    assert next(i for i in r.items if i.label == "Bank").username == "alex@example.com"
    assert r.items[0].folder == "Dev"


def test_header_case_and_order_tolerated():
    text = (
        "PASSWORD,Username,URL,Title,OTPAuth,Notes\n"
        f"{PW},alex,https://github.com,GitHub,{OTP},\n"
    ).encode()
    assert vi.detect_format(text, "x.csv") == "apple_csv"
    r = vi.parse_export(text, filename="x.csv")
    assert r.items[0].password == PW and r.items[0].totp_secret == SEED


def test_format_override_beats_detection_and_rejects_mismatch():
    # A Chrome-shaped file forced through the Apple parser fails clearly.
    with pytest.raises(vi.ImportRejected) as e:
        vi.parse_export(CHROME[1], filename=CHROME[0], fmt="apple_csv")
    assert "Apple" in str(e.value)
    # A headerless Keeper file with a generic name needs the override.
    with pytest.raises(vi.ImportRejected):
        vi.parse_export(KEEPER_CSV[1], filename="export.csv")
    r = vi.parse_export(KEEPER_CSV[1], filename="export.csv", fmt="keeper_csv")
    assert r.fmt == "keeper_csv" and len(r.items) == 2
    # Unknown override values are refused, never guessed.
    with pytest.raises(vi.ImportRejected) as e:
        vi.parse_export(APPLE[1], filename=APPLE[0], fmt="nope")
    assert str(e.value) == vi.NOT_A_CHOICE_MSG
    # The vendor-level picks the Bitwarden/LastPass lanes shipped still work.
    assert vi.parse_export(BITWARDEN_CSV[1], "bitwarden").fmt == "bitwarden_csv"
    assert vi.parse_export(BITWARDEN_JSON[1], "bitwarden").fmt == "bitwarden_json"
    assert vi.parse_export(LASTPASS[1], "lastpass").fmt == "lastpass_csv"
    with pytest.raises(vi.ImportRejected) as e:
        vi.parse_export(APPLE[1], "lastpass")
    assert str(e.value) == vi.NOT_LASTPASS_MSG


def test_unrecognized_files_rejected():
    for name, blob in [("x.csv", b"foo,bar\n1,2\n"), ("x.json", b'{"a":1}'),
                       ("x.zip", _zip({"readme.txt": "hi"})), ("x.csv", b""),
                       ("x.bin", b"\xff\xfe\x00\xd8")]:
        with pytest.raises(vi.ImportRejected):
            vi.parse_export(blob, filename=name)


# ---------------------------------------------------------------- encrypted


@pytest.mark.parametrize("name,blob,needle", [
    ("Passwords.kdbx", b"\x03\xd9\xa2\x9a\x67\xfb\x4b\xb5" + b"\x00" * 32, "KeePass"),
    ("vault.dat", b"\x03\xd9\xa2\x9a\x67\xfb\x4b\xb5" + b"\x00" * 32, "KeePass"),
    ("My.opvault", b"anything", "1Password"),
    ("vault.zip", _zip({"My.opvault/default/profile.js": "var profile={}"}), "1Password"),
    ("pass.pgp", b"-----BEGIN PGP MESSAGE-----\nhQIMA\n", "Proton Pass"),
    ("export.txt", b"-----BEGIN PGP MESSAGE-----\nhQIMA\n", "Proton Pass"),
    ("Proton.zip", _zip({"Proton Pass/data.pgp": b"\x85\x02"}), "Proton Pass"),
    ("p.json", json.dumps({"encrypted": True, "vaults": {}}).encode(), "Proton Pass"),
    ("Dashlane.dash", b"\x00\x01binary", "Dashlane"),
    ("bw.json", json.dumps({"encrypted": True, "passwordProtected": True,
                            "data": "2.x"}).encode(), "Bitwarden"),
    ("bw.json", json.dumps({"encrypted": True, "encKeyValidation_DO_NOT_EDIT": "2.x",
                            "folders": [], "items": []}).encode(), "Bitwarden"),
])
def test_encrypted_exports_refused_per_vendor(name, blob, needle):
    with pytest.raises(vi.ImportRejected) as e:
        vi.parse_export(blob, filename=name)
    msg = str(e.value)
    assert needle in msg and "encrypt" in msg.lower(), msg


def test_encrypted_refused_even_with_override():
    with pytest.raises(vi.ImportRejected) as e:
        vi.parse_export(b"\x03\xd9\xa2\x9a" + b"\x00" * 16, filename="a.csv",
                        fmt="keepass_csv")
    assert "KeePass" in str(e.value)


def test_password_protected_zip_refused():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("credentials.csv", _DASH_CRED)
    raw = bytearray(buf.getvalue())
    # Set the "encrypted" general-purpose flag bit on both headers.
    raw[6] |= 0x1
    cd = raw.find(b"PK\x01\x02")
    raw[cd + 8] |= 0x1
    with pytest.raises(vi.ImportRejected) as e:
        vi.parse_export(bytes(raw), filename="dashlane.zip")
    assert "password-protected" in str(e.value)


def test_zip_member_size_cap(monkeypatch):
    monkeypatch.setattr(vi, "_ZIP_MEMBER_MAX", 100)
    blob = _zip({"credentials.csv": _DASH_CRED + ("x" * 500)})
    with pytest.raises(vi.ImportRejected) as e:
        vi.parse_export(blob, filename="d.zip")
    assert "too large" in str(e.value)


# ---------------------------------------------------------------- otpauth


@pytest.mark.parametrize("fx", [APPLE, ONEP_CSV, ONEP_1PUX, KEEPER_CSV, KEEPER_JSON,
                                PROTON_CSV, PROTON_ZIP, ENPASS, KEEPASSXC],
                         ids=lambda f: f[0])
def test_otpauth_uri_becomes_bare_seed(fx):
    r = vi.parse_export(fx[1], filename=fx[0])
    gh = next(i for i in r.items if i.username == "alex")
    assert gh.totp_secret == SEED and "otpauth" not in gh.totp_secret


# ---------------------------------------------------------------- merge


@pytest.mark.parametrize("fx,key,_t", TABLE, ids=_IDS)
def test_double_import_is_idempotent(creds, fx, key, _t):
    name, blob = fx
    r1 = vi.import_export(blob, ALEX, owner_is_primary=True, filename=name)
    assert r1.counts()["added"] >= 1
    n = len(_store())
    r2 = vi.import_export(blob, ALEX, owner_is_primary=True, filename=name)
    assert r2.counts()["added"] == 0 and r2.counts()["updated"] == 0
    assert r2.counts()["unchanged"] == r1.counts()["added"]
    assert len(_store()) == n
    gh = [e for e in _store() if e.get("username") == "alex"]
    assert len(gh) == 1 and gh[0]["password"] == PW
    assert gh[0]["import_source"] == vi.MANAGERS[key].source


def test_cross_manager_reimport_updates_not_duplicates(creds):
    vi.import_export(CHROME[1], ALEX, filename=CHROME[0])
    n = len(_store())
    r = vi.import_export(APPLE[1], ALEX, filename=APPLE[0])
    assert r.counts()["added"] == 0
    assert len(_store()) == n
    gh = next(e for e in _store() if e["username"] == "alex")
    assert gh["totp_secret"] == SEED          # Apple carried the seed Chrome lacked


def test_owner_isolation_across_formats(creds):
    vault.add_entry("GitHub", "login", url="https://github.com",
                    username="alex", password="others-secret", owner=OTHER)
    before = {e["id"]: dict(e) for e in _store()}
    for name, blob in (APPLE, ONEP_1PUX, PROTON_ZIP, KEEPER_JSON):
        vi.import_export(blob, ALEX, filename=name)
    after = {e["id"]: e for e in _store()}
    for eid, e in before.items():
        assert after[eid] == e, "another owner's entry was modified"
    mine = [e for e in after.values() if e["owner"] == ALEX]
    assert mine and all(e.get("password") != "others-secret" for e in mine)
    assert len([e for e in mine if e.get("username") == "alex"]) == 1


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


def _page_and_csrf(client):
    page = client.get("/vault")
    assert page.status_code == 200, page.text
    m = re.search(r'action="/vault/import".*?name="csrf_token" value="([^"]+)"',
                  page.text, re.S)
    return page.text, m.group(1)


def _post(client, token, fx, fmt=None):
    name, blob = fx
    data = {"csrf_token": token}
    if fmt is not None:
        data["format"] = fmt
    return client.post("/vault/import", data=data,
                       files={"export_file": (name, blob, "application/octet-stream")},
                       follow_redirects=False)


def test_vault_page_lists_every_manager(client, app):
    _signin(client, app)
    html, _ = _page_and_csrf(client)
    assert "Import passwords" in html
    for vendor in ("Apple Passwords", "Google", "Chrome", "Edge", "Firefox",
                   "1Password", "Bitwarden", "LastPass", "Dashlane", "Keeper",
                   "NordPass", "Proton Pass", "KeePass"):
        assert vendor in html, vendor
    assert "delete the export file" in html.lower()
    assert 'name="format"' in html
    values = ["auto", "bitwarden", "lastpass"] + [
        k for k, f in vi.MANAGERS.items() if f.source not in ("bitwarden", "lastpass")]
    for key in values:
        assert f'value="{key}"' in html, key


@pytest.mark.parametrize("fx", [APPLE, CHROME, ONEP_1PUX, PROTON_ZIP, DASHLANE_ZIP,
                                KEEPER_JSON, ENPASS], ids=lambda f: f[0])
def test_route_imports_each_and_leaks_no_secret(client, app, caplog, fx):
    caplog.set_level(logging.DEBUG)
    _signin(client, app)
    _, token = _page_and_csrf(client)
    r = _post(client, token, fx)
    assert r.status_code == 200, r.text
    assert "Added" in r.text and ("GitHub" in r.text or "github.com" in r.text)
    for secret in (PW, PW2, SEED, NOTE, "4111111111111111"):
        assert secret not in r.text, f"secret leaked into the response: {secret}"
        assert secret not in caplog.text, f"secret leaked into the logs: {secret}"
    assert all(e["owner"] == ALEX for e in _store())
    r2 = _post(client, token, fx)
    assert "Added 0" in r2.text


def test_route_format_override(client, app):
    _signin(client, app)
    _, token = _page_and_csrf(client)
    generic = ("export.csv", KEEPER_CSV[1])
    r = _post(client, token, generic)
    assert r.status_code == 400 and not _store()
    r = _post(client, token, generic, fmt="keeper_csv")
    assert r.status_code == 200, r.text
    assert "Keeper" in r.text
    assert len(_store()) == 2


def test_route_encrypted_message_per_vendor(client, app):
    _signin(client, app)
    _, token = _page_and_csrf(client)
    r = _post(client, token, ("Passwords.kdbx", b"\x03\xd9\xa2\x9a" + b"\x00" * 32))
    assert r.status_code == 400 and "KeePass" in r.text and "CSV" in r.text
    assert _store() == []
