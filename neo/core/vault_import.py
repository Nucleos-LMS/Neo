"""Import a password-manager export into Neo's credential vault.

Why a file and not a sync
=========================
Bitwarden is end-to-end encrypted: nothing short of the account's master
password decrypts the vault, and Neo must never ask for, hold, or see that
password. So the human exports their own vault (Bitwarden > Tools > Export
vault, ``.json`` or ``.csv``, NOT the encrypted variant), uploads the file on
the human-only ``/vault`` page, and this module turns it into vault entries
server-side. The file is parsed in memory and never written to disk; the
model is never in the loop; the summary it produces carries labels and
usernames only.

What it understands
===================
* Unencrypted JSON (``{"encrypted": false, "folders": [...], "items": [...]}``):
  type 1 login (username, password, totp, uris), type 2 secure note, type 3
  card. Identities (4), SSH keys (5) and anything else are skipped and
  counted, because the vault has no kind for them.
* CSV (``folder,favorite,type,name,notes,fields,reprompt,login_uri,
  login_username,login_password,login_totp``): ``login`` and ``note`` rows.
* LastPass CSV (``url,username,password,totp,extra,name,grouping,fav``):
  logins, secure notes (``url`` is ``http://sn``) and credit-card notes.
  See ``parse_lastpass_csv``.
* Every other leading manager's UNENCRYPTED export: Apple Passwords /
  iCloud Keychain / Safari CSV, Google Password Manager / Chrome CSV (and the
  Chromium family: Edge, Brave, Opera, Vivaldi, Arc), 1Password .1pux and
  CSV, Firefox CSV, Dashlane CSV and zip, Keeper CSV and JSON, NordPass CSV,
  Proton Pass CSV and unencrypted zip/JSON, RoboForm CSV, Enpass JSON, and
  KeePass / KeePassXC CSV. ``MANAGERS`` lists them; ``detect_format`` picks
  one from the bytes, the header row and the extension, and the "Exported
  from" menu can override it. Logins and secure notes come in; cards,
  identities and aliases from these formats are counted and skipped.
  ``otpauth://`` URIs are reduced to their bare TOTP seed.
* Encrypted exports are REFUSED with a per-vendor message saying which export
  to pick instead (Bitwarden encrypted JSON, KeePass .kdbx, 1Password
  .opvault/.agilekeychain, Proton Pass PGP, Dashlane .dash, password-protected
  zips): we cannot and must not decrypt them.

There is no live sync with any manager. Apple Passwords and Google/Chrome have
no import API at all; the export file is the only way in.

Re-import is idempotent
=======================
Each written entry is stamped ``import_source`` (the manager, e.g.
``"bitwarden"``, ``"apple"``), the item id where the export has one
(``import_ref``) and ``import_fp``, a digest of the
secret values written. A later import of the same export matches by item id,
else by (site origin, username) for logins, (last-4, expiry) for cards and
label for notes, among the importer's OWN entries only. A match whose digest
is unchanged is left alone; a changed one is updated in place. Nothing is
ever deleted, and another owner's entry is never a candidate.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import html
import io
import json
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

from neo.core import vault as _vault

SOURCE = "bitwarden"
MAX_ITEMS = 20000

ENCRYPTED_MSG = (
    "This is an encrypted Bitwarden export, which Neo cannot (and will not) "
    "decrypt. In Bitwarden choose Tools > Export vault, pick the file format "
    "\".json\" (NOT \".json (Encrypted)\") or \".csv\", and upload that file."
)
NOT_BITWARDEN_MSG = (
    "That doesn't look like a Bitwarden export. In Bitwarden choose Tools > "
    "Export vault, format \".json\" or \".csv\", and upload the file it saves."
)


NOT_LASTPASS_MSG = (
    "That doesn't look like a LastPass export. In LastPass choose Advanced "
    "Options > Export (or Account > Fix a problem yourself > Export), save the "
    "CSV file, and upload it."
)
NOT_AN_EXPORT_MSG = (
    "Neo couldn't tell which password manager made that file. Check it is the "
    "plain (not encrypted) export, or pick the manager from the \"Exported "
    "from\" menu and upload it again."
)


class ImportRejected(ValueError):
    """The upload can't be imported at all (encrypted, not Bitwarden, ...).
    The message is safe to show the user: it never quotes file content."""


@dataclass
class ImportItem:
    kind: str                      # one of vault.KINDS
    label: str
    ref: str = ""                  # Bitwarden item id (JSON exports only)
    folder: str = ""
    username: str = ""
    password: str = ""
    totp_secret: str = ""
    origins: list[str] = field(default_factory=list)
    cardholder: str = ""
    card_number: str = ""
    brand: str = ""
    exp_month: str = ""
    exp_year: str = ""
    cvv: str = ""
    note: str = ""
    warnings: list[str] = field(default_factory=list)

    def secret_fields(self) -> dict[str, str]:
        """The values ``import_fp`` covers (and the ones an update writes)."""
        if self.kind == _vault.KIND_LOGIN:
            out = {"password": self.password, "totp_secret": self.totp_secret}
            if self.note:  # LastPass "extra" on a login
                out["note"] = self.note
            return out
        if self.kind == _vault.KIND_CARD:
            return {"card_number": self.card_number, "cvv": self.cvv,
                    "exp_month": self.exp_month, "exp_year": self.exp_year,
                    "cardholder": self.cardholder, "brand": self.brand}
        return {"note": self.note}

    def fingerprint(self) -> str:
        blob = json.dumps(self.secret_fields(), sort_keys=True).encode("utf-8")
        return "v1:" + hashlib.sha256(blob).hexdigest()


@dataclass
class ParseResult:
    items: list[ImportItem]
    skipped: Counter
    source: str = SOURCE
    fmt: str = ""                  # MANAGERS key that produced it


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _s(v: Any) -> str:
    return "" if v is None else str(v).strip()


def _origins(uris: list[str]) -> list[str]:
    """Web origins for a login's URIs, deduped by host, order kept. App URIs
    (``androidapp://``, ``iosapp://``) and junk are dropped silently."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in uris:
        raw = _s(raw)
        if not raw:
            continue
        try:
            origin = _vault.site_origin(raw)
        except _vault.VaultError:
            continue
        host = origin.split("://", 1)[1]
        if host not in seen:
            seen.add(host)
            out.append(origin)
    return out


def _b32_ok(secret: str) -> bool:
    try:
        base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
        return True
    except Exception:  # noqa: BLE001
        return False


def parse_totp(raw: str) -> tuple[str, str | None]:
    """``(base32 seed, warning)``. Accepts a bare seed or an ``otpauth://``
    URI; a Steam Guard or unreadable value imports no seed and says why."""
    v = _s(raw)
    if not v:
        return "", None
    low = v.lower()
    warning = None
    if low.startswith("steam://"):
        return "", "authenticator code not imported (Steam Guard format)"
    if low.startswith("otpauth://"):
        q = parse_qs(urlsplit(v).query)
        v = (q.get("secret") or [""])[0]
        algo = (q.get("algorithm") or ["SHA1"])[0].upper()
        digits = (q.get("digits") or ["6"])[0]
        period = (q.get("period") or ["30"])[0]
        if (algo, digits, period) != ("SHA1", "6", "30"):
            warning = "authenticator uses non-default settings (check codes)"
    seed = "".join(v.split()).upper().rstrip("=")
    if not seed or not _b32_ok(seed):
        return "", "authenticator code not imported (unreadable seed)"
    return seed, warning


def _login_item(*, label: str, ref: str, folder: str, username: str,
                password: str, totp: str, uris: list[str]) -> ImportItem:
    seed, warn = parse_totp(totp)
    origins = _origins(uris)
    item = ImportItem(
        kind=_vault.KIND_LOGIN,
        label=label or (origins[0].split("://", 1)[1] if origins else "Imported login"),
        ref=ref, folder=folder, username=username, password=password,
        totp_secret=seed, origins=origins,
    )
    if warn:
        item.warnings.append(warn)
    return item


def parse_json(text: str) -> ParseResult:
    try:
        data = json.loads(text)
    except ValueError:
        raise ImportRejected(NOT_BITWARDEN_MSG) from None
    if not isinstance(data, dict):
        raise ImportRejected(NOT_BITWARDEN_MSG)
    if data.get("encrypted") is True or "encKeyValidation_DO_NOT_EDIT" in data:
        raise ImportRejected(ENCRYPTED_MSG)
    items = data.get("items")
    if not isinstance(items, list):
        raise ImportRejected(NOT_BITWARDEN_MSG)
    if len(items) > MAX_ITEMS:
        raise ImportRejected(f"That export has more than {MAX_ITEMS} items.")
    folders = {
        _s(f.get("id")): _s(f.get("name"))
        for f in (data.get("folders") or []) if isinstance(f, dict)
    }
    out: list[ImportItem] = []
    skipped: Counter = Counter()
    for it in items:
        if not isinstance(it, dict):
            skipped["unreadable item"] += 1
            continue
        if it.get("deletedDate"):
            skipped["in Bitwarden trash"] += 1
            continue
        t = it.get("type")
        label = _s(it.get("name"))
        ref = _s(it.get("id"))
        folder = folders.get(_s(it.get("folderId")), "")
        if t == 1:
            login = it.get("login") or {}
            uris = [u.get("uri") for u in (login.get("uris") or [])
                    if isinstance(u, dict)]
            item = _login_item(
                label=label, ref=ref, folder=folder,
                username=_s(login.get("username")),
                password="" if login.get("password") is None else str(login.get("password")),
                totp=_s(login.get("totp")), uris=uris,
            )
            if not (item.username or item.password or item.totp_secret):
                skipped["login with no username or password"] += 1
                continue
            out.append(item)
        elif t == 2:
            note = "" if it.get("notes") is None else str(it.get("notes"))
            if not note.strip():
                skipped["empty secure note"] += 1
                continue
            out.append(ImportItem(kind=_vault.KIND_NOTE,
                                  label=label or "Imported note",
                                  ref=ref, folder=folder, note=note))
        elif t == 3:
            card = it.get("card") or {}
            number = "".join(ch for ch in _s(card.get("number")) if ch.isdigit())
            if not number:
                skipped["card with no number"] += 1
                continue
            out.append(ImportItem(
                kind=_vault.KIND_CARD, label=label or "Imported card",
                ref=ref, folder=folder, card_number=number,
                cardholder=_s(card.get("cardholderName")),
                brand=_s(card.get("brand")), exp_month=_s(card.get("expMonth")),
                exp_year=_s(card.get("expYear")), cvv=_s(card.get("code")),
            ))
        elif t == 4:
            skipped["identity (no vault type for it)"] += 1
        elif t == 5:
            skipped["SSH key (no vault type for it)"] += 1
        else:
            skipped["unsupported item type"] += 1
    return ParseResult(out, skipped)


_CSV_REQUIRED = {"type", "name", "login_uri", "login_username", "login_password"}


def parse_csv(text: str) -> ParseResult:
    reader = csv.DictReader(io.StringIO(text))
    headers = {(h or "").strip() for h in (reader.fieldnames or [])}
    if not _CSV_REQUIRED <= headers:
        raise ImportRejected(NOT_BITWARDEN_MSG)
    out: list[ImportItem] = []
    skipped: Counter = Counter()
    for n, row in enumerate(reader):
        if n >= MAX_ITEMS:
            raise ImportRejected(f"That export has more than {MAX_ITEMS} items.")
        row = {(k or "").strip(): v for k, v in row.items()}
        t = _s(row.get("type")).lower()
        label = _s(row.get("name"))
        folder = _s(row.get("folder"))
        if t == "login":
            raw_uris = _s(row.get("login_uri"))
            uris = [u for chunk in raw_uris.splitlines() for u in chunk.split(",")]
            item = _login_item(
                label=label, ref="", folder=folder,
                username=_s(row.get("login_username")),
                password=row.get("login_password") or "",
                totp=_s(row.get("login_totp")), uris=uris,
            )
            if not (item.username or item.password or item.totp_secret):
                skipped["login with no username or password"] += 1
                continue
            out.append(item)
        elif t == "note":
            note = row.get("notes") or ""
            if not note.strip():
                skipped["empty secure note"] += 1
                continue
            out.append(ImportItem(kind=_vault.KIND_NOTE,
                                  label=label or "Imported note",
                                  folder=folder, note=note))
        else:
            skipped["unsupported item type"] += 1
    return ParseResult(out, skipped)


# ---------------------------------------------------------------------------
# LastPass
# ---------------------------------------------------------------------------
#
# LastPass > Advanced Options > Export saves a plain CSV:
#   url,username,password,totp,extra,name,grouping,fav
# A row whose url is "http://sn" is a secure note (its body is ``extra``).
# A typed secure note's body starts "NoteType:<type>"; "Credit Card" ones
# become cards, every other type stays a note. On a login, ``extra`` is the
# entry's notes. LastPass HTML-escapes "&" in names and folders ("&amp;"),
# so those are unescaped; secret values never are.

LASTPASS = "lastpass"
_LP_REQUIRED = {"url", "username", "password", "extra", "name", "grouping"}
_LP_NOTE_URL = "http://sn"
_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], start=1)}


def _lp_typed_note(extra: str) -> tuple[str, dict[str, str]]:
    """``(note type, {field: value})`` for a LastPass typed secure note, or
    ``("", {})`` for a plain one."""
    lines = extra.splitlines()
    if not lines or not lines[0].startswith("NoteType:"):
        return "", {}
    fields: dict[str, str] = {}
    last = ""
    for line in lines[1:]:
        key, sep, val = line.partition(":")
        if sep and key and key == key.strip() and not key.startswith(" "):
            last = key.strip()
            fields[last] = val
        elif last:  # a multi-line value (Notes) continues
            fields[last] += "\n" + line
    return lines[0].split(":", 1)[1].strip(), fields


def _lp_expiry(raw: str) -> tuple[str, str]:
    """LastPass writes "January,2027"; "01/27" and "1/2027" seen too."""
    v = _s(raw)
    if "," in v:
        mon, _, yr = v.partition(",")
        m = _MONTHS.get(mon.strip().lower())
        return (str(m) if m else ""), yr.strip()
    if "/" in v:
        mon, _, yr = v.partition("/")
        return (str(int(mon)) if mon.strip().isdigit() else ""), yr.strip()
    return "", ""


def is_lastpass_header(fieldnames: list[str] | None) -> bool:
    return _LP_REQUIRED <= {(h or "").strip().lower() for h in (fieldnames or [])}


def parse_lastpass_csv(text: str) -> ParseResult:
    reader = csv.DictReader(io.StringIO(text))
    if not is_lastpass_header(reader.fieldnames):
        raise ImportRejected(NOT_LASTPASS_MSG)
    out: list[ImportItem] = []
    skipped: Counter = Counter()
    for n, row in enumerate(reader):
        if n >= MAX_ITEMS:
            raise ImportRejected(f"That export has more than {MAX_ITEMS} items.")
        row = {(k or "").strip().lower(): (v or "") for k, v in row.items() if k}
        url = _s(row.get("url"))
        label = html.unescape(_s(row.get("name")))
        folder = html.unescape(_s(row.get("grouping")))
        extra = row.get("extra") or ""
        if url.lower() == _LP_NOTE_URL:
            ntype, f = _lp_typed_note(extra)
            if ntype.lower() == "credit card":
                number = "".join(ch for ch in f.get("Number", "") if ch.isdigit())
                if not number:
                    skipped["card with no number"] += 1
                    continue
                month, year = _lp_expiry(f.get("Expiration Date", ""))
                out.append(ImportItem(
                    kind=_vault.KIND_CARD, label=label or "Imported card",
                    folder=folder, card_number=number,
                    cardholder=_s(f.get("Name on Card")),
                    brand=_s(f.get("Type")), exp_month=month, exp_year=year,
                    cvv=_s(f.get("Security Code")),
                ))
                continue
            if not extra.strip():
                skipped["empty secure note"] += 1
                continue
            out.append(ImportItem(kind=_vault.KIND_NOTE,
                                  label=label or "Imported note",
                                  folder=folder, note=extra))
            continue
        item = _login_item(
            label=label, ref="", folder=folder,
            username=_s(row.get("username")),
            password=row.get("password") or "",
            totp=_s(row.get("totp")), uris=[url],
        )
        if not (item.username or item.password or item.totp_secret):
            skipped["login with no username or password"] += 1
            continue
        item.note = extra if extra.strip() else ""
        out.append(item)
    return ParseResult(out, skipped)


# ---------------------------------------------------------------------------
# Every leading password manager.
#
# One entry point, ``parse_export(data, filename=, fmt=)``. The format is
# AUTO-DETECTED from magic bytes, file extension and (for CSV) the header
# row, unless the user picked one in the "Exported from" override menu. Each
# parser yields the same ImportItem list, so the merge/dedupe below is shared
# by every manager: importing Chrome after Bitwarden updates the matching
# login instead of duplicating it.
#
# Headers are matched case-insensitively and by NAME, never by position, so a
# reordered or extended export still reads. Encrypted exports are refused up
# front with a per-vendor message naming the plain export to pick instead.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Format:
    key: str       # the picker's form value
    source: str    # stamped on entries as import_source (one per vendor)
    label: str     # human name, shown in the picker and the summary


MANAGERS: dict[str, Format] = {f.key: f for f in (
    Format("bitwarden_json", "bitwarden", "Bitwarden (.json)"),
    Format("bitwarden_csv", "bitwarden", "Bitwarden (.csv)"),
    Format("lastpass_csv", "lastpass", "LastPass (.csv)"),
    Format("apple_csv", "apple", "Apple Passwords / iCloud Keychain / Safari (.csv)"),
    Format("chromium_csv", "chromium",
           "Google Password Manager / Chrome / Edge / Brave / Opera / Vivaldi / Arc (.csv)"),
    Format("onepassword_1pux", "1password", "1Password (.1pux)"),
    Format("onepassword_csv", "1password", "1Password (.csv)"),
    Format("firefox_csv", "firefox", "Firefox (.csv)"),
    Format("dashlane_csv", "dashlane", "Dashlane (credentials.csv)"),
    Format("dashlane_zip", "dashlane", "Dashlane (.zip)"),
    Format("keeper_csv", "keeper", "Keeper (.csv)"),
    Format("keeper_json", "keeper", "Keeper (.json)"),
    Format("nordpass_csv", "nordpass", "NordPass (.csv)"),
    Format("protonpass_csv", "protonpass", "Proton Pass (.csv)"),
    Format("protonpass_json", "protonpass", "Proton Pass (.zip / .json, not PGP)"),
    Format("roboform_csv", "roboform", "RoboForm (.csv)"),
    Format("enpass_json", "enpass", "Enpass (.json)"),
    Format("keepass_csv", "keepass", "KeePass / KeePassXC (.csv)"),
)}


# Per-vendor refusals for exports Neo cannot (and must not) decrypt. Each one
# names the unencrypted export to pick instead. Never quotes file content.
ENCRYPTED_MSGS: dict[str, str] = {
    "bitwarden": ENCRYPTED_MSG,
    "keepass": (
        "This is an encrypted KeePass database (.kdbx), which Neo cannot open. "
        "In KeePassXC choose Database > Export > CSV File (KeePass 2: File > "
        "Export > KeePass CSV), upload that .csv, then delete it."
    ),
    "1password": (
        "This is an encrypted 1Password vault (.opvault / .agilekeychain), "
        "which Neo cannot open. In 1Password choose File > Export, pick your "
        "account, choose the 1PUX (or CSV) format, and upload that file."
    ),
    "protonpass": (
        "This is a PGP-encrypted Proton Pass export, which Neo cannot open. "
        "In Proton Pass choose Settings > Export, turn OFF \"Encrypt with "
        "PGP\", export the .zip (or .csv), and upload that."
    ),
    "dashlane": (
        "This is an encrypted Dashlane archive (.dash), which Neo cannot open. "
        "In Dashlane choose Settings > Export data > Export to CSV, and upload "
        "the .zip it saves (or the credentials.csv inside it)."
    ),
}

_ZIP_MAGIC = b"PK\x03\x04"
_KDBX_MAGIC = b"\x03\xd9\xa2\x9a"
_ZIP_MEMBER_MAX = 20 * 1024 * 1024   # a single unpacked member (zip-bomb cap)


def _refused(vendor: str) -> ImportRejected:
    return ImportRejected(ENCRYPTED_MSGS[vendor])


def _decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            raise ImportRejected(NOT_AN_EXPORT_MSG) from None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportRejected(NOT_AN_EXPORT_MSG) from None


def _hnorm(h: Any) -> str:
    return _s(h).lstrip("﻿").strip().strip('"').strip().lower()


def _header(text: str) -> list[str]:
    try:
        first = next(csv.reader(io.StringIO(text)))
    except (StopIteration, csv.Error):
        return []
    return [_hnorm(h) for h in first]


def _csv_rows(text: str, fmt: str, need: set[str]) -> list[dict[str, Any]]:
    """Rows keyed by normalized header name. Refuses a file whose header is
    missing a column this format needs (wrong manager picked)."""
    reader = csv.reader(io.StringIO(text))
    try:
        keys = [_hnorm(h) for h in next(reader)]
    except StopIteration:
        raise ImportRejected("The uploaded file is empty.") from None
    except csv.Error:
        raise ImportRejected(_not_format_msg(fmt)) from None
    if not need <= set(keys):
        raise ImportRejected(_not_format_msg(fmt))
    rows: list[dict[str, Any]] = []
    try:
        for n, rec in enumerate(reader):
            if n >= MAX_ITEMS:
                raise ImportRejected(f"That export has more than {MAX_ITEMS} items.")
            if not any(_s(c) for c in rec):
                continue
            d: dict[str, Any] = {}
            for k, v in zip(keys, rec):
                if k and k not in d:
                    d[k] = v
            d["__extra__"] = rec[len(keys):]
            rows.append(d)
    except csv.Error:
        raise ImportRejected(_not_format_msg(fmt)) from None
    return rows


def _not_format_msg(fmt: str) -> str:
    f = MANAGERS.get(fmt)
    name = f.label if f else "that"
    return (f"That doesn't look like a {name} export. Pick the right manager "
            "in the \"Exported from\" menu (or leave it on Auto-detect).")


def _g(row: dict[str, Any], *names: str) -> str:
    """First non-empty (stripped) value among ``names``."""
    for n in names:
        v = _s(row.get(n))
        if v:
            return v
    return ""


def _pw(row: dict[str, Any], *names: str) -> str:
    """A password is taken verbatim (spaces can be part of it)."""
    for n in names:
        v = row.get(n)
        if v not in (None, ""):
            return str(v)
    return ""


def _split_urls(raw: str) -> list[str]:
    raw = _s(raw)
    if not raw:
        return []
    if raw.startswith("["):
        try:
            v = json.loads(raw)
            if isinstance(v, list):
                return [_s(u) for u in v]
        except ValueError:
            pass
    return [u for chunk in raw.splitlines() for u in chunk.split(",")]


class _Out:
    """Accumulates items + skip reasons with the shared 'empty login' rule."""

    def __init__(self) -> None:
        self.items: list[ImportItem] = []
        self.skipped: Counter = Counter()

    def login(self, *, label: str, username: str, password: str, totp: str = "",
              uris: list[str] | tuple = (), folder: str = "", ref: str = "",
              note: str = "") -> None:
        item = _login_item(label=label, ref=ref, folder=folder,
                           username=username, password=password,
                           totp=totp, uris=list(uris))
        if not (item.username or item.password or item.totp_secret):
            if _s(note):
                self.note(label=label, note=note, folder=folder, ref=ref)
            else:
                self.skipped["login with no username or password"] += 1
            return
        self.items.append(item)

    def note(self, *, label: str, note: str, folder: str = "", ref: str = "") -> None:
        if not _s(note):
            self.skipped["empty secure note"] += 1
            return
        self.items.append(ImportItem(kind=_vault.KIND_NOTE,
                                     label=label or "Imported note",
                                     ref=ref, folder=folder, note=note))

    def skip(self, reason: str) -> None:
        self.skipped[reason] += 1

    def result(self, fmt: str) -> ParseResult:
        return ParseResult(self.items, self.skipped, fmt=fmt)


_TOTP_NAMES = ("otpauth", "totp", "otp", "otpsecret", "otpurl", "otp secret",
               "one-time password", "one-time code", "tfc:keeper", "2fa",
               "totp secret", "authenticator key")


def _is_totp_field(name: str, value: str) -> bool:
    return _hnorm(name) in _TOTP_NAMES or _s(value).lower().startswith("otpauth://")


# --- simple login CSVs (one row = one login) --------------------------------


@dataclass(frozen=True)
class _CsvSpec:
    need: frozenset
    label: tuple = ()
    url: tuple = ()
    user: tuple = ()
    pw: tuple = ()
    totp: tuple = ()
    note: tuple = ()
    folder: tuple = ()
    ref: tuple = ()


_SIMPLE_CSV: dict[str, _CsvSpec] = {
    # macOS 15+ Passwords app (File > Export All Passwords) and Safari
    # (File > Export > Passwords): Title,URL,Username,Password,Notes,OTPAuth
    "apple_csv": _CsvSpec(
        need=frozenset({"title", "url", "username", "password"}),
        label=("title",), url=("url",), user=("username",), pw=("password",),
        totp=("otpauth",), note=("notes",)),
    # Chrome / Google Password Manager and every Chromium browser (Edge,
    # Brave, Opera, Vivaldi, Arc): name,url,username,password[,note]
    "chromium_csv": _CsvSpec(
        need=frozenset({"name", "url", "username", "password"}),
        label=("name",), url=("url",), user=("username",), pw=("password",),
        note=("note",)),
    # 1Password 8 CSV: Title,Url,Username,Password,OTPAuth,Favorite,
    # Archived,Tags,Notes (1Password 7 variants use Website / Login fields).
    "onepassword_csv": _CsvSpec(
        need=frozenset({"title", "password"}),
        label=("title",), url=("url", "website", "login url", "urls"),  # 1P help: "Website"
        user=("username", "login username", "email"),
        pw=("password", "login password"),
        totp=("otpauth", "one-time password", "totp"), note=("notes", "notesplain")),
    # Firefox (about:logins > ... > Export Logins): url,username,password,
    # httpRealm,formActionOrigin,guid,timeCreated,timeLastUsed,
    # timePasswordChanged
    "firefox_csv": _CsvSpec(
        need=frozenset({"url", "username", "password"}),
        url=("url", "hostname", "formactionorigin"), user=("username",),
        pw=("password",), ref=("guid",)),
    # KeePassXC: Group,Title,Username,Password,URL,Notes,TOTP,Icon,Last
    # Modified,Created. KeePass 2 "KeePass CSV (1.x)": Account,Login Name,
    # Password,Web Site,Comments.
    "keepass_csv": _CsvSpec(
        need=frozenset({"password"}),
        label=("title", "account"), url=("url", "web site"),
        user=("username", "login name"), pw=("password",), totp=("totp",),
        note=("notes", "comments"), folder=("group",)),
    # RoboForm (Settings > Export > CSV): Name,Url,MatchUrl,Login,Pwd,Note,
    # Folder,RfFieldsV2
    "roboform_csv": _CsvSpec(
        need=frozenset({"name", "login"}),
        label=("name",), url=("url", "matchurl"), user=("login",), pw=("pwd", "password"),
        note=("note",), folder=("folder",)),
}


def _parse_simple_csv(text: str, fmt: str) -> ParseResult:
    spec = _SIMPLE_CSV[fmt]
    out = _Out()
    for r in _csv_rows(text, fmt, set(spec.need)):
        if fmt == "firefox_csv" and _g(r, "url").lower().startswith("chrome://"):
            out.skip("Firefox account sign-in (not a website)")
            continue
        folder = _g(r, *spec.folder)
        if fmt == "keepass_csv" and (folder == "Root" or folder.startswith("Root/")):
            folder = folder[5:]
        totp = _g(r, *spec.totp) if spec.totp else ""
        out.login(label=_g(r, *spec.label), username=_g(r, *spec.user),
                  password=_pw(r, *spec.pw), totp=totp,
                  uris=_split_urls(_g(r, *spec.url)),
                  folder=folder, ref=_g(r, *spec.ref),
                  note=_g(r, *spec.note))
    return out.result(fmt)


# --- Dashlane ------------------------------------------------------------------

_DASHLANE_NEED = {"username", "title", "password", "url"}


def _dashlane_credentials(text: str, out: _Out) -> None:
    # credentials.csv: username,username2,username3,title,password,note,url,
    # category,otpSecret (newer builds: otpUrl)
    for r in _csv_rows(text, "dashlane_csv", _DASHLANE_NEED):
        out.login(label=_g(r, "title"),
                  username=_g(r, "username", "username2", "username3", "login", "email"),
                  password=_pw(r, "password"),
                  totp=_g(r, "otpsecret", "otpurl", "otp"),
                  uris=_split_urls(_g(r, "url")), folder=_g(r, "category"),
                  note=_g(r, "note"))


def parse_dashlane_csv(text: str) -> ParseResult:
    out = _Out()
    _dashlane_credentials(text, out)
    return out.result("dashlane_csv")


def _zip_open(data: bytes) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ImportRejected(NOT_AN_EXPORT_MSG) from None


def _zip_text(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
    if info.flag_bits & 0x1:
        raise ImportRejected("That .zip is password-protected. Export again "
                             "without a password and upload the new file.")
    if info.file_size > _ZIP_MEMBER_MAX:
        raise ImportRejected("A file inside that .zip is too large to be a "
                             "password export.")
    with zf.open(info) as fh:
        raw = fh.read(_ZIP_MEMBER_MAX + 1)
    if len(raw) > _ZIP_MEMBER_MAX:
        raise ImportRejected("A file inside that .zip is too large to be a "
                             "password export.")
    return _decode(raw)


def _zip_find(zf: zipfile.ZipFile, basename: str) -> zipfile.ZipInfo | None:
    for info in zf.infolist():
        if info.filename.replace("\\", "/").rsplit("/", 1)[-1].lower() == basename:
            return info
    return None


def parse_dashlane_zip(data: bytes) -> ParseResult:
    zf = _zip_open(data)
    out = _Out()
    cred = _zip_find(zf, "credentials.csv")
    if cred is None:
        raise ImportRejected(_not_format_msg("dashlane_zip"))
    _dashlane_credentials(_zip_text(zf, cred), out)
    notes = _zip_find(zf, "securenotes.csv")
    if notes is not None:
        for r in _csv_rows(_zip_text(zf, notes), "dashlane_zip", {"title", "note"}):
            out.note(label=_g(r, "title"), note=_pw(r, "note"),
                     folder=_g(r, "category"))
    for base, reason in (("payments.csv", "payment card or bank account (not imported)"),
                         ("ids.csv", "ID document (no vault type for it)"),
                         ("personalinfo.csv", "personal info (no vault type for it)")):
        info = _zip_find(zf, base)
        if info is not None:
            try:
                n = len(_csv_rows(_zip_text(zf, info), "dashlane_zip", set()))
            except ImportRejected:
                n = 0
            if n:
                out.skipped[reason] += n
    return out.result("dashlane_zip")


# --- Keeper ----------------------------------------------------------------------

_KEEPER_HEADER = ("folder", "title", "login", "password", "website address",
                  "notes", "shared folder")


def parse_keeper_csv(text: str) -> ParseResult:
    """Keeper's CSV (Settings > Export > CSV) has NO header row; columns are
    Folder,Title,Login,Password,Website Address,Notes,Shared Folder, then
    custom field name/value pairs (the TOTP one is ``TFC:Keeper``). A header
    row, if a tool added one, is honoured by name."""
    out = _Out()
    try:
        recs = list(csv.reader(io.StringIO(text)))
    except csv.Error:
        raise ImportRejected(_not_format_msg("keeper_csv")) from None
    if not recs:
        raise ImportRejected("The uploaded file is empty.")
    head = [_hnorm(h) for h in recs[0]]
    named = {"title", "login", "password"} <= set(head)
    if named:
        idx = {h: i for i, h in enumerate(head) if h}
        body = recs[1:]
    else:
        idx = {h: i for i, h in enumerate(_KEEPER_HEADER)}
        body = recs
        if len(recs[0]) < 4:
            raise ImportRejected(_not_format_msg("keeper_csv"))
    if len(body) > MAX_ITEMS:
        raise ImportRejected(f"That export has more than {MAX_ITEMS} items.")
    for rec in body:
        if not any(_s(c) for c in rec):
            continue

        def col(name: str) -> str:
            i = idx.get(name)
            return rec[i] if i is not None and i < len(rec) else ""

        totp = ""
        if named:
            for h, i in idx.items():
                if i < len(rec) and _is_totp_field(h, rec[i]):
                    totp = _s(rec[i])
                    break
        else:
            extra = rec[len(_KEEPER_HEADER):]
            for j in range(0, len(extra) - 1, 2):
                if _is_totp_field(extra[j], extra[j + 1]):
                    totp = _s(extra[j + 1])
                    break
        out.login(label=_s(col("title")), username=_s(col("login")),
                  password=col("password"), totp=totp,
                  uris=_split_urls(col("website address")),
                  folder=_s(col("folder")) or _s(col("shared folder")),
                  note=col("notes"))
    return out.result("keeper_csv")


def parse_keeper_json(data: dict) -> ParseResult:
    """Keeper JSON (Settings > Export > JSON): {"records": [{"title",
    "login", "password", "login_url", "notes", "custom_fields": {...},
    "folders": [{"folder": ...}], "uid", "$type"}]}."""
    recs = data.get("records")
    if not isinstance(recs, list):
        raise ImportRejected(_not_format_msg("keeper_json"))
    if len(recs) > MAX_ITEMS:
        raise ImportRejected(f"That export has more than {MAX_ITEMS} items.")
    out = _Out()
    for r in recs:
        if not isinstance(r, dict):
            out.skip("unreadable item")
            continue
        rtype = _s(r.get("$type")).lower()
        folders = r.get("folders") or []
        folder = ""
        if folders and isinstance(folders[0], dict):
            folder = _s(folders[0].get("folder") or folders[0].get("shared_folder"))
        label, ref = _s(r.get("title")), _s(r.get("uid"))
        if rtype in ("bankcard", "paymentcard", "bankaccount"):
            out.skip("payment card or bank account (not imported)")
            continue
        if rtype in ("encryptednotes",) and not (r.get("login") or r.get("password")):
            out.note(label=label, note=_s(r.get("notes")), folder=folder, ref=ref)
            continue
        if rtype and rtype not in ("login", "general", "databasecredentials",
                                   "servercredentials", "wifi"):
            out.skip("non-login record (no vault type for it)")
            continue
        totp = ""
        cf = r.get("custom_fields") or {}
        pairs = (cf.items() if isinstance(cf, dict)
                 else [((c or {}).get("name"), (c or {}).get("value"))
                       for c in cf if isinstance(c, dict)])
        for k, v in pairs:
            if isinstance(v, list):
                v = next((x for x in v if isinstance(x, str)), "")
            if not isinstance(v, str):
                continue
            key = re.sub(r":?:\d+$", "", _s(k))
            if key == "$oneTimeCode" or _is_totp_field(key, v):
                totp = v.strip()
                break
        out.login(label=label, username=_s(r.get("login")),
                  password=_s(r.get("password")) and str(r.get("password")),
                  totp=totp, uris=_split_urls(_s(r.get("login_url"))),
                  folder=folder, ref=ref, note=_s(r.get("notes")))
    return out.result("keeper_json")


# --- NordPass / Proton Pass CSV (one typed row per item) -----------------------


def parse_nordpass_csv(text: str) -> ParseResult:
    # name,url,additional_urls,username,password,note,cardholdername,
    # cardnumber,cvc,pin,expirydate,zipcode,folder,full_name,phone_number,
    # email,address1,address2,city,country,state,type,custom_fields
    out = _Out()
    for r in _csv_rows(text, "nordpass_csv", {"name", "url", "username", "password"}):
        t = _g(r, "type").lower()
        if t == "folder":
            continue
        if t == "note":
            out.note(label=_g(r, "name"), note=_pw(r, "note"), folder=_g(r, "folder"))
        elif t in ("credit_card", "card") or (not t and _g(r, "cardnumber")):
            out.skip("payment card (not imported)")
        elif t == "identity" or (not t and _g(r, "full_name") and not _pw(r, "password")):
            out.skip("identity (no vault type for it)")
        elif t in ("", "password", "login"):
            uris = _split_urls(_g(r, "url")) + _split_urls(_g(r, "additional_urls"))
            out.login(label=_g(r, "name"), username=_g(r, "username", "email"),
                      password=_pw(r, "password"), uris=uris,
                      folder=_g(r, "folder"), note=_g(r, "note"))
        else:
            out.skip("unsupported item type")
    return out.result("nordpass_csv")


def parse_protonpass_csv(text: str) -> ParseResult:
    # type,name,url,email,username,password,note,totp,createTime,
    # modifyTime,vault
    out = _Out()
    for r in _csv_rows(text, "protonpass_csv", {"type", "name", "password"}):
        t = _g(r, "type").lower()
        if t == "login":
            out.login(label=_g(r, "name"), username=_g(r, "username", "email"),
                      password=_pw(r, "password"), totp=_g(r, "totp"),
                      uris=_split_urls(_g(r, "url")), folder=_g(r, "vault"),
                      note=_g(r, "note"))
        elif t == "note":
            out.note(label=_g(r, "name"), note=_pw(r, "note"), folder=_g(r, "vault"))
        elif t in ("creditcard", "credit_card"):
            out.skip("payment card (not imported)")
        elif t == "alias":
            out.skip("email alias (no vault type for it)")
        elif t == "identity":
            out.skip("identity (no vault type for it)")
        else:
            out.skip("unsupported item type")
    return out.result("protonpass_csv")


def parse_protonpass_json(data: dict) -> ParseResult:
    """Proton Pass unencrypted export (Settings > Export, PGP off): a .zip
    holding ``Proton Pass/data.json`` = {"encrypted": false, "vaults":
    {<id>: {"name", "items": [{"itemId", "state", "data": {"type",
    "metadata": {"name", "note"}, "content": {"itemEmail" | "username",
    "itemUsername", "password", "urls", "totpUri"}}}]}}}."""
    if data.get("encrypted") is True:
        raise _refused("protonpass")
    vaults = data.get("vaults")
    if not isinstance(vaults, dict):
        raise ImportRejected(_not_format_msg("protonpass_json"))
    out = _Out()
    count = 0
    for v in vaults.values():
        if not isinstance(v, dict):
            continue
        vname = _s(v.get("name"))
        for it in v.get("items") or []:
            count += 1
            if count > MAX_ITEMS:
                raise ImportRejected(f"That export has more than {MAX_ITEMS} items.")
            if not isinstance(it, dict):
                out.skip("unreadable item")
                continue
            if it.get("state") == 2:
                out.skip("in Proton Pass trash")
                continue
            d = it.get("data") or {}
            meta = d.get("metadata") or {}
            content = d.get("content") or {}
            t = _s(d.get("type")).lower()
            label, ref = _s(meta.get("name")), _s(it.get("itemId"))
            if t == "login":
                totp = _s(content.get("totpUri"))
                for xf in d.get("extraFields") or []:
                    if not totp and isinstance(xf, dict) and xf.get("type") == "totp":
                        totp = _s((xf.get("data") or {}).get("totpUri"))
                out.login(label=label,
                          username=_s(content.get("itemUsername") or content.get("username")
                                      or content.get("itemEmail")),
                          password=_s(content.get("password")) and str(content.get("password")),
                          totp=totp,
                          uris=[_s(u) for u in (content.get("urls") or [])],
                          folder=vname, ref=ref, note=_s(meta.get("note")))
            elif t == "note":
                out.note(label=label, note=_s(meta.get("note")), folder=vname, ref=ref)
            elif t == "creditcard":
                out.skip("payment card (not imported)")
            elif t == "alias":
                out.skip("email alias (no vault type for it)")
            elif t == "identity":
                out.skip("identity (no vault type for it)")
            else:
                out.skip("unsupported item type")
    return out.result("protonpass_json")


# --- Enpass ----------------------------------------------------------------------


def parse_enpass_json(data: dict) -> ParseResult:
    """Enpass (File > Export > .json): {"folders": [{"uuid","title"}],
    "items": [{"uuid","title","category","note","trashed","archived",
    "folders": [uuid], "fields": [{"type","label","value","deleted"}]}]}."""
    items = data.get("items")
    if not isinstance(items, list):
        raise ImportRejected(_not_format_msg("enpass_json"))
    if len(items) > MAX_ITEMS:
        raise ImportRejected(f"That export has more than {MAX_ITEMS} items.")
    folders = {_s(f.get("uuid")): _s(f.get("title"))
               for f in (data.get("folders") or []) if isinstance(f, dict)}
    out = _Out()
    for it in items:
        if not isinstance(it, dict):
            out.skip("unreadable item")
            continue
        if it.get("trashed"):
            out.skip("in Enpass trash")
            continue
        cat = _s(it.get("category")).lower()
        label, ref = _s(it.get("title")), _s(it.get("uuid"))
        fids = it.get("folders") or []
        folder = folders.get(_s(fids[0]), "") if fids else ""
        fields = [f for f in (it.get("fields") or [])
                  if isinstance(f, dict) and not f.get("deleted")]

        def first(*types: str) -> str:
            for t in types:
                for f in fields:
                    if _s(f.get("type")).lower() == t and f.get("value") not in (None, ""):
                        return str(f.get("value"))
            return ""

        if cat in ("login", "password", "computer", "uncategorized", ""):
            out.login(label=label, username=_s(first("username") or first("email")),
                      password=first("password"), totp=_s(first("totp")),
                      uris=[_s(f.get("value")) for f in fields
                            if _s(f.get("type")).lower() == "url"],
                      folder=folder, ref=ref, note=_s(it.get("note")))
        elif cat == "note":
            out.note(label=label, note=_s(it.get("note")), folder=folder, ref=ref)
        elif cat in ("creditcard", "finance"):
            out.skip("payment card or bank account (not imported)")
        elif cat in ("identity", "license", "travel", "misc"):
            out.skip("non-login item (no vault type for it)")
        else:
            out.skip("unsupported item type")
    return out.result("enpass_json")


# --- 1Password .1pux ---------------------------------------------------------------

_1P_LOGIN, _1P_CARD, _1P_NOTE, _1P_PASSWORD = "001", "002", "003", "005"


def parse_1pux_data(data: dict) -> ParseResult:
    """``export.data`` from a 1Password .1pux (File > Export > 1PUX):
    {"accounts": [{"vaults": [{"attrs": {"name"}, "items": [{"uuid",
    "state", "categoryUuid", "overview": {"title","url","urls"},
    "details": {"loginFields": [{"designation","value"}], "password",
    "notesPlain", "sections": [{"fields": [{"value": {"totp": ...}}]}]}}]}]}]}."""
    accounts = data.get("accounts")
    if not isinstance(accounts, list):
        raise ImportRejected(_not_format_msg("onepassword_1pux"))
    out = _Out()
    count = 0
    for acct in accounts:
        for vault in (acct or {}).get("vaults") or []:
            vname = _s(((vault or {}).get("attrs") or {}).get("name"))
            for it in (vault or {}).get("items") or []:
                count += 1
                if count > MAX_ITEMS:
                    raise ImportRejected(f"That export has more than {MAX_ITEMS} items.")
                if not isinstance(it, dict):
                    out.skip("unreadable item")
                    continue
                if _s(it.get("state")).lower() in ("archived", "deleted", "trashed"):
                    out.skip("archived in 1Password")
                    continue
                cat = _s(it.get("categoryUuid"))
                ov = it.get("overview") or {}
                det = it.get("details") or {}
                label, ref = _s(ov.get("title")), _s(it.get("uuid"))
                if cat in (_1P_LOGIN, _1P_PASSWORD):
                    user = pw = ""
                    for f in det.get("loginFields") or []:
                        if not isinstance(f, dict):
                            continue
                        des = _s(f.get("designation")).lower()
                        if des == "username" and not user:
                            user = _s(f.get("value"))
                        elif des == "password" and not pw:
                            pw = "" if f.get("value") is None else str(f.get("value"))
                    if not pw and det.get("password"):
                        pw = str(det.get("password"))
                    totp = ""
                    for sec in det.get("sections") or []:
                        for f in (sec or {}).get("fields") or []:
                            val = (f or {}).get("value") or {}
                            if isinstance(val, dict) and val.get("totp"):
                                totp = _s(val.get("totp"))
                                break
                        if totp:
                            break
                    uris = [_s((u or {}).get("url")) for u in (ov.get("urls") or [])
                            if isinstance(u, dict)]
                    if _s(ov.get("url")):
                        uris.insert(0, _s(ov.get("url")))
                    out.login(label=label, username=user, password=pw, totp=totp,
                              uris=uris, folder=vname, ref=ref,
                              note=_s(det.get("notesPlain")))
                elif cat == _1P_NOTE:
                    out.note(label=label, note=_s(det.get("notesPlain")),
                             folder=vname, ref=ref)
                elif cat == _1P_CARD:
                    out.skip("payment card (not imported)")
                else:
                    out.skip("non-login item (no vault type for it)")
    return out.result("onepassword_1pux")


# --- detection -------------------------------------------------------------------

# Ordered: most specific header signature first. Each rule is a predicate over
# the normalized header SET. A rule must not match another vendor's fixture;
# test_detect_table pins every fixture to exactly its parser.
_CSV_RULES: list[tuple[str, Any]] = [
    ("bitwarden_csv", lambda h: {"login_uri", "login_username", "login_password"} <= h),
    ("lastpass_csv", lambda h: {"url", "username", "password", "extra", "name", "grouping"} <= h),
    ("firefox_csv", lambda h: {"url", "username", "password", "httprealm", "formactionorigin"} <= h),
    ("protonpass_csv", lambda h: {"type", "name", "url", "username", "password", "totp"} <= h
        and bool(h & {"vault", "email", "createtime"})),
    ("nordpass_csv", lambda h: {"name", "url", "username", "password"} <= h
        and bool(h & {"cardnumber", "cardholdername", "additional_urls"})),
    ("dashlane_csv", lambda h: {"username", "title", "password", "url"} <= h
        and bool(h & {"username2", "otpsecret", "otpurl", "category"})),
    ("roboform_csv", lambda h: {"name", "login"} <= h and bool(h & {"pwd", "password"})
        and bool(h & {"matchurl", "rffieldsv2", "rf_fields"})),
    ("keepass_csv", lambda h: {"group", "title", "username", "password", "url"} <= h
        or {"account", "login name", "password", "web site"} <= h),
    ("keeper_csv", lambda h: {"title", "login", "password", "website address"} <= h),
    ("onepassword_csv", lambda h: {"title", "password"} <= h
        and bool(h & {"favorite", "archived", "tags", "website", "login username"})),
    ("apple_csv", lambda h: {"title", "url", "username", "password"} <= h),
    ("chromium_csv", lambda h: {"name", "url", "username", "password"} <= h
        and h <= {"name", "url", "username", "password", "note"}),
]


def _refuse_encrypted_bytes(data: bytes, name: str) -> None:
    if data[:4] == _KDBX_MAGIC or name.endswith((".kdbx", ".kdb")):
        raise _refused("keepass")
    if name.endswith((".opvault", ".agilekeychain")):
        raise _refused("1password")
    if name.endswith(".dash"):
        raise _refused("dashlane")
    head = data[:64].lstrip()
    if head.startswith(b"-----BEGIN PGP") or name.endswith((".pgp", ".gpg")):
        raise _refused("protonpass")


def detect_format(data: bytes, filename: str = "") -> str:
    """The MANAGERS key for an upload. Raises ImportRejected for encrypted
    exports (per-vendor message) and files no rule recognizes."""
    name = (filename or "").strip().lower()
    _refuse_encrypted_bytes(data, name)
    if data[:4] == _ZIP_MAGIC:
        zf = _zip_open(data)
        names = [i.filename.replace("\\", "/").lower() for i in zf.infolist()]
        bases = {n.rsplit("/", 1)[-1] for n in names}
        if any(n.endswith((".pgp", ".gpg")) for n in names):
            raise _refused("protonpass")
        if "export.data" in bases:
            return "onepassword_1pux"
        if any(n.endswith(".opvault/") or "/profile.js" in n for n in names):
            raise _refused("1password")
        if "credentials.csv" in bases:
            return "dashlane_zip"
        if "data.json" in bases:
            return "protonpass_json"
        raise ImportRejected(NOT_AN_EXPORT_MSG)
    if name.endswith(".1pux"):
        raise ImportRejected(NOT_AN_EXPORT_MSG)
    text = _decode(data)
    if not text.strip():
        raise ImportRejected("The uploaded file is empty.")
    if text.lstrip()[:1] in ("{", "["):
        try:
            doc = json.loads(text)
        except ValueError:
            raise ImportRejected(NOT_AN_EXPORT_MSG) from None
        return _detect_json(doc)
    h = set(_header(text)) - {""}
    for key, rule in _CSV_RULES:
        if rule(h):
            return key
    if "keeper" in name:
        return "keeper_csv"
    raise ImportRejected(NOT_AN_EXPORT_MSG)


def _detect_json(doc: Any) -> str:
    if not isinstance(doc, dict):
        raise ImportRejected(NOT_AN_EXPORT_MSG)
    if "accounts" in doc:
        return "onepassword_1pux"
    if isinstance(doc.get("vaults"), dict):
        if doc.get("encrypted") is True:
            raise _refused("protonpass")
        return "protonpass_json"
    if isinstance(doc.get("records"), list):
        return "keeper_json"
    items = doc.get("items")
    if isinstance(items, list):
        first = next((i for i in items if isinstance(i, dict)), {})
        if "category" in first and "fields" in first:
            return "enpass_json"
        return "bitwarden_json"
    if doc.get("encrypted") is True or "encKeyValidation_DO_NOT_EDIT" in doc:
        raise _refused("bitwarden")
    raise ImportRejected(NOT_AN_EXPORT_MSG)


def _json_doc(data: bytes, fmt: str) -> Any:
    try:
        return json.loads(_decode(data))
    except ValueError:
        raise ImportRejected(_not_format_msg(fmt)) from None


def _zip_or_json(data: bytes, fmt: str, member: str) -> dict:
    """A zip export's JSON member, or the same JSON uploaded bare."""
    if data[:4] == _ZIP_MAGIC:
        zf = _zip_open(data)
        if any(i.filename.lower().endswith((".pgp", ".gpg")) for i in zf.infolist()):
            raise _refused("protonpass")
        info = _zip_find(zf, member)
        if info is None:
            raise ImportRejected(_not_format_msg(fmt))
        text = _zip_text(zf, info)
        try:
            doc = json.loads(text)
        except ValueError:
            raise ImportRejected(_not_format_msg(fmt)) from None
    else:
        doc = _json_doc(data, fmt)
    if not isinstance(doc, dict):
        raise ImportRejected(_not_format_msg(fmt))
    return doc


def _lastpass_csv(data: bytes) -> ParseResult:
    text = _decode(data)
    if text.lstrip().startswith(("{", "[")):
        raise ImportRejected(NOT_LASTPASS_MSG)
    return parse_lastpass_csv(text)


_PARSERS: dict[str, Any] = {
    "bitwarden_json": lambda d: parse_json(_decode(d)),
    "bitwarden_csv": lambda d: parse_csv(_decode(d)),
    "lastpass_csv": _lastpass_csv,
    **{k: (lambda d, _k=k: _parse_simple_csv(_decode(d), _k)) for k in _SIMPLE_CSV},
    "onepassword_1pux": lambda d: parse_1pux_data(_zip_or_json(d, "onepassword_1pux", "export.data")),
    "dashlane_csv": lambda d: parse_dashlane_csv(_decode(d)),
    "dashlane_zip": parse_dashlane_zip,
    "keeper_csv": lambda d: parse_keeper_csv(_decode(d)),
    "keeper_json": lambda d: parse_keeper_json(_zip_or_json(d, "keeper_json", "export.json")),
    "nordpass_csv": lambda d: parse_nordpass_csv(_decode(d)),
    "protonpass_csv": lambda d: parse_protonpass_csv(_decode(d)),
    "protonpass_json": lambda d: parse_protonpass_json(_zip_or_json(d, "protonpass_json", "data.json")),
    "enpass_json": lambda d: parse_enpass_json(_zip_or_json(d, "enpass_json", "export.json")),
}
assert set(_PARSERS) == set(MANAGERS), set(MANAGERS) ^ set(_PARSERS)

# Values the "Exported from" override accepts: auto, the two vendor-level
# picks the Bitwarden/LastPass lanes shipped, and every MANAGERS key.
FORMATS = ("auto", SOURCE, LASTPASS, *MANAGERS)
NOT_A_CHOICE_MSG = ("Pick your password manager from the \"Exported from\" "
                    "menu, or leave it on Auto-detect.")


def parse_export(data: bytes, fmt: str = "auto", filename: str = "") -> ParseResult:
    """Parse an uploaded password-manager export.

    ``fmt`` is ``auto`` (detected from the file's bytes, header row and
    extension), ``bitwarden``, ``lastpass`` or a MANAGERS key from the
    override menu. Encrypted exports are refused whatever ``fmt`` says, and a
    file that doesn't match the picked format is refused, never guessed."""
    fmt = (fmt or "auto").strip().lower()
    if fmt not in FORMATS:
        raise ImportRejected(NOT_A_CHOICE_MSG)
    if not data or not data.strip():
        raise ImportRejected("The uploaded file is empty.")
    _refuse_encrypted_bytes(data, (filename or "").strip().lower())
    if fmt == "auto":
        key = detect_format(data, filename)
    elif fmt == SOURCE:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ImportRejected(NOT_BITWARDEN_MSG) from None
        key = "bitwarden_json" if text.lstrip().startswith("{") else "bitwarden_csv"
    elif fmt == LASTPASS:
        key = "lastpass_csv"
    else:
        key = fmt
    result = _PARSERS[key](data)
    result.fmt = key
    result.source = MANAGERS[key].source
    return result


# ---------------------------------------------------------------------------
# Merge into the vault
# ---------------------------------------------------------------------------


@dataclass
class ImportReport:
    added: list[dict[str, str]] = field(default_factory=list)
    updated: list[dict[str, str]] = field(default_factory=list)
    unchanged: list[dict[str, str]] = field(default_factory=list)
    skipped: Counter = field(default_factory=Counter)
    warnings: Counter = field(default_factory=Counter)
    fmt: str = ""

    @property
    def source_label(self) -> str:
        f = MANAGERS.get(self.fmt)
        return f.label if f else ""

    def counts(self) -> dict[str, int]:
        return {"added": len(self.added), "updated": len(self.updated),
                "unchanged": len(self.unchanged),
                "skipped": sum(self.skipped.values())}


def _row(item: ImportItem) -> dict[str, str]:
    """The ONLY per-item shape the summary carries: no secret values."""
    detail = item.username
    if item.kind == _vault.KIND_CARD:
        detail = f"ending {item.card_number[-4:]}" if item.card_number else ""
    return {"label": item.label, "kind": item.kind, "detail": detail}


def _entry_hosts(e: dict[str, Any]) -> set[str]:
    hosts = set()
    for u in [e.get("url") or "", *(e.get("urls") or [])]:
        h = _vault._host_of(str(u)) if u else ""
        if h:
            hosts.add(h)
    return hosts


def _norm_month(v: Any) -> str:
    s = _s(v)
    return str(int(s)) if s.isdigit() else s


def _norm_year(v: Any) -> str:
    s = _s(v)
    return s[-2:] if s.isdigit() else s


def _matches(item: ImportItem, e: dict[str, Any]) -> bool:
    """Natural-key match (used when no Bitwarden item id matched)."""
    if e.get("kind") != item.kind:
        return False
    if item.kind == _vault.KIND_LOGIN:
        if _s(e.get("username")).lower() != item.username.lower():
            return False
        hosts = _entry_hosts(e)
        mine = {o.split("://", 1)[1] for o in item.origins}
        if mine or hosts:
            return bool(mine & hosts)
        return _s(e.get("label")).lower() == item.label.lower()
    if item.kind == _vault.KIND_CARD:
        return (e.get("last4") == item.card_number[-4:]
                and _norm_month(e.get("exp_month")) == _norm_month(item.exp_month)
                and _norm_year(e.get("exp_year")) == _norm_year(item.exp_year))
    return _s(e.get("label")).lower() == item.label.lower()


def import_items(items: list[ImportItem], owner: str, *,
                 owner_is_primary: bool = False,
                 skipped: Counter | None = None,
                 source: str = SOURCE) -> ImportReport:
    """Write ``items`` into ``owner``'s part of the vault. Never deletes and
    never reads or writes another owner's entry."""
    owner = (owner or "").strip().lower()
    if not owner:
        raise _vault.VaultError("an import needs a signed-in owner")
    report = ImportReport(skipped=Counter(skipped or {}))
    # The candidate set: THIS owner's entries only. Re-checked with owned_by
    # so a widened list_entries can never hand us someone else's entry.
    mine = [
        e for e in _vault.list_entries(owner=owner, owner_is_primary=owner_is_primary)
        if _vault.owned_by(e, owner, owner_is_primary=owner_is_primary)
    ]
    meta = _vault.import_meta(owner, owner_is_primary=owner_is_primary)
    by_ref = {
        m["ref"]: eid for eid, m in meta.items()
        if m["ref"] and m["source"] == source
    }
    by_id = {str(e["id"]): e for e in mine}
    claimed: set[str] = set()

    for item in items:
        for w in item.warnings:
            report.warnings[w] += 1
        target = None
        if item.ref and by_ref.get(item.ref) in by_id:
            cand = by_id[by_ref[item.ref]]
            if cand.get("kind") == item.kind and str(cand["id"]) not in claimed:
                target = cand
        if target is None:
            target = next((e for e in mine if str(e["id"]) not in claimed
                           and _matches(item, e)), None)
        fp = item.fingerprint()
        stamp = {"import_source": source, "import_fp": fp,
                 "folder": item.folder}
        if target is None:
            first = item.origins[0] if item.origins else ""
            created = _vault.add_entry(
                item.label, item.kind, owner=owner, url=first,
                username=item.username, password=item.password,
                totp_secret=item.totp_secret, card_number=item.card_number,
                brand=item.brand, exp_month=item.exp_month,
                exp_year=item.exp_year, cvv=item.cvv,
                cardholder=item.cardholder, note=item.note,
            )
            eid = str(created["id"])
            extra = {"note": item.note} if item.kind == _vault.KIND_LOGIN and item.note else {}
            _vault.update_entry(eid, import_ref=item.ref, **stamp, **extra)
            for origin in item.origins[1:]:
                _vault.add_site(eid, origin)
            claimed.add(eid)
            report.added.append(_row(item))
            continue

        eid = str(target["id"])
        claimed.add(eid)
        if not _vault.owned_by(target, owner, owner_is_primary=owner_is_primary):
            raise _vault.VaultError("refusing to touch an entry the importer does not own")
        changed = False
        fields: dict[str, Any] = {}
        if meta.get(eid, {}).get("fp") != fp:
            # Bitwarden's values differ from what was last imported (or this
            # entry was never imported): write the non-empty ones. A blank in
            # the export never wipes a value already stored here.
            fields.update({k: v for k, v in item.secret_fields().items() if v})
            changed = bool(fields)
        if item.kind != _vault.KIND_CARD and item.origins and not _s(target.get("url")):
            fields["url"] = item.origins[0]
            changed = True
        if item.kind == _vault.KIND_LOGIN:
            known = _entry_hosts(target)
            if fields.get("url"):
                known.add(_vault._host_of(fields["url"]))
            for origin in item.origins:
                if origin.split("://", 1)[1] not in known:
                    _, added = _vault.add_site(eid, origin)
                    changed = changed or added
        ref = item.ref or meta.get(eid, {}).get("ref", "")
        if changed or meta.get(eid) != {"source": source, "ref": ref, "fp": fp}:
            _vault.update_entry(eid, import_ref=ref, **stamp, **fields)
        (report.updated if changed else report.unchanged).append(_row(item))
    return report


def import_export(data: bytes, owner: str, *, owner_is_primary: bool = False,
                  fmt: str = "auto", filename: str = "") -> ImportReport:
    """Parse + merge in one call (what the /vault/import route runs)."""
    parsed = parse_export(data, fmt, filename)
    report = import_items(parsed.items, owner, owner_is_primary=owner_is_primary,
                          skipped=parsed.skipped, source=parsed.source)
    report.fmt = parsed.fmt
    return report
