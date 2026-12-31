"""Text Neo: one-tap SMS setup over Twilio.

US carriers block application texts from a 10-digit number unless the
business (BRAND) and what the texts are for (CAMPAIGN) are registered with The
Campaign Registry (A2P 10DLC). Unregistered sends fail with error 30034. This
module turns that multi-step registration into one "Turn on" button:

  not_connected      no Twilio credentials Neo can read
  connected          credentials work; nothing started
  needs_registration "Turn on" was tapped, but a registration fact (the EIN,
                     most often) is still missing: the UI asks only for those
  awaiting_approval  the exact fee quote is sitting as a decision card in
                     front of the super admin. NOTHING has been created at
                     Twilio and NOTHING has been charged
  submitting         approval recorded; the Twilio objects are being created
  submitted          brand / campaign under carrier review (Twilio's status
                     is shown verbatim)
  live               campaign VERIFIED: replies by text are switched on
  rejected           Twilio refused the brand or campaign (reason shown)

THE MONEY RULE. Nothing here creates a billable Twilio object until a super
admin has APPROVED the decision card carrying the exact fee quote, and the
approval is pinned to that quote: the card's question embeds the quote's hash,
and ``advance`` re-hashes the stored quote and refuses unless the approved
card names the SAME hash and was decided by a super admin. Change one cent of
the quote and the old approval no longer counts.

IDEMPOTENCY. The setup lives in one row with a version column; every state
change is a compare-and-swap on that version, so two ticks (or two taps)
cannot both claim the submit. Every created Twilio SID is saved the moment it
exists and a resumed submit skips whatever already has one; the two billable
objects (brand, campaign) are additionally looked up at Twilio before being
created, so even a crash between "create" and "save" cannot pay twice.

Twilio is reached with plain REST (urllib): the web app's venv has no
``twilio`` package. Tests swap :data:`_adapter_factory` for a fake and never
touch the network; :func:`_http` refuses outright under pytest.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time
from base64 import b64encode
from typing import Any, Callable
from urllib.parse import urlencode

from neo.core.db_telemetry import connect as _db_connect

log = logging.getLogger("neo.sms_setup")

STATES = ("not_connected", "connected", "needs_registration", "awaiting_approval",
          "submitting", "submitted", "live", "rejected")
# Stored states: the first three are derived live from credentials + facts.
_STORED = ("idle", "needs_registration", "awaiting_approval", "submitting",
           "submitted", "live", "rejected")

INBOUND_PATH = "/api/sms/inbound"
POLL_EVERY_SECS = 600          # carrier review takes hours to days
CONNECTION_CACHE_SECS = 300

# ---------------------------------------------------------------------------
# Fees. Twilio has no pricing API for A2P registration fees, so these are
# Twilio's PUBLISHED fees, labelled with where and when they were read. A
# change here changes the quote hash, which voids any earlier approval.
# ---------------------------------------------------------------------------

FEES_READ_ON = "2026-12-20"
FEE_SOURCES = (
    "https://www.twilio.com/docs/trust-hub/registrations/a2p-10dlc-brand",
    "https://support.twilio.com/hc/en-us/articles/1260803965530",
    "https://www.twilio.com/en-us/sms/pricing/us",
)
FEE_BRAND = {"id": "brand_registration", "label": "Brand registration (The Campaign "
             "Registry), Low-Volume Standard brand", "usd": 4.50, "kind": "one_time"}
FEE_CAMPAIGN_VETTING = {"id": "campaign_vetting", "label": "Campaign vetting, per "
                        "submission", "usd": 15.00, "kind": "one_time"}
FEE_CAMPAIGN_MONTHLY = {"id": "campaign_monthly", "label": "Low-volume mixed campaign",
                        "usd": 1.50, "kind": "monthly"}
FEE_PER_SEGMENT = {"id": "per_message", "label": "Each SMS segment sent or received "
                   "(plus carrier pass-through fees)", "usd": 0.0083, "kind": "per_message"}
FEE_NOT_CHARGED = ("Secondary vetting ($41.50) is skipped: a Low-Volume Standard brand "
                   "doesn't need it. The phone number itself ($1.15/month) is already "
                   "being paid for voice.")

# A2P policy SIDs are Twilio constants (Trust Hub docs).
SECONDARY_PROFILE_POLICY = "RNdfbf3fae0e1107f8aded0e7cead80bf5"
A2P_PROFILE_POLICY = "RNb0d4771c2c98518d916a3d4cd70a8f8b"

USE_CASE = "LOW_VOLUME"
CAMPAIGN_DESCRIPTION = (
    "Conversational and account notification messages between {brand}'s AI "
    "assistant (Neo) and opted-in {brand} employees. An employee texts Neo from "
    "the mobile number they verified in their own Neo account; Neo replies to "
    "that request. Neo never texts anyone who has not opted in.")
MESSAGE_FLOW = (
    "Employees opt in inside the {brand} Neo web app: Settings > Phone, where "
    "they add their own mobile number and confirm it with a one-time code sent "
    "to that number. Only verified numbers can text Neo or receive its "
    "replies. Texting STOP opts out at any time; HELP returns contact "
    "information.")
SAMPLE_MESSAGES = (
    "Neo: Your 2pm with the design team moved to 3pm today. Reply here if "
    "you want me to tell them you can't make it.",
    "Neo: Done - I drafted the reply to Acme's renewal email. Open it here to "
    "review and send: https://neo.example.com/app/tasks/123",
)

FIELD_LABELS = {
    "org_legal_name": "Legal business name",
    "sms_brand_dba": "Brand name (DBA)",
    "sms_ein": "EIN (US Tax ID)",
    "sms_business_phone": "Business phone",
    "sms_address_street": "Street address",
    "sms_address_city": "City",
    "sms_address_region": "State",
    "sms_address_postal": "ZIP",
    "sms_website": "Website",
    "sms_contact_title": "Your job title",
    "sms_contact_phone": "Your phone",
}
REQUIRED_FIELDS = tuple(FIELD_LABELS)


class SmsSetupError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, extra: dict | None = None):
        super().__init__(message)
        self.code, self.status, self.extra = code, status, dict(extra or {})


# ---------------------------------------------------------------------------
# Storage: one row (state machine) + inbound idempotency + per-user threads
# ---------------------------------------------------------------------------

def _db_path() -> str:
    from neo.domain import org_apps  # noqa: WPS433
    return str(org_apps._db_path())  # noqa: SLF001


def _conn() -> sqlite3.Connection:
    conn = _db_connect(_db_path(), timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS sms_setup ("
                 " id INTEGER PRIMARY KEY CHECK (id = 1),"
                 " state TEXT NOT NULL, data TEXT NOT NULL,"
                 " version INTEGER NOT NULL, updated_at INTEGER NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS sms_inbound ("
                 " sid TEXT PRIMARY KEY, sender TEXT, email TEXT,"
                 " task_number INTEGER, received_at INTEGER NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS sms_threads ("
                 " email TEXT PRIMARY KEY, task_number INTEGER NOT NULL,"
                 " last_at INTEGER NOT NULL)")
    conn.execute("INSERT OR IGNORE INTO sms_setup (id, state, data, version, updated_at)"
                 " VALUES (1, 'idle', '{}', 0, ?)", (int(time.time()),))
    conn.commit()
    return conn


def load() -> dict:
    conn = _conn()
    try:
        r = conn.execute("SELECT state, data, version, updated_at FROM sms_setup"
                         " WHERE id = 1").fetchone()
    finally:
        conn.close()
    try:
        data = json.loads(r["data"] or "{}")
    except ValueError:
        data = {}
    return {"state": r["state"], "data": data, "version": int(r["version"]),
            "updated_at": int(r["updated_at"])}


def _cas(row: dict, state: str, data: dict) -> dict | None:
    """Move from ``row`` (as loaded) to ``state``/``data`` only if nobody else
    moved first. Returns the new row, or None when we lost the race."""
    if state not in _STORED:
        raise ValueError(state)
    now = int(time.time())
    conn = _conn()
    try:
        cur = conn.execute(
            "UPDATE sms_setup SET state = ?, data = ?, version = version + 1,"
            " updated_at = ? WHERE id = 1 AND version = ?",
            (state, json.dumps(data, sort_keys=True), now, int(row["version"])))
        conn.commit()
        if cur.rowcount != 1:
            return None
    finally:
        conn.close()
    return {"state": state, "data": data, "version": int(row["version"]) + 1,
            "updated_at": now}


def claim_inbound(sid: str, sender: str) -> bool:
    """True the FIRST time a MessageSid is seen. Twilio retries a webhook it
    didn't get a 200 for; a retry must not start a second turn."""
    if not sid:
        return False
    conn = _conn()
    try:
        cur = conn.execute("INSERT OR IGNORE INTO sms_inbound (sid, sender, received_at)"
                           " VALUES (?, ?, ?)", (sid, sender, int(time.time())))
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def note_inbound(sid: str, email: str | None, task_number: int | None) -> None:
    conn = _conn()
    try:
        conn.execute("UPDATE sms_inbound SET email = ?, task_number = ? WHERE sid = ?",
                     (email, task_number, sid))
        conn.commit()
    finally:
        conn.close()


THREAD_REUSE_SECS = 12 * 3600


def thread_for(email: str, *, now: int | None = None) -> int | None:
    """The person's recent SMS thread (texted within 12h), else None."""
    now = int(now or time.time())
    conn = _conn()
    try:
        r = conn.execute("SELECT task_number, last_at FROM sms_threads WHERE email = ?",
                         (email,)).fetchone()
    finally:
        conn.close()
    if r and now - int(r["last_at"]) < THREAD_REUSE_SECS:
        return int(r["task_number"])
    return None


def remember_thread(email: str, task_number: int, *, now: int | None = None) -> None:
    conn = _conn()
    try:
        conn.execute("INSERT INTO sms_threads (email, task_number, last_at) VALUES (?, ?, ?)"
                     " ON CONFLICT(email) DO UPDATE SET task_number = excluded.task_number,"
                     " last_at = excluded.last_at",
                     (email, int(task_number), int(now or time.time())))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Credentials (read-only; never logged, never returned)
# ---------------------------------------------------------------------------

def _creds() -> tuple[str, str]:
    sid = (os.environ.get("TWILIO_ACCOUNT_SID") or "").strip()
    tok = (os.environ.get("TWILIO_AUTH_TOKEN") or "").strip()
    if sid and tok:
        return sid, tok
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return sid, tok  # a test never reads the deployment's real .env
    try:
        from dotenv import dotenv_values  # noqa: WPS433
        from neo.core import paths as _paths  # noqa: WPS433
        vals = dotenv_values(str(_paths.env_file()), interpolate=False)
        sid = sid or (vals.get("TWILIO_ACCOUNT_SID") or "").strip()
        tok = tok or (vals.get("TWILIO_AUTH_TOKEN") or "").strip()
    except Exception:  # noqa: BLE001 — unreadable = not connected
        pass
    return sid, tok


def auth_token() -> str:
    return _creds()[1]


def sms_number() -> str:
    from neo.core import org_config  # noqa: WPS433
    from neo.channels.voice import phone_auth  # noqa: WPS433
    raw = (org_config.get("sms_number", "") or "").strip() or \
        org_config.env_or("voice_from_number", "TWILIO_PHONE_NUMBER")
    return phone_auth.normalize(raw) or ""


# ---------------------------------------------------------------------------
# Twilio adapter: the ONLY code that talks to Twilio's registration APIs
# ---------------------------------------------------------------------------

def _http(method: str, url: str, sid: str, token: str, data: dict | list | None = None,
          timeout: float = 25.0) -> dict:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError("sms_setup: real Twilio call attempted under pytest")
    import urllib.request  # noqa: WPS433
    body = urlencode(data, doseq=True).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method, headers={
        "Authorization": "Basic " + b64encode(f"{sid}:{token}".encode()).decode(),
        **({"Content-Type": "application/x-www-form-urlencoded"} if body else {}),
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw or b"{}")


class TwilioA2P:
    API = "https://api.twilio.com/2010-04-01"
    TRUST = "https://trusthub.twilio.com/v1"
    MSG = "https://messaging.twilio.com/v1"

    def __init__(self, sid: str, token: str):
        self.sid, self.token = sid, token

    def _get(self, url: str) -> dict:
        return _http("GET", url, self.sid, self.token)

    def _post(self, url: str, data: dict | list) -> dict:
        return _http("POST", url, self.sid, self.token, data)

    # -- reads ------------------------------------------------------------
    def check(self, number: str) -> dict:
        """Can these credentials see the account and own ``number``?"""
        acct = self._get(f"{self.API}/Accounts/{self.sid}.json")
        if str(acct.get("status") or "") not in ("active", ""):
            return {"ok": False, "error": f"Twilio account status is {acct.get('status')}"}
        if not number:
            return {"ok": False, "error": "No Neo phone number is configured."}
        nums = self._get(f"{self.API}/Accounts/{self.sid}/IncomingPhoneNumbers.json?"
                         + urlencode({"PhoneNumber": number}))
        rows = nums.get("incoming_phone_numbers") or []
        if not rows:
            return {"ok": False, "error": f"{number} isn't on this Twilio account."}
        n = rows[0]
        return {"ok": True, "number": number, "number_sid": n.get("sid"),
                "sms_url": n.get("sms_url") or ""}

    def brand_status(self, brand_sid: str) -> dict:
        b = self._get(f"{self.MSG}/a2p/BrandRegistrations/{brand_sid}")
        return {"status": str(b.get("status") or "").upper(),
                "reason": str(b.get("failure_reason") or "")}

    def campaign_status(self, service_sid: str, campaign_sid: str) -> dict:
        c = self._get(f"{self.MSG}/Services/{service_sid}/Compliance/Usa2p/{campaign_sid}")
        errs = c.get("errors") or []
        reason = "; ".join(str(e.get("description") or e) for e in errs if e) if \
            isinstance(errs, list) else str(errs)
        return {"status": str(c.get("campaign_status") or "").upper(), "reason": reason}

    def find_brand(self, customer_profile_sid: str) -> str:
        page = self._get(f"{self.MSG}/a2p/BrandRegistrations?PageSize=50")
        for b in page.get("data") or page.get("brand_registrations") or []:
            if b.get("customer_profile_bundle_sid") == customer_profile_sid:
                return str(b.get("sid") or "")
        return ""

    def find_campaign(self, service_sid: str) -> str:
        page = self._get(f"{self.MSG}/Services/{service_sid}/Compliance/Usa2p")
        for c in page.get("compliance") or page.get("data") or []:
            return str(c.get("sid") or "")
        return ""

    # -- writes (only ever reached from _submit, after the approval) -------
    def create_customer_profile(self, f: dict) -> str:
        cp = self._post(f"{self.TRUST}/CustomerProfiles", {
            "FriendlyName": f"{f['legal_name']} (Neo SMS)", "Email": f["contact_email"],
            "PolicySid": SECONDARY_PROFILE_POLICY})["sid"]
        info = self._post(f"{self.TRUST}/EndUsers", {
            "FriendlyName": f"{f['legal_name']} business info",
            "Type": "customer_profile_business_information",
            "Attributes": json.dumps({
                "business_name": f["legal_name"], "business_identity": "direct_customer",
                "business_type": "Limited Liability Corporation",
                "business_industry": f["industry"],
                "business_registration_identifier": "EIN",
                "business_registration_number": f["ein"],
                "business_regions_of_operation": "USA_AND_CANADA",
                "website_url": f["website"], "social_media_profile_urls": ""})})["sid"]
        rep = self._post(f"{self.TRUST}/EndUsers", {
            "FriendlyName": f"{f['contact_name']} (authorized rep)",
            "Type": "authorized_representative_1",
            "Attributes": json.dumps({
                "first_name": f["contact_first"], "last_name": f["contact_last"],
                "email": f["contact_email"], "phone_number": f["contact_phone"],
                "business_title": f["contact_title"], "job_position": "Other"})})["sid"]
        addr = self._post(f"{self.API}/Accounts/{self.sid}/Addresses.json", {
            "CustomerName": f["legal_name"], "Street": f["street"], "City": f["city"],
            "Region": f["region"], "PostalCode": f["postal"], "IsoCountry": "US"})["sid"]
        doc = self._post(f"{self.TRUST}/SupportingDocuments", {
            "FriendlyName": f"{f['legal_name']} address", "Type": "customer_profile_address",
            "Attributes": json.dumps({"address_sids": addr})})["sid"]
        for obj in (info, rep, doc):
            self._post(f"{self.TRUST}/CustomerProfiles/{cp}/EntityAssignments", {"ObjectSid": obj})
        self._post(f"{self.TRUST}/CustomerProfiles/{cp}/Evaluations",
                   {"PolicySid": SECONDARY_PROFILE_POLICY})
        self._post(f"{self.TRUST}/CustomerProfiles/{cp}", {"Status": "pending-review"})
        return cp

    def create_trust_product(self, f: dict, customer_profile_sid: str) -> str:
        tp = self._post(f"{self.TRUST}/TrustProducts", {
            "FriendlyName": f"{f['legal_name']} A2P (Neo SMS)", "Email": f["contact_email"],
            "PolicySid": A2P_PROFILE_POLICY})["sid"]
        eu = self._post(f"{self.TRUST}/EndUsers", {
            "FriendlyName": f"{f['legal_name']} A2P profile",
            "Type": "us_a2p_messaging_profile_information",
            "Attributes": json.dumps({"company_type": "private"})})["sid"]
        for obj in (eu, customer_profile_sid):
            self._post(f"{self.TRUST}/TrustProducts/{tp}/EntityAssignments", {"ObjectSid": obj})
        self._post(f"{self.TRUST}/TrustProducts/{tp}/Evaluations", {"PolicySid": A2P_PROFILE_POLICY})
        self._post(f"{self.TRUST}/TrustProducts/{tp}", {"Status": "pending-review"})
        return tp

    def create_brand(self, customer_profile_sid: str, trust_product_sid: str) -> str:
        return self._post(f"{self.MSG}/a2p/BrandRegistrations", {
            "CustomerProfileBundleSid": customer_profile_sid,
            "A2PProfileBundleSid": trust_product_sid,
            "SkipAutomaticSecVet": "true"})["sid"]

    def create_service(self, f: dict, inbound_url: str) -> str:
        return self._post(f"{self.MSG}/Services", {
            "FriendlyName": f"{f['brand']} Neo SMS", "InboundRequestUrl": inbound_url,
            "InboundMethod": "POST", "UseInboundWebhookOnNumber": "false"})["sid"]

    def attach_number(self, service_sid: str, number_sid: str) -> None:
        self._post(f"{self.MSG}/Services/{service_sid}/PhoneNumbers",
                   {"PhoneNumberSid": number_sid})

    def create_campaign(self, service_sid: str, brand_sid: str, f: dict) -> str:
        data: list = [
            ("BrandRegistrationSid", brand_sid),
            ("Description", CAMPAIGN_DESCRIPTION.format(brand=f["brand"])),
            ("MessageFlow", MESSAGE_FLOW.format(brand=f["brand"])),
            ("UsAppToPersonUsecase", USE_CASE),
            ("HasEmbeddedLinks", "true"), ("HasEmbeddedPhone", "false"),
        ]
        data += [("MessageSamples", s) for s in SAMPLE_MESSAGES]
        return self._post(f"{self.MSG}/Services/{service_sid}/Compliance/Usa2p", data)["sid"]


def _default_adapter():
    sid, tok = _creds()
    return TwilioA2P(sid, tok) if sid and tok else None


# Tests replace this with a fake. Production: REST with the deployment's creds.
_adapter_factory: Callable[[], Any] = _default_adapter


# ---------------------------------------------------------------------------
# Registration facts + quote
# ---------------------------------------------------------------------------

def _org(key: str) -> str:
    from neo.core import org_config  # noqa: WPS433
    try:
        return str(org_config.get(key, "") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def registration_facts(actor: str) -> dict:
    """Everything the brand + campaign need, from org config and the actor's
    own user record. Never invents a value: a blank stays blank."""
    from neo.domain import org_people  # noqa: WPS433
    name = ""
    try:
        name = org_people.display_name(actor, first=False) or ""
    except Exception:  # noqa: BLE001
        pass
    first, _, last = name.partition(" ")
    values = {k: _org(k) for k in REQUIRED_FIELDS}
    return {
        "values": values,
        "legal_name": values["org_legal_name"],
        "brand": values["sms_brand_dba"] or _org("org_name") or values["org_legal_name"],
        "ein": values["sms_ein"], "industry": (_org("sms_industry") or "TECHNOLOGY").upper(),
        "phone": values["sms_business_phone"], "street": values["sms_address_street"],
        "city": values["sms_address_city"], "region": values["sms_address_region"],
        "postal": values["sms_address_postal"], "website": values["sms_website"],
        "contact_email": actor, "contact_name": name or actor,
        "contact_first": first or name, "contact_last": last or first,
        "contact_title": values["sms_contact_title"],
        "contact_phone": values["sms_contact_phone"],
    }


def missing_fields(facts: dict) -> list[str]:
    return [k for k in REQUIRED_FIELDS if not facts["values"].get(k)]


def build_quote(data: dict) -> dict:
    """The charges an approval would authorise, given what already exists at
    Twilio (a brand that was already paid for is not charged again)."""
    sids = data.get("sids") or {}
    one_time = []
    if not sids.get("brand"):
        one_time.append(dict(FEE_BRAND))
    one_time.append(dict(FEE_CAMPAIGN_VETTING))
    return {
        "currency": "USD",
        "one_time": one_time,
        "monthly": [dict(FEE_CAMPAIGN_MONTHLY)],
        "usage": [dict(FEE_PER_SEGMENT)],
        "one_time_total": round(sum(f["usd"] for f in one_time), 2),
        "monthly_total": FEE_CAMPAIGN_MONTHLY["usd"],
        "not_charged": FEE_NOT_CHARGED,
        "source": "Twilio's published fees (not readable from Twilio's API)",
        "read_on": FEES_READ_ON, "sources": list(FEE_SOURCES),
    }


def quote_hash(quote: dict) -> str:
    return hashlib.sha256(json.dumps(quote, sort_keys=True).encode()).hexdigest()


def _money(usd: float) -> str:
    return f"${usd:,.2f}" if usd >= 0.1 else f"${usd:.4f}"


def quote_question(quote: dict, facts: dict, number: str) -> str:
    qh = quote_hash(quote)[:12]
    one = "; ".join(f"{f['label']} {_money(f['usd'])}" for f in quote["one_time"])
    mon = "; ".join(f"{f['label']} {_money(f['usd'])}/month" for f in quote["monthly"])
    use = "; ".join(f"{f['label']} {_money(f['usd'])}" for f in quote["usage"])
    return (f"Approve Twilio charges to turn on texting for {number} "
            f"({facts['legal_name']}, DBA {facts['brand']})? "
            f"One-time: {one} (total {_money(quote['one_time_total'])}). "
            f"Monthly: {mon}. Usage: {use}. "
            f"{quote['source']}, read {quote['read_on']}. "
            f"Approving lets Neo register the A2P brand and campaign for exactly "
            f"this quote [quote {qh}].")[:1000]


# ---------------------------------------------------------------------------
# Status (what the Settings section renders)
# ---------------------------------------------------------------------------

_conn_cache: dict = {"at": 0.0, "result": None}


def check_connection(*, fresh: bool = False) -> dict:
    now = time.monotonic()
    if not fresh and _conn_cache["result"] is not None and \
            now - _conn_cache["at"] < CONNECTION_CACHE_SECS:
        return _conn_cache["result"]
    adapter = _adapter_factory()
    if adapter is None:
        res = {"ok": False, "error": "no_credentials"}
    else:
        try:
            res = adapter.check(sms_number())
        except Exception as e:  # noqa: BLE001 — the reason is shown, never the creds
            log.warning("sms_setup: Twilio connection check failed: %s", type(e).__name__)
            res = {"ok": False, "error": f"Twilio didn't answer the check ({type(e).__name__})."}
    _conn_cache.update(at=now, result=res)
    return res


def _public_quote(data: dict) -> dict | None:
    q = data.get("quote")
    if not q:
        return None
    return {**q, "hash": (data.get("quote_hash") or "")[:12]}


def status(actor: str | None = None) -> dict:
    row = load()
    st, data = row["state"], row["data"]
    out: dict = {"number": sms_number(), "webhook_url": data.get("webhook_url") or "",
                 "quote": _public_quote(data), "request_id": data.get("request_id") or "",
                 "brand_status": data.get("brand_status") or "",
                 "campaign_status": data.get("campaign_status") or "",
                 "reason": data.get("reason") or "", "error": data.get("error") or "",
                 "replies_enabled": st == "live", "updated_at": row["updated_at"]}
    if st in ("idle", "needs_registration"):
        conn = check_connection()
        if not conn.get("ok"):
            out.update(state="not_connected", connection_error=conn.get("error") or "")
            return out
        if st == "needs_registration":
            facts = registration_facts(actor or data.get("actor") or "")
            miss = missing_fields(facts)
            out.update(state="needs_registration", missing=[
                {"key": k, "label": FIELD_LABELS[k]} for k in miss],
                facts={k: v for k, v in facts["values"].items() if k != "sms_ein"},
                ein_on_file=bool(facts["ein"]), quote=build_quote(data))
            return out
        out.update(state="connected", quote=build_quote(data))
        return out
    out["state"] = st
    return out


# ---------------------------------------------------------------------------
# Turn on (the tap)
# ---------------------------------------------------------------------------

def _require_super(actor: str) -> None:
    from neo.domain import org_people  # noqa: WPS433
    if not org_people.is_super_admin_email(actor):
        raise SmsSetupError("not_super_admin", "Only a super admin can turn on texting.", 403)


def _notify_request(store):
    def ring(row: dict, meta: dict) -> None:
        from neo.core import notify_user, org_config  # noqa: WPS433
        notify_user.notify_request(store, to_email=row["owner"], row=row, meta=meta,
                                   base_url=org_config.public_base_url())
    return ring


def turn_on(store, actor: str, fields: dict | None = None) -> dict:
    """Check the connection, save any facts typed in, and (when nothing is
    missing) put the exact fee quote in front of the super admin. Creates
    NOTHING at Twilio. Safe to tap twice: the same quote returns the same
    pending card."""
    actor = (actor or "").strip().lower()
    _require_super(actor)
    row = load()
    if row["state"] in ("submitting", "submitted", "live"):
        return status(actor)

    conn = check_connection(fresh=True)
    if not conn.get("ok"):
        raise SmsSetupError("not_connected", conn.get("error") or "Twilio isn't connected.",
                            409, {"state": "not_connected"})

    clean = {k: str(v).strip() for k, v in (fields or {}).items()
             if k in REQUIRED_FIELDS and str(v or "").strip()}
    if "sms_ein" in clean:
        digits = "".join(ch for ch in clean["sms_ein"] if ch.isdigit())
        if len(digits) != 9:
            raise SmsSetupError("bad_ein", "An EIN is 9 digits (XX-XXXXXXX).")
        clean["sms_ein"] = f"{digits[:2]}-{digits[2:]}"
    if clean:
        from neo.core import org_config  # noqa: WPS433
        org_config.set_many(clean, by=actor)

    facts = registration_facts(actor)
    data = dict(row["data"])
    data.update(actor=actor, number_sid=conn.get("number_sid") or "", error="")
    if row["state"] == "rejected":
        # A resubmission: the failed campaign (and a failed brand) are
        # replaced; anything Twilio accepted is reused and not re-charged.
        sids = dict(data.get("sids") or {})
        sids.pop("campaign", None)
        if data.get("brand_status") == "FAILED":
            for k in ("brand", "customer_profile", "trust_product"):
                sids.pop(k, None)
        data.update(sids=sids, brand_status="", campaign_status="")
    miss = missing_fields(facts)
    if miss:
        if row["state"] != "needs_registration" or row["data"].get("actor") != actor:
            _cas(row, "needs_registration", data)
        return status(actor)

    quote = build_quote(data)
    qh = quote_hash(quote)
    if row["state"] == "awaiting_approval" and data.get("quote_hash") == qh \
            and data.get("request_id"):
        from neo.domain import access_requests  # noqa: WPS433
        pending = access_requests.get(data["request_id"])
        if pending and pending.get("status") == "pending":
            return status(actor)  # the same card is already waiting

    from neo.domain import access_requests  # noqa: WPS433
    question = quote_question(quote, facts, sms_number())
    req = access_requests.create(
        store, requester=actor, task_number=0, resource="decision", owner_hint=actor,
        question=question, label="Approve Twilio texting charges", allow_self=True,
        notify=_notify_request(store))
    data.update(quote=quote, quote_hash=qh, request_id=req.get("id") or "",
                quote_basis={"sids": {"brand": (data.get("sids") or {}).get("brand") or ""}},
                question=question, reason="")
    if _cas(row, "awaiting_approval", data) is None:
        return status(actor)  # someone else moved first; theirs stands
    log.warning("sms_setup: quote %s (one-time %s, monthly %s) sent for approval to %s",
                qh[:12], quote["one_time_total"], quote["monthly_total"], actor)
    return status(actor)


# ---------------------------------------------------------------------------
# Advance (the reconcile loop's tick)
# ---------------------------------------------------------------------------

def approval_ok(data: dict) -> tuple[bool, str]:
    """Is there a RECORDED super-admin approval of EXACTLY the stored quote?"""
    from neo.domain import access_requests, org_people  # noqa: WPS433
    rid = data.get("request_id") or ""
    quote = data.get("quote")
    if not rid or not quote:
        return False, "no_request"
    if quote_hash(quote) != data.get("quote_hash"):
        return False, "quote_changed"
    if quote != build_quote(data.get("quote_basis") or {}):
        return False, "quote_stale"  # fees in code moved since the card was filed
    req = access_requests.get(rid)
    if not req:
        return False, "request_missing"
    if req.get("status") != "approved":
        return False, str(req.get("status") or "pending")
    if req.get("resource") != "decision":
        return False, "wrong_kind"
    if f"[quote {data['quote_hash'][:12]}]" not in (req.get("reason") or ""):
        return False, "hash_mismatch"
    if not org_people.is_super_admin_email(req.get("decided_by") or ""):
        return False, "not_super_admin"
    return True, "approved"


def _notify(store, to: str, title: str, body: str) -> None:
    try:
        from neo.core import notify_user, org_config  # noqa: WPS433
        base = org_config.public_base_url().rstrip("/")
        notify_user.persist_inapp(store, to_email=to, kind="approval", title=title,
                                  body=body, url=f"{base}/app/settings",
                                  ref=f"sms-setup:{title[:40]}")
    except Exception:  # noqa: BLE001
        log.warning("sms_setup: notify failed", exc_info=True)


def advance(store, *, now: int | None = None) -> str:
    """One step of the state machine. Returns the state it left things in."""
    now = int(now or time.time())
    row = load()
    st, data = row["state"], dict(row["data"])

    if st == "awaiting_approval":
        ok, why = approval_ok(data)
        if why == "denied":
            data.update(reason="The charge approval was declined.", request_id="")
            _cas(row, "needs_registration", data)
            return "needs_registration"
        if not ok:
            if why not in ("pending",):
                log.warning("sms_setup: approval not usable (%s); nothing submitted", why)
            return st
        claimed = _cas(row, "submitting", {**data, "approved_at": now})
        if claimed is None:
            return load()["state"]  # another tick claimed it
        row, st, data = claimed, "submitting", claimed["data"]

    if st == "submitting":
        return _submit(store, row, now=now)

    if st == "submitted":
        if now - int(data.get("last_poll") or 0) < POLL_EVERY_SECS:
            return st
        return _poll(store, row, now=now)
    return st


def _save(row: dict, state: str, data: dict) -> dict:
    new = _cas(row, state, data)
    if new is None:
        raise SmsSetupError("lost_race", "Another worker moved the SMS setup.", 409)
    return new


def _submit(store, row: dict, *, now: int) -> str:
    """Create the Twilio objects, saving each SID the moment it exists."""
    from neo.core import org_config  # noqa: WPS433
    ok, why = approval_ok(row["data"])
    if not ok:  # belt and braces: the gate is re-checked at the money step
        log.error("sms_setup: submit reached without approval (%s); refusing", why)
        return row["state"]
    adapter = _adapter_factory()
    if adapter is None:
        return row["state"]
    data = dict(row["data"])
    sids = dict(data.get("sids") or {})
    facts = registration_facts(data.get("actor") or "")
    webhook = data.get("webhook_url") or (org_config.public_base_url().rstrip("/") + INBOUND_PATH)
    data["webhook_url"] = webhook
    try:
        if not sids.get("customer_profile"):
            sids["customer_profile"] = adapter.create_customer_profile(facts)
            row = _save(row, "submitting", {**data, "sids": sids})
        if not sids.get("trust_product"):
            sids["trust_product"] = adapter.create_trust_product(facts, sids["customer_profile"])
            row = _save(row, "submitting", {**data, "sids": sids})
        if not sids.get("brand"):
            sids["brand"] = adapter.find_brand(sids["customer_profile"]) or \
                adapter.create_brand(sids["customer_profile"], sids["trust_product"])
            row = _save(row, "submitting", {**data, "sids": sids})
        if not sids.get("service"):
            sids["service"] = adapter.create_service(facts, webhook)
            row = _save(row, "submitting", {**data, "sids": sids})
        if not sids.get("number_attached"):
            adapter.attach_number(sids["service"], data.get("number_sid") or "")
            sids["number_attached"] = "1"
            row = _save(row, "submitting", {**data, "sids": sids})
    except SmsSetupError:
        return load()["state"]
    except Exception as e:  # noqa: BLE001 — resume next tick from the saved SIDs
        log.warning("sms_setup: submit step failed: %s", type(e).__name__)
        _cas(row, "submitting", {**data, "sids": sids, "error": f"{type(e).__name__}: {e}"[:300]})
        return "submitting"
    data.update(sids=sids, error="", brand_status="PENDING", last_poll=0)
    _save(row, "submitted", data)
    _notify(store, data.get("actor") or "", "Texting: registration submitted",
            "Twilio is reviewing the brand and campaign. Neo will tell you when texting is live.")
    return "submitted"


def _poll(store, row: dict, *, now: int) -> str:
    adapter = _adapter_factory()
    if adapter is None:
        return row["state"]
    data = dict(row["data"])
    sids = dict(data.get("sids") or {})
    data["last_poll"] = now
    try:
        b = adapter.brand_status(sids["brand"])
        data["brand_status"] = b["status"]
        if b["status"] == "FAILED":
            data["reason"] = b["reason"] or "Twilio rejected the brand registration."
            _save(row, "rejected", data)
            _notify(store, data.get("actor") or "", "Texting: brand rejected", data["reason"])
            return "rejected"
        if b["status"] != "APPROVED":
            _save(row, "submitted", data)
            return "submitted"
        if not sids.get("campaign"):
            # The campaign vetting fee was in the approved quote; re-check the
            # pin right before the second billable call.
            ok, why = approval_ok(data)
            if not ok:
                log.error("sms_setup: campaign create refused (%s)", why)
                _save(row, "submitted", data)
                return "submitted"
            sids["campaign"] = adapter.find_campaign(sids["service"]) or \
                adapter.create_campaign(sids["service"], sids["brand"],
                                        registration_facts(data.get("actor") or ""))
            data["sids"] = sids
            data["campaign_status"] = "PENDING"
            _save(row, "submitted", data)
            return "submitted"
        c = adapter.campaign_status(sids["service"], sids["campaign"])
        data["campaign_status"] = c["status"]
        if c["status"] == "VERIFIED":
            _save(row, "live", data)
            _notify(store, data.get("actor") or "", "Texting is live",
                    f"People with a verified number can now text Neo at {sms_number()}.")
            return "live"
        if c["status"] == "FAILED":
            data["reason"] = c["reason"] or "Twilio rejected the campaign."
            _save(row, "rejected", data)
            _notify(store, data.get("actor") or "", "Texting: campaign rejected", data["reason"])
            return "rejected"
        _save(row, "submitted", data)
        return "submitted"
    except SmsSetupError:
        return load()["state"]
    except Exception as e:  # noqa: BLE001
        log.warning("sms_setup: status poll failed: %s", type(e).__name__)
        _cas(row, "submitted", data)
        return "submitted"


def tick(store) -> str:
    """Reconcile-loop hook. Cheap when idle (one SELECT)."""
    try:
        return advance(store)
    except Exception:  # noqa: BLE001 — never break the loop
        log.warning("sms_setup tick failed", exc_info=True)
        return ""


# ---------------------------------------------------------------------------
# Webhook signature (Twilio's documented HMAC-SHA1; stdlib, no SDK needed)
# ---------------------------------------------------------------------------

def compute_signature(token: str, url: str, params: dict) -> str:
    s = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    return b64encode(hmac.new(token.encode(), s.encode(), hashlib.sha1).digest()).decode()


def signature_ok(url: str, params: dict, signature: str) -> bool:
    token = auth_token()
    if not token or not signature or not url:
        return False
    return hmac.compare_digest(compute_signature(token, url, params), signature)


def inbound_urls() -> list[str]:
    """Every URL Twilio may have signed: the one registered on the service,
    then each origin this instance answers on."""
    from neo.core import org_config  # noqa: WPS433
    urls = []
    stored = load()["data"].get("webhook_url") or ""
    if stored:
        urls.append(stored)
    for origin in org_config.public_origins():
        u = origin.rstrip("/") + INBOUND_PATH
        if u not in urls:
            urls.append(u)
    return urls


def replies_enabled() -> bool:
    return load()["state"] == "live"


def messaging_service_sid() -> str:
    return str((load()["data"].get("sids") or {}).get("service") or "")
