#!/usr/bin/env python3
"""Leak gate for Neo release artifacts.

A Neo release is published to OTHER orgs. It must not carry the publishing
org's identity: its domains, its people, its mailboxes, its credential paths,
its tokens. This scans a tree (normally the staged release tree that
tools/neo_release.py is about to tar) and reports every hit. The builder
refuses to sign while any BLOCKING hit is not allowlisted.

    python3 tools/neo_leakcheck.py <dir>                # human summary, exit 1 on block
    python3 tools/neo_leakcheck.py <dir> --json         # machine output
    python3 tools/neo_leakcheck.py <dir> --markdown     # report grouped by file
    python3 tools/neo_leakcheck.py --git-ref HEAD       # scan a ref (after EXCLUDE)
    python3 tools/neo_leakcheck.py desktop --exclude 'node_modules/**'   # skip local state

Client apps (desktop, Mac bridge) are gated at THEIR publish/install step by
tools/leakgate.sh, which wraps this CLI.

Two severities:
  block  -- the build refuses: domains, mailboxes, credential paths, tokens,
            and person names inside code/string literals (that is what reaches
            a prompt).
  note   -- reported, never blocks: person names inside comments/docstrings
            (attribution history like "(Alex, 2026-08-22)"). Better left out
            of source, harmless in a built artifact.

Allowlist: neo/release/leak_allowlist.json, a list of
  {"path": "<fnmatch glob>", "pattern": "<pattern id or *>",
   "contains": "<optional substring the hit line must contain>",
   "around": "<optional regex, see below>",
   "vendor": "<optional file inside node_modules, see below>",
   "justification": "<why this is not a leak>"}
An entry with no justification is REFUSED (the file fails to load): an
allowlist nobody explained is just a hole.

A minified bundle puts thousands of statements on one line, so "contains"
cannot say WHICH hit on the line is meant. Two keys judge the hit's own spot,
and neither has to spell the listed word:
  "around": a regex with one group named "hit". It must match right around the
            hit, with that group covering exactly the hit.
  "vendor": e.g. "katex/dist/katex.mjs". The hit must sit in the same small
            piece of code (same letter case, field name and two characters either side)
            as somewhere in that installed package file, and the installed
            version must be the one web/package-lock.json pins. Prose never
            qualifies. Without the package (no --node-modules) nothing is
            allowed.

No DB, no network, no Neo imports.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import fnmatch
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tokenize
from dataclasses import dataclass, asdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT_ALLOWLIST = REPO / "neo" / "release" / "leak_allowlist.json"
MAX_BYTES = 2 * 1024 * 1024

# ---------------------------------------------------------------- patterns
# (id, severity, regex, what it is). Order matters only for reporting.
PATTERNS: list[tuple[str, str, re.Pattern, str]] = [
    # The publishing org's own domains, identity strings and credential paths
    # are NOT here: they come from the roster (kinds domain / org / ident /
    # host / path), so the shipped detector carries only shapes.
    # 555-01xx is NANP's reserved fiction range: a fixture, never a person.
    ("org_phone", "block", re.compile(r"\+1(?!\d{3}55501\d\d\b)[2-9]\d{9}\b"),
     "a real-looking US phone number"),
    # tokens: shapes of real credentials. Placeholders like xoxb-... are fine
    # because they are too short to match.
    ("token_slack", "block", re.compile(r"\bxox[abposr]-[0-9A-Za-z-]{20,}"), "Slack token"),
    ("token_anthropic", "block", re.compile(r"\bsk-ant-[0-9A-Za-z_-]{20,}"), "Anthropic key"),
    ("token_openai", "block", re.compile(r"\bsk-(?:proj-)?[0-9A-Za-z]{32,}"), "OpenAI-style key"),
    ("token_github", "block", re.compile(r"\b(?:ghp|gho|ghs|ghu)_[0-9A-Za-z]{30,}|\bgithub_pat_[0-9A-Za-z_]{40,}"),
     "GitHub token"),
    ("token_aws", "block", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS access key id"),
    ("token_google", "block", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b|\bya29\.[0-9A-Za-z_-]{30,}"),
     "Google API key / OAuth access token"),
    ("token_twilio", "block", re.compile(r"\bAC[0-9a-f]{32}\b"), "Twilio account SID"),
    ("private_key", "block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
     "PEM private key"),
]

TEXT_SUFFIX_SKIP = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".ttf",
    ".otf", ".mp3", ".wav", ".mp4", ".webm", ".pdf", ".zip", ".gz", ".zst",
    ".tar", ".pyc", ".so", ".dylib", ".icns",
}


@dataclass
class Hit:
    # (whole line, start, end) of a roster hit, for the allowlist's position
    # keys. Not a dataclass field: it must stay out of every report.
    spot = None
    file: str
    line: int
    pattern: str
    severity: str
    match: str
    text: str
    allowed_by: str | None = None


# ---------------------------------------------------------------- deep detectors
#
# Generic shapes of ONE org's data. They carry no org's values: anything that
# names a person, customer, product or host comes from the ROSTER at scan time
# (see load_roster), so this file can ship to every org unchanged.
#
# Each detector: (id, regex, severity in code, severity in comments/docs,
#                 description, filter(match, line) -> bool | None, redact)
# A filter returning False drops the match (well-known public values).

_EXAMPLE_DOMAIN = re.compile(
    r"(?i)(?:^|\.)(?:example\.(?:com|org|net|edu)|example|test|invalid|localhost|local|"
    r"localdomain|internal|lan)$")
# Vendor addresses that are protocol constants, not an org's data.
_PUBLIC_MAILBOXES = {
    "noreply@anthropic.com", "noreply@github.com", "git@github.com",
    "git@gitlab.com", "git@bitbucket.org", "support@github.com",
}
_PLACEHOLDER_DOMAINS = {
    "b.com", "x.com", "y.com", "domain.com", "evil.com", "attacker.com", "attacker.io", "company.com", "yourcompany.com",
    "your-company.com", "email.com", "acme.com", "foo.com", "bar.com", "foo.bar",
    "host.com", "org.com", "yourdomain.com", "your-domain.com", "corp.com",
}
# A local part that is a template, not an address: ${user}@, {email}@, <you>@.
_TEMPLATE_LOCAL = re.compile(r"[{}$<>%]")


def _email_ok(m: re.Match, line: str) -> bool:
    addr = m.group(0).lower()
    local, _, dom = addr.partition("@")
    if addr in _PUBLIC_MAILBOXES or _EXAMPLE_DOMAIN.search(dom):
        return False
    if dom.rsplit(".", 1)[-1] in ("png", "jpg", "svg", "webp", "gif", "js", "ts", "css",
                                  "py", "map", "json", "woff", "woff2", "ttf"):
        return False  # foo@2x.png, pkg@1.2.js
    if dom in _PLACEHOLDER_DOMAINS or dom.rsplit(".", 1)[-1] in ("bind", "lock", "prod", "dev"):
        return False  # a@b.com, user@odata.bind (Graph syntax), pkg@x.lock
    if dom.split(".")[0].isdigit():
        return False  # package@1.2.3
    pre = line[:m.start()]
    if pre.endswith(("${", "{", "<", "%")) or _TEMPLATE_LOCAL.search(local):
        return False
    if pre.endswith("\\"):
        return False  # "\n@app.event": an escape sequence before a decorator
    if re.search(r"://[^\s/@]*:$", pre):
        return False  # https://user:SECRET@host: URL userinfo (token_* rules cover real tokens)
    labs = dom.split(".")
    if any(not lab or lab[0] == "-" or lab[-1] == "-" for lab in labs):
        return False  # a@-example.org: not a valid hostname, so not an address
    for k in range(2, len(labs)):
        head = ".".join(labs[:k])
        if head in _PLACEHOLDER_DOMAINS or _EXAMPLE_DOMAIN.search(head):
            return False  # a@x.com.home (a storage key), a@example.com.evil.io (an attack string)
    return True


# Role mailboxes: a vendor's billing@ / noreply@ is a sender a test feeds in,
# not a person. Relaxed ONLY in fixture files (see scan_text); an org's own
# role mailbox on its own domain is still caught by the roster.
_ROLE_LOCAL = frozenset("""
noreply no-reply donotreply do-not-reply billing receipts receipt invoice invoices
statements account-services hi hello notifications notification payments
""".split())


_PRIVATE_V4 = (
    (10, 0, 0, 0, 8), (127, 0, 0, 0, 8), (0, 0, 0, 0, 8), (169, 254, 0, 0, 16),
    (172, 16, 0, 0, 12), (192, 168, 0, 0, 16), (100, 64, 0, 0, 10),
    (192, 0, 2, 0, 24), (198, 51, 100, 0, 24), (203, 0, 113, 0, 24),
    (224, 0, 0, 0, 3), (198, 18, 0, 0, 15),
)
# Public resolvers are infrastructure everyone uses, not one org's host.
_WELL_KNOWN_V4 = {"1.1.1.1", "1.0.0.1", "8.8.8.8", "8.8.4.4", "9.9.9.9", "255.255.255.255",
                  # the textbook placeholder address, and example.com's long-published
                  # IANA hosts: the routable "public IP" every test reaches for
                  "1.2.3.4", "93.184.216.34", "93.184.215.14", "93.184.215.15"}


def _ipv4_ok(m: re.Match, line: str) -> bool:
    ip = m.group(0)
    if any(len(x) > 1 and x.startswith("0") for x in ip.split(".")):
        return False  # 1.089.08.159: SVG path numbers, not an address
    parts = [int(x) for x in ip.split(".")]
    if any(p > 255 for p in parts) or ip in _WELL_KNOWN_V4:
        return False
    n = (parts[0] << 24) | (parts[1] << 16) | (parts[2] << 8) | parts[3]
    for a, b, c, d, bits in _PRIVATE_V4:
        base = (a << 24) | (b << 16) | (c << 8) | d
        if n >> (32 - bits) == base >> (32 - bits):
            return False
    # version strings: "v1.2.3.4", "==1.2.3.4", "@1.2.3.4", "version 1.2.3.4"
    pre = line[max(0, m.start() - 12):m.start()].lower()
    if re.search(r"(?:v|==|>=|<=|~=|@|/|version[ :=\"']*)$", pre):
        return False
    return True


_NANP_FICTION = re.compile(r"555[-. ]?01\d\d$")


# Twilio's literal caller id for a withheld number (spells ANONYMOUS on a keypad).
_PHONE_CONSTANTS = {"+266696687"}
# Ofcom's drama range: 020 7946 0000-0999 is reserved for fiction, like NANP 555-01xx.
_UK_FICTION = re.compile(r"^\+?4420794600\d\d$|^\+?442079460\d{3}$")


def _phone_ok(m: re.Match, line: str) -> bool:
    digits = re.sub(r"\D", "", m.group(0))
    if _NANP_FICTION.search(m.group(0)) or len(set(digits[-7:])) <= 2:
        return False  # 555-01xx is reserved fiction; 000-0000 / 1111111 are placeholders
    if m.group(0) in _PHONE_CONSTANTS or _UK_FICTION.match(m.group(0)):
        return False
    pre = line[max(0, m.start() - 3):m.start()]
    # inside a longer number / id / hex / decimal: not a phone
    prev = pre[-1:]
    if prev.isalnum() or (prev != "" and prev in "._-/=#" and not pre.endswith(("= ", ": "))):
        return False
    post = line[m.end():m.end() + 2]
    if post[:1].isalnum() or post[:1] == "{" or (post[:1] == "." and post[1:2].isalnum()):
        return False  # f"+1413555010{i}" / "...0.5": the number is still being built
    # ("" in ".{" is True: test the character, never membership of a slice)
    return True


_WELL_KNOWN_GUIDS = {
    "00000000-0000-0000-0000-000000000000",
    "00000003-0000-0000-c000-000000000000",  # Microsoft Graph resource app id
    "00000002-0000-0000-c000-000000000000",  # Azure AD Graph resource app id
    "00000003-0000-0ff1-ce00-000000000000",  # SharePoint Online resource app id
    "6ba7b810-9dad-11d1-80b4-00c04fd430c8",  # RFC 4122 NAMESPACE_DNS
    "6ba7b811-9dad-11d1-80b4-00c04fd430c8",  # RFC 4122 NAMESPACE_URL
    "6ba7b812-9dad-11d1-80b4-00c04fd430c8",  # RFC 4122 NAMESPACE_OID
    "6ba7b814-9dad-11d1-80b4-00c04fd430c8",  # RFC 4122 NAMESPACE_X500
    "9e3779b9-7f4a-7c15-0000-000000000000",
    "00062002-0000-0000-c000-000000000046",  # MAPI PSETID_Common (Outlook named props)
    "00020329-0000-0000-c000-000000000046",  # MAPI PS_PUBLIC_STRINGS
}
# Microsoft's documented multi-tenant aliases are not a tenant.
_MS_TENANT_ALIASES = re.compile(r"(?i)\b(?:common|organizations|consumers)\b")


def _guid_ok(m: re.Match, line: str) -> bool:
    g = m.group(0).lower()
    if g in _WELL_KNOWN_GUIDS:
        return False
    # a run of one repeated digit/letter is a placeholder
    if len(set(g.replace("-", ""))) <= 2:
        return False
    if all(len(set(part)) == 1 for part in g.split("-")):
        return False  # 11111111-2222-3333-4444-555555555555
    return True


_GUID_HEAD = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{1,4}(?:-[0-9a-f]{0,12}){0,3})?")


def _mailbox_guid(item_id: str) -> str | None:
    """The mailbox GUID an Outlook / Exchange item id spells, or None.

    Those ids are base64 of a short header, then the mailbox's GUID as plain
    ASCII, then folder and item bytes. So a "random" id pasted into a fixture
    names one real mailbox. A truncated id still gives the GUID's first
    groups, which is enough to match it, so a partial GUID counts too.
    """
    raw = item_id.rstrip("=").replace("-", "+").replace("_", "/")
    raw = raw[:len(raw) - len(raw) % 4]
    try:
        head = base64.b64decode(raw[:72])
    except (binascii.Error, ValueError):
        return None
    m = _GUID_HEAD.match(head[4:].decode("latin-1").lower())
    return m.group(0) if m else None


def _outlook_id_ok(m: re.Match, line: str) -> bool:
    guid = _mailbox_guid(m.group(0))
    # an all-zero (or one-digit) GUID is how an invented id is written
    return bool(guid) and len(set(guid.replace("-", ""))) > 2


_DIGIT_RUNS = "01234567890123456789"


def _placeholder_digits(s: str) -> bool:
    """1234567890, 0987654321, 90000001: a counted or near-constant id."""
    return (len(set(s)) <= 2 or (len(s) >= 6 and (s in _DIGIT_RUNS or s in _DIGIT_RUNS[::-1])))


def _clickup_ok(m: re.Match, line: str) -> bool:
    ident = m.group("id")
    return not (_placeholder_digits(ident) or _placeholder_digits(ident[2:]))


def _client_id_ok(m: re.Match, line: str) -> bool:
    cid = m.groupdict().get("cid")
    if not cid:
        return True
    a, _, b = cid.partition(".")
    return not (_placeholder_digits(a) and _placeholder_digits(b))


_ENTROPY_CONTEXT = re.compile(
    r"(?i)(?:secret|token|passw(?:or)?d|api[_-]?key|apikey|auth|bearer|credential|"
    r"private|signing|client[_-]?secret|webhook|session[_-]?key|access[_-]?key)")
_ENTROPY_SKIP_LINE = re.compile(
    r"(?i)(?:integrity|sha(?:1|256|384|512)|sri|hash|digest|checksum|fingerprint|"
    r"data:[a-z]+/[a-z0-9.+-]+;base64|nonce|etag|\.lock\b|commit|\bsha\b|\bd=\")")


def _entropy(s: str) -> float:
    from math import log2
    n = len(s)
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    return -sum(c / n * log2(c / n) for c in counts.values())


def _entropy_ok(m: re.Match, line: str) -> bool:
    s = m.group(1)
    if re.search(r"=[^=]", s):
        s = s.rsplit("=", 1)[-1] if not s.endswith("=") else s.split("=", 1)[-1]
        if len(s) < 24:
            return False  # KEY=value: judge the value, and a short value is no token
    if _ENTROPY_SKIP_LINE.search(line):
        return False
    if re.fullmatch(r"[0-9a-f]+", s) or re.fullmatch(r"[0-9A-F]+", s):
        return False  # hex digests (git shas, sha256): content hashes, not credentials
    classes = sum(bool(re.search(p, s)) for p in (r"[a-z]", r"[A-Z]", r"\d"))
    if classes < 3:
        return False
    if re.search(r"[a-z]{6,}|[A-Z]{6,}", s) and _entropy(s) < 4.3:
        return False  # identifiers / camelCase words
    if "/" in s and s.count("/") >= 2:
        return False  # a path
    if re.fullmatch(r"[a-z][a-z0-9]*(?:[-_.][a-z0-9]+){3,}", s):
        return False  # a kebab/snake slug or model id (claude-x-y-20250101)
    if re.match(r"\.(?:png|jpe?g|gif|webp|svg|json|md|txt|pdf|tsv|csv|m?js|cjs|css|wasm|map)\b",
                line[m.end(1):m.end(1) + 6]):
        return False  # a file NAME (hashed asset, ledger entry), not a credential
    return _entropy(s) >= 4.0


def _entropy_severity(m: re.Match, line: str) -> str:
    return "block" if _ENTROPY_CONTEXT.search(line) else "note"


_SAAS_PUBLIC_HOSTS = re.compile(
    r"(?i)^(?:www|api|app|apps|hooks|files|slack|status|docs|developers?|help|support|"
    r"login|auth|accounts|graph|outlook|admin|portal|cdn|static|mail|edit|apply|"
    r"jobs|my|go|join|teams|community|blog|en|de|uk|us|eu)$")


def _tenant_host_ok(m: re.Match, line: str) -> bool:
    sub = (m.group("sub") or "").lower()
    if sub.startswith(("your-", "your_", "my-", "example-", "example")) or ".your-" in m.group(0).lower():
        return False  # a documented placeholder (your-tailnet.ts.net)
    if not sub or _SAAS_PUBLIC_HOSTS.match(sub) or sub in ("example", "contoso", "yourcompany",
                                                            "your-company", "yourorg", "acme",
                                                            "tenant", "yourtenant", "company",
                                                            "org", "myorg"):
        return False
    return True


def _cron_ok(m: re.Match, line: str) -> bool:
    fields = m.group(0).split()[:5]
    return not all(f == "*" for f in fields)


# (id, regex, sev_code, sev_comment, description, filter, redact)
DEEP: list[tuple] = [
    ("email_address",
     re.compile(r"(?<![\w.+-])[A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}\b"),
     "block", "block", "a hardcoded email address on a non-example domain", _email_ok, False),
    ("slack_id",
     re.compile(r"(?<![A-Za-z0-9_])[UCTGWDBE]0[A-Z0-9]{7,11}(?![A-Za-z0-9_])"),
     "block", "block", "a Slack user/channel/team/bot id (U0…/C0…/T0…)",
     # U0EXAMPLE3 spells that it is invented; an all-digit body is a generated one
     lambda m, l: (bool(re.search(r"\d", m.group(0)[2:])) and bool(re.search(r"[A-Z]", m.group(0)[2:]))
                   and "EXAMPLE" not in m.group(0)),
     False),
    ("guid",
     re.compile(r"(?i)(?<![0-9a-z])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-z])"),
     "block", "block", "a GUID (M365 tenant/site/drive/list/app id, Azure object id)", _guid_ok, False),
    ("outlook_mailbox_id",
     re.compile(r"(?<![A-Za-z0-9])AA[MQ]kA[A-Za-z0-9+/_-]{15,}={0,2}"),
     "block", "block", "an Outlook item/folder/thread id that spells a mailbox GUID",
     _outlook_id_ok, False),
    ("workspace_id",
     re.compile(r"(?<![A-Za-z0-9])thread-(?:web|voice)-(?P<id>[0-9a-f]{16})(?![0-9a-z])"),
     "block", "block", "a real task workspace name (thread-web-<16 hex>)",
     # 00000000000000a1: mostly zeros is an invented id
     lambda m, l: m.group("id").count("0") < 12, False),
    ("m365_site_id",
     re.compile(r"(?i)[a-z0-9-]+\.sharepoint\.com,[0-9a-f-]{36},[0-9a-f-]{36}"),
     "block", "block", "a SharePoint composite site id", None, False),
    ("saas_tenant_host",
     re.compile(r"(?i)\b(?P<sub>[a-z0-9][a-z0-9-]{1,62})(?:-my|-admin)?\.(?:sharepoint\.com|slack\.com|"
                r"atlassian\.net|testrail\.(?:io|net|com)|workable\.com|zendesk\.com|freshdesk\.com|"
                r"notion\.site|myshopify\.com|metabaseapp\.com|okta\.com|onelogin\.com|"
                r"onmicrosoft\.com|herokuapp\.com|vercel\.app|netlify\.app|pages\.dev|"
                r"trycloudflare\.com|ts\.net|webflow\.io|bamboohr\.com|greenhouse\.io|"
                r"lever\.co|hubspotpagebuilder\.com|zoom\.us|readai\.com)\b"),
     "block", "block", "an org's tenant host on a SaaS (SharePoint/Slack/TestRail/Workable/tailnet…)",
     _tenant_host_ok, False),
    ("saas_tenant_path",
     re.compile(r"(?i)\b(?:apply\.workable\.com|app\.hubspot\.com/[a-z-]+|app\.clickup\.com|"
                r"app\.box\.com/s|www\.notion\.so|notion\.so|app\.asana\.com/0|"
                r"qbo\.intuit\.com/app|app\.qbo\.intuit\.com|"
                r"hub\.docker\.com/r|app\.circleci\.com/pipelines/(?:gh|github))/"
                r"(?P<tail>[A-Za-z0-9_.-]{3,}(?:/[A-Za-z0-9_.-]+)?)"),
     "block", "note", "an org-owned workspace/repo/portal path on a SaaS",
     lambda m, l: not re.match(r"(?i)(?:login|signup|settings|features|pricing|docs?|api|"
                               r"apps|settings|new|anthropics|pipecat-ai|microsoft|google|"
                               r"googleapis|facebook|vitejs|python|pypa|psf|nodejs|"
                               r"electron|ionic-team|capacitor-community|tailwindlabs|"
                               r"modelcontextprotocol|features|orgs|marketplace|"
                               r"user-attachments|apps|t|signin|join|my-integrations|integrations|"
                               r"help|product|templates|guides|blog)\b", m.group("tail")),
     False),
    ("clickup_id",
     re.compile(r"(?i)(?:clickup[^\n]{0,60}?|list_id|folder_id|space_id|team_id|workspace_id)"
                r"[^\n0-9]{0,20}\b(?P<id>90\d{6,12}|\d{7,12})\b"),
     "block", "block", "a ClickUp workspace/space/folder/list id", _clickup_ok, False),
    ("clickup_id_bare",
     re.compile(r"(?<![\w.])9014\d{7,9}(?![\w.])"),
     "block", "block", "a ClickUp object id (9014…)", None, False),
    ("notion_id",
     re.compile(r"(?i)(?:notion[^\n]{0,80}?)(?<![0-9a-f])(?P<id>[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-"
                r"[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?![0-9a-f])"),
     "block", "block", "a Notion page/database id", None, False),
    ("hubspot_id",
     re.compile(r"(?i)(?:hubspot|portal_?id|hub_?id)[^\n0-9]{0,30}\b(?P<id>\d{6,10})\b"),
     "block", "block", "a HubSpot portal/hub id", None, False),
    ("quickbooks_realm",
     re.compile(r"(?i)(?:realm_?id|company_?id|quickbooks|qbo)[^\n0-9]{0,30}\b(?P<id>\d{9,20})\b"),
     "block", "block", "a QuickBooks realm/company id", None, False),
    ("testrail_id",
     re.compile(r"(?i)testrail[^\n0-9]{0,40}\b(?:project_id|suite_id|run_id|P|S|R)[=:\s]*(?P<id>\d{1,6})\b"),
     "note", "note", "a TestRail project/suite/run id", None, False),
    ("cloud_registry",
     re.compile(r"(?i)\b[a-z0-9][a-z0-9-]*\.azurecr\.io\b|\b[a-z0-9-]+-docker\.pkg\.dev/[a-z0-9-]+"
                r"|\b(?:[a-z]+\.)?gcr\.io/[a-z0-9-]+|\b[a-z0-9-]+-(?:npm|python|maven)\.pkg\.dev/[a-z0-9-]+"
                r"|\b\d{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com"),
     "block", "block", "a container/package registry owned by one org", None, False),
    ("bucket",
     re.compile(r"(?i)\b(?:gs|s3)://[a-z0-9][a-z0-9._-]{2,62}|\b[a-z0-9][a-z0-9.-]{2,62}\.s3[.-]"
                r"(?:[a-z0-9-]+\.)?amazonaws\.com|storage\.googleapis\.com/[a-z0-9][a-z0-9._-]{2,62}"
                r"|\b[a-z0-9]{3,24}\.blob\.core\.windows\.net|\b[a-z0-9-]+\.(?:[a-z0-9-]+\.)?"
                r"digitaloceanspaces\.com"),
     "block", "block", "a storage bucket / blob container name",
     lambda m, l: not re.search(r"(?i)(?:example|your|my-?bucket|<|\{)", m.group(0)), False),
    ("oauth_client_id",
     re.compile(r"\b\d{9,14}-[0-9a-z]{32}\.apps\.googleusercontent\.com\b"
                r"|(?i:client_?id)[\"'\s:=]{1,6}(?P<cid>\d{9,13}\.\d{9,13})\b"),
     "block", "block", "an OAuth client id (Google / Slack app)", _client_id_ok, False),
    ("public_ipv4",
     re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"),
     "block", "block", "a public IPv4 address", _ipv4_ok, False),
    ("phone_number",
     re.compile(r"(?<![\w+])\+[1-9]\d{7,14}\b|(?<![\w(+])\(?[2-9]\d{2}\)?[-. ][2-9]\d{2}[-. ]\d{4}\b"),
     "block", "block", "a phone number (E.164 or US format)", _phone_ok, False),
    ("ssh_target",
     re.compile(r"\bssh\b[^\n]{0,120}?\b(?:root|ubuntu|admin|echo|deploy)@(?P<host>[A-Za-z0-9.-]+)"),
     "block", "block", "an ssh target (a specific droplet/host)",
     lambda m, l: not _EXAMPLE_DOMAIN.search(m.group("host").lower()) and m.group("host") not in
     ("host", "HOST", "server", "localhost", "127.0.0.1"), False),
    ("cron_schedule",
     re.compile(r"^\s*(?:[0-9*/,-]+\s+){4}[0-9*/,A-Za-z-]+\s+(?:/|[a-z]+\s|cd\s|bash|python)"
                r"|OnCalendar" r"=\S+"),  # split: this line must not match itself
     "note", "note", "a cron / systemd schedule (user-specific timing)", _cron_ok, False),
    ("secret_entropy",
     re.compile(r"(?<![A-Za-z0-9_+/=-])([A-Za-z0-9_+/=-]{32,256})(?![A-Za-z0-9_+/=-])"),
     _entropy_severity, "note", "a high-entropy token-like string (VALUE NEVER REPORTED)",
     _entropy_ok, True),
]
DEEP_IDS = [d[0] for d in DEEP]


# ---------------------------------------------------------------- roster
#
# The publisher's own names live OUTSIDE the tree, in a roster file named by
# --roster or $NEO_LEAK_ROSTER. One entry per line, "<kind>: <term>":
#
#   person: Alex Example        full name; blocks everywhere (comments too)
#   person_first: Alex          a distinctive first name / surname; blocks in
#                               code, a NOTE in comments/docs (attribution)
#   org: Acme Corporation       customer / partner; blocks everywhere
#   client: excorp              a customer's SHORT name, acronym or slug, in any
#                               letter case ("EXCORP", "excorp_kiosk"); blocks
#                               everywhere, comments and docs included
#   product: Product1           product / brand word; blocks in code, note in comments
#   mailbox: alex.example       a mailbox local part / handle, case-insensitive substring
#   domain: example-org.com     the org's domain (and every subdomain); blocks everywhere
#   host: example-dev           an internal hostname / droplet name; blocks everywhere
#   ident: example-dashboard    an org-owned repo / slug, case-insensitive whole word
#   path: /srv/example-creds    an org-specific filesystem path (a credential
#                               directory); literal substring, blocks everywhere
#
# `org` is case-sensitive, so it misses a slug: a customer listed as "EXCORP"
# passed when a test wrote "excorp". List short names as `client`.
#
# Every kind is matched as a whole word, case-sensitive (person/org/product),
# so "Art" never fires on "artifact" and "Acme" never fires on "acme_api".

ROSTER_ENV = "NEO_LEAK_ROSTER"
# Where the CLI looks when neither --roster nor $NEO_LEAK_ROSTER names one.
# Git-ignored: the publisher's names never enter the tree. Template:
# neo/release/leak_roster.example. Only the CLI (and so tools/leakgate.sh)
# reads this default; load_roster(None) stays env-only so library callers and
# tests see exactly the roster they were handed.
DEFAULT_ROSTER = REPO / "neo" / "release" / "leak_roster.txt"
ROSTER_KINDS = {
    # kind: (pattern id, sev_code, sev_comment, case_insensitive, word)
    "person": ("roster_person", "block", "block", False, True),
    "person_first": ("person_name", "block", "note", False, True),
    "org": ("roster_org", "block", "block", False, True),
    "client": ("roster_client", "block", "block", True, True),
    "product": ("roster_product", "block", "note", False, True),
    "mailbox": ("org_mailbox", "block", "block", True, False),
    "domain": ("roster_domain", "block", "block", True, None),
    "host": ("roster_host", "block", "block", True, True),
    "ident": ("roster_ident", "block", "note", True, True),
    "path": ("roster_fspath", "block", "block", False, False),
}


class RosterError(Exception):
    pass


@dataclass
class Roster:
    terms: dict  # kind -> list[str]
    source: str | None = None

    @classmethod
    def from_text(cls, text: str, source: str | None = None) -> "Roster":
        terms: dict[str, list[str]] = {}
        for n, raw in enumerate(text.splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            kind, sep, term = line.partition(":")
            kind, term = kind.strip(), term.strip()
            if not sep or kind not in ROSTER_KINDS or not term:
                raise RosterError(f"roster line {n}: expected '<kind>: <term>' with kind in "
                                  f"{sorted(ROSTER_KINDS)}")
            terms.setdefault(kind, [])
            if term not in terms[kind]:
                terms[kind].append(term)
        return cls(terms, source)

    def __len__(self) -> int:
        return sum(len(v) for v in self.terms.values())

    def compiled(self) -> list[tuple[str, str, str, re.Pattern]]:
        cache = getattr(self, "_compiled", None)
        if cache is not None:
            return cache
        out = []
        for kind, (pid, sev_c, sev_n, ci, word) in ROSTER_KINDS.items():
            words = sorted(self.terms.get(kind, []), key=len, reverse=True)
            if not words:
                continue
            alt = "|".join(re.escape(w).replace(r"\ ", r"[\s_-]+") for w in words)
            if kind == "domain":
                rx = re.compile(r"(?i)(?<![a-z0-9-])(?:[a-z0-9-]+\.)*(?:" + alt + r")(?![a-z0-9-])")
            elif word:
                rx = re.compile(("(?i)" if ci else "") + r"(?<![A-Za-z0-9])(?:" + alt + r")(?![A-Za-z0-9])")
            else:
                rx = re.compile(("(?i)" if ci else "") + "(?:" + alt + ")")
            out.append((pid, sev_c, sev_n, rx))
        self._compiled = out  # type: ignore[attr-defined]
        return out


_ROSTER_CACHE: dict[str, Roster] = {}


def load_roster(path: str | os.PathLike | None = None) -> Roster | None:
    """The roster at `path`, else $NEO_LEAK_ROSTER, else the installed
    DEFAULT_ROSTER file, else None (generic detectors only).

    The default matters for the publisher job: Settings > Releases launches
    it from the web service, whose environment never carries NEO_LEAK_ROSTER,
    so without this fallback a roster installed where the CLI looks for it
    was invisible to the build and every Cut beta refused.
    """
    p = path or os.environ.get(ROSTER_ENV) or (
        DEFAULT_ROSTER if DEFAULT_ROSTER.is_file() else None)
    if not p:
        return None
    p = str(p)
    if p not in _ROSTER_CACHE:
        try:
            text = Path(p).read_text()
        except OSError as exc:
            raise RosterError(f"cannot read roster {p}: {exc}") from exc
        _ROSTER_CACHE[p] = Roster.from_text(text, source=p)
    return _ROSTER_CACHE[p]


def _redact(s: str) -> str:
    return f"<redacted len={len(s)}>"


# ---------------------------------------------------------------- allowlist

class AllowlistError(Exception):
    pass


_AROUND_CHARS = 200  # how much of the line an "around" regex can see each side
_VENDOR_PATH = re.compile(r"((?:@[\w.-]+/)?[\w-][\w.-]*)/(?:[\w-][\w.-]*/)*[\w-][\w.-]*")


def _check_position_keys(i: int, e: dict) -> None:
    where = f"allowlist entry {i} ({e.get('path')})"
    if any(str(k).startswith("_") for k in e):
        raise AllowlistError(f"{where}: keys starting with '_' are reserved")
    if "around" in e:
        try:
            rx = re.compile(e["around"])
        except (re.error, TypeError) as exc:
            raise AllowlistError(f"{where}: 'around' is not a valid regex: {exc}") from exc
        if "hit" not in rx.groupindex:
            raise AllowlistError(f"{where}: 'around' needs a group named 'hit'")
    if "vendor" in e and not (isinstance(e["vendor"], str) and _VENDOR_PATH.fullmatch(e["vendor"])):
        raise AllowlistError(f"{where}: 'vendor' must be '<package>/<file>' inside node_modules")


def _code_spot(text: str, start: int, end: int) -> tuple[str, str, str] | None:
    """(two characters before, the word, two characters after) with quote style,
    spacing and variable names evened out, so minified code and its source
    compare equal. A string value keeps its field name (type:"x" is not
    name:"x"). None when a neighbouring word is only a space away: prose."""
    def side(s: str) -> str | None:
        t = s.lstrip()
        if t[:1].isalnum() or t[:1] == "_":
            return None
        t = re.sub(r"\s+", "", t)[:2]
        return re.sub(r"\w", "a", re.sub(r"['`]", '"', t))
    after = side(text[end:end + 80])
    before = side(text[max(0, start - 80):start][::-1])
    if not before or not after:
        return None
    field = re.search(r"([\w$]+)\s*:\s*[\"'`]$", text[max(0, start - 80):start])
    return (field.group(1) if field else "") + before, text[start:end], after


def bind_vendor(allow: list[dict], node_modules: str | os.PathLike | None,
                lock: str | os.PathLike | None) -> list[dict]:
    """`allow` with each "vendor" entry tied to the installed package's source.
    An entry whose package is missing, or is not the locked version, stays
    unbound and allows nothing."""
    out = []
    for e in allow:
        if "vendor" in e and node_modules and lock:
            pkg = _VENDOR_PATH.fullmatch(e["vendor"]).group(1)
            try:
                have = json.loads((Path(node_modules) / pkg / "package.json").read_text())["version"]
                want = json.loads(Path(lock).read_text())["packages"][f"node_modules/{pkg}"]["version"]
                src = (Path(node_modules) / e["vendor"]).read_text("utf-8")
            except (OSError, ValueError, KeyError, TypeError):
                have = want = src = None
            if src and have == want:
                src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
                src = re.sub(r"(?m)^\s*//.*$", "", src)
                e = {**e, "_vendor_src": src}
        out.append(e)
    return out


def _spot_ok(hit: Hit, e: dict) -> bool:
    """The entry's position keys hold for this hit (no position known: no)."""
    if "around" not in e and "vendor" not in e:
        return True
    if hit.spot is None:
        return False
    line, start, end = hit.spot
    if "around" in e:
        lo = max(0, start - _AROUND_CHARS)
        window = line[lo:end + _AROUND_CHARS]
        if not any(m.span("hit") == (start - lo, end - lo)
                   for m in re.finditer(e["around"], window)):
            return False
    if "vendor" in e:
        spot, src = _code_spot(line, start, end), e.get("_vendor_src")
        if spot is None or not src:
            return False
        word = r"(?<![A-Za-z0-9])" + re.escape(spot[1]) + r"(?![A-Za-z0-9])"
        if not any(_code_spot(src, *m.span()) == spot for m in re.finditer(word, src)):
            return False
    return True


def load_allowlist(path: str | os.PathLike | None) -> list[dict]:
    if path is None:
        return []
    p = Path(path)
    if not p.exists():
        return []
    data = json.loads(p.read_text())
    entries = data.get("entries", data) if isinstance(data, dict) else data
    out = []
    for i, e in enumerate(entries):
        if not isinstance(e, dict) or not e.get("path"):
            raise AllowlistError(f"allowlist entry {i}: needs a 'path'")
        if not str(e.get("justification", "")).strip():
            raise AllowlistError(
                f"allowlist entry {i} ({e.get('path')}): every entry needs a "
                "justification — an unexplained allowlist entry is a hole")
        _check_position_keys(i, e)
        out.append(e)
    return out


def _allowed(hit: Hit, allow: list[dict]) -> str | None:
    for e in allow:
        if not fnmatch.fnmatch(hit.file, e["path"]):
            continue
        pat = e.get("pattern", "*")
        if pat != "*" and pat != hit.pattern:
            continue
        needle = e.get("contains")
        if needle and needle not in hit.text:
            continue
        if not _spot_ok(hit, e):
            continue
        return e["path"] + (f" [{pat}]" if pat != "*" else "")
    return None


# ---------------------------------------------------------------- scanning

def _is_text(raw: bytes) -> bool:
    return b"\x00" not in raw[:8192]


def _python_comment_lines(src: str) -> set[int]:
    """Line numbers that are comment or docstring-only in Python source.

    A docstring/expression string is a STRING token that opens a logical line
    and is followed by NEWLINE: it is documentation, never sent anywhere. A
    string assigned, returned or passed is code and can reach a prompt.
    """
    lines: set[int] = set()
    try:
        toks = list(tokenize.generate_tokens(io.StringIO(src).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return lines
    prev_sig = tokenize.NEWLINE
    for i, tok in enumerate(toks):
        if tok.type == tokenize.COMMENT:
            lines.add(tok.start[0])
        elif tok.type == tokenize.STRING and prev_sig in (
                tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.NL):
            nxt = next((t for t in toks[i + 1:] if t.type not in (tokenize.NL, tokenize.COMMENT)), None)
            if nxt is None or nxt.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
                lines.update(range(tok.start[0], tok.end[0] + 1))
        if tok.type not in (tokenize.NL, tokenize.COMMENT):
            prev_sig = tok.type
    return lines


_LINE_COMMENT = re.compile(r"^\s*(?:#|//|\*|/\*|<!--|--|;)")

C_STYLE = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".css", ".scss",
           ".html", ".htm", ".vue", ".svg")


def _c_comment_lines(src: str) -> set[int]:
    """Lines that are ENTIRELY comment in C-style/markup sources: inside a
    /* ... */ or <!-- ... --> block (incl. JSX {/* */}), or starting with //.
    Approximate on purpose: a line that mixes code and a comment counts as
    code, so the gate errs toward blocking."""
    lines: set[int] = set()
    close = None
    for ln, line in enumerate(src.splitlines(), 1):
        st = line.strip()
        if close:
            lines.add(ln)
            if close in st:
                close = None
            continue
        bare = st[1:].lstrip() if st.startswith("{") else st
        if bare.startswith("//"):
            lines.add(ln)
        elif bare.startswith("/*"):
            lines.add(ln)
            if "*/" not in bare[2:]:
                close = "*/"
        elif bare.startswith("<!--"):
            lines.add(ln)
            if "-->" not in bare[4:]:
                close = "-->"
    return lines


_DOC_SUFFIX = (".md", ".txt", ".rst")
# Vendor lockfiles carry third-party maintainers' addresses and repo URLs.
# Only the detectors that find OUR infrastructure in them run (a private
# registry URL in package-lock.json is a real leak; a maintainer's
# address is not).
LOCKFILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
             "Pipfile.lock", "uv.lock", "Cargo.lock", "npm-shrinkwrap.json"}
_LOCKFILE_DETECTORS = {"cloud_registry", "bucket", "saas_tenant_host", "public_ipv4"}
# Binary assets that can carry text metadata (PNG tEXt/iTXt, EXIF, XMP, PDF
# info): we pull printable runs out of them and run the name/email/domain
# detectors over those. Fonts and audio are vendor bytes and are skipped.
BINARY_STRINGS_SUFFIX = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".icns", ".pdf"}
_BINARY_DETECTORS = {"email_address", "saas_tenant_host", "cloud_registry", "bucket"}
_PRINTABLE_RUN = re.compile(rb"[\x20-\x7e]{6,}")


# Test and preview files. Shapes that are protocol constants in product code
# are fixtures here, and a few fixture-only relaxations apply (see scan_text).
FIXTURE_PATH = re.compile(
    r"(^|/)(tests?|__tests__|__preview__|journeys|e2e|fixtures?)(/|$)"
    r"|\.(test|spec)\.[jt]sx?$|(^|/)test_[^/]*\.py$|(^|/)conftest\.py$")

# A credential-shaped string whose body SPELLS that it is fake. A real key is
# random base62 and does not contain these words; only fixture files get this.
_FAKE_TOKEN = re.compile(
    r"(?i)fake|test|placeholder|dummy|sentinel|example|not-a-real|xyz|secret-value|"
    r"abcdefghij|0123456789|a{8}|b{8}|in-the-bot-slot")


def is_fixture_path(rel: str) -> bool:
    return bool(FIXTURE_PATH.search(rel))


def _role_mailbox(addr: str) -> bool:
    local = addr.lower().split("@", 1)[0].split("+", 1)[0]
    return local in _ROLE_LOCAL


def _comment_lines_for(rel: str, text: str) -> set[int]:
    if rel.endswith(".py"):
        return _python_comment_lines(text)
    if rel.endswith(C_STYLE):
        return _c_comment_lines(text)
    return set()


def scan_text(rel: str, text: str, roster: Roster | None | bool = True,
              *, binary_strings: bool = False) -> list[Hit]:
    """Every hit in one file's text.

    roster: a Roster, None (no roster), or True = load from $NEO_LEAK_ROSTER.
    binary_strings: the text is printable runs pulled out of a binary asset;
    only the detectors that mean something there run.
    """
    if roster is True:
        roster = load_roster()
    hits: list[Hit] = []
    comment_lines = set() if binary_strings else _comment_lines_for(rel, text)
    is_doc = rel.endswith(_DOC_SUFFIX)
    is_lock = rel.rsplit("/", 1)[-1] in LOCKFILES
    roster_rx = roster.compiled() if roster else []
    fixture = is_fixture_path(rel)
    for ln, line in enumerate(text.splitlines(), 1):
        in_comment = is_doc or ln in comment_lines or bool(_LINE_COMMENT.match(line))
        for pid, sev, rx, _ in PATTERNS:
            for m in rx.finditer(line):
                if fixture and pid.startswith("token_") and _FAKE_TOKEN.search(m.group(0)):
                    sev = "note"  # a test's sk-ant-...-fake-token: spelled fake, not random
                hits.append(Hit(rel, ln, pid, sev, m.group(0)[:80], line.strip()[:200]))
        for pid, rx, sev_c, sev_n, _desc, flt, redact in DEEP:
            if binary_strings and pid not in _BINARY_DETECTORS:
                continue
            if is_lock and pid not in _LOCKFILE_DETECTORS:
                continue
            for m in rx.finditer(line):
                if flt is not None and not flt(m, line):
                    continue
                if fixture and pid == "email_address" and _role_mailbox(m.group(0)):
                    continue
                sev = sev_n if in_comment else sev_c
                if callable(sev):
                    sev = sev(m, line)
                if redact:
                    hits.append(Hit(rel, ln, pid, sev, _redact(m.group(0)),
                                    "<line withheld: token-like value>"))
                else:
                    hits.append(Hit(rel, ln, pid, sev, m.group(0)[:80], line.strip()[:200]))
        for pid, sev_c, sev_n, rx in roster_rx:
            for m in rx.finditer(line):
                if binary_strings and pid == "roster_client" and len(m.group(0)) < 5:
                    continue  # any-case "abc" turns up by chance in compressed image bytes
                h = Hit(rel, ln, pid, sev_n if in_comment else sev_c,
                        m.group(0)[:80], line.strip()[:200])
                h.spot = (line, *m.span())
                hits.append(h)
    return hits


def scan_path_name(rel: str, roster: Roster | None) -> list[Hit]:
    """A file NAMED after the org ships its identity even when its bytes are
    clean (logos/<org>-wordmark.png, skills/users/<person>/)."""
    if not roster:
        return []
    hits = []
    low = rel.lower()
    for kind in ("person", "person_first", "org", "client", "product", "domain", "host", "ident", "mailbox"):
        for term in roster.terms.get(kind, []):
            t = re.escape(term.lower()).replace(r"\ ", r"[\s_.-]*")
            if re.search(r"(?<![a-z0-9])" + t + r"(?![a-z0-9])", low):
                hits.append(Hit(rel, 0, "roster_path", "block", term, rel))
                break
    return hits


# Files this large are still scanned (a built SPA chunk is often > 2 MB); only
# something past HARD_MAX_BYTES is refused unscanned, and that is BLOCKING: an
# artifact must never ship bytes the gate did not read.
HARD_MAX_BYTES = 64 * 1024 * 1024


def scan_file(root: Path, p: Path, allow: list[dict], roster: Roster | None) -> list[Hit]:
    rel = p.relative_to(root).as_posix()
    hits = scan_path_name(rel, roster)
    suffix = p.suffix.lower()
    try:
        size = p.stat().st_size
    except OSError:
        return hits
    if size > HARD_MAX_BYTES:
        hits.append(Hit(rel, 0, "unscanned_file", "block", f"{size} bytes",
                        f"larger than {HARD_MAX_BYTES} bytes: not scanned"))
    elif suffix in BINARY_STRINGS_SUFFIX:
        try:
            raw = p.read_bytes()
        except OSError:
            return hits
        runs = b"\n".join(_PRINTABLE_RUN.findall(raw)).decode("ascii", "replace")
        hits += scan_text(rel, runs, roster, binary_strings=True)
        for h in hits:
            if h.line:
                h.text = "(metadata string in binary asset) " + h.text[:150]
    elif suffix in TEXT_SUFFIX_SKIP:
        pass
    else:
        try:
            raw = p.read_bytes()
        except OSError:
            return hits
        if _is_text(raw):
            hits += scan_text(rel, raw.decode("utf-8", "replace"), roster)
    for h in hits:
        h.allowed_by = _allowed(h, allow)
    return hits


def _excluded(rel: str, excludes: list[str]) -> bool:
    """rel (posix, relative to the scan root) matches an --exclude glob. "x/**"
    and "x" both drop the directory x and everything under it."""
    for g in excludes:
        base = g[:-3] if g.endswith("/**") else g.rstrip("/")
        if fnmatch.fnmatchcase(rel, g) or fnmatch.fnmatchcase(rel, base):
            return True
    return False


def scan_tree(root: str | os.PathLike, allowlist: list[dict] | None = None,
              roster: Roster | None | bool = True,
              exclude: list[str] | None = None) -> list[Hit]:
    """Scan every file under root. roster=True loads $NEO_LEAK_ROSTER (if set).
    exclude: globs (relative to root) for local state that does not ship."""
    if roster is True:
        roster = load_roster()
    root = Path(root)
    allow = allowlist or []
    excl = list(exclude or [])
    hits: list[Hit] = []
    for dirpath, dirnames, filenames in os.walk(root):
        reldir = Path(dirpath).relative_to(root).as_posix()
        reldir = "" if reldir == "." else reldir + "/"
        dirnames[:] = sorted(d for d in dirnames
                             if d not in (".git", "node_modules", "__pycache__")
                             and not _excluded(reldir + d, excl))
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            if p.is_symlink() or _excluded(reldir + fn, excl):
                continue
            hits += scan_file(root, p, allow, roster)
    return hits


def blocking(hits: list[Hit]) -> list[Hit]:
    return [h for h in hits if h.severity == "block" and not h.allowed_by]


# ---------------------------------------------------------------- reporting

def summarize(hits: list[Hit]) -> dict:
    by_pattern: dict[str, int] = {}
    files: set[str] = set()
    for h in blocking(hits):
        by_pattern[h.pattern] = by_pattern.get(h.pattern, 0) + 1
        files.add(h.file)
    return {
        "blocking": len(blocking(hits)),
        "blocking_files": len(files),
        "allowed": sum(1 for h in hits if h.allowed_by),
        "notes": sum(1 for h in hits if h.severity == "note" and not h.allowed_by),
        "by_pattern": dict(sorted(by_pattern.items(), key=lambda kv: -kv[1])),
    }


def markdown(hits: list[Hit], *, max_lines_per_file: int = 12, include_notes: bool = False) -> str:
    out = []
    s = summarize(hits)
    out.append(f"**{s['blocking']} blocking hits in {s['blocking_files']} files** "
               f"({s['allowed']} allowlisted, {s['notes']} comment/doc name notes)\n")
    out.append("| pattern | hits |\n|---|---|")
    for k, v in s["by_pattern"].items():
        out.append(f"| {k} | {v} |")
    out.append("")
    groups: dict[str, list[Hit]] = {}
    for h in hits:
        if h.allowed_by:
            continue
        if h.severity == "note" and not include_notes:
            continue
        groups.setdefault(h.file, []).append(h)
    for f in sorted(groups, key=lambda f: (-len(groups[f]), f)):
        hs = groups[f]
        pats = sorted({h.pattern for h in hs})
        out.append(f"### `{f}` — {len(hs)} ({', '.join(pats)})")
        for h in hs[:max_lines_per_file]:
            t = h.text.replace("`", "'")
            out.append(f"- L{h.line} `{h.pattern}` `{h.match}` — {t[:140]}")
        if len(hs) > max_lines_per_file:
            out.append(f"- … {len(hs) - max_lines_per_file} more")
        out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------- migration plan

PROMPT_MIN_CHARS = 300


def _py_units(text: str):
    """(string spans, named spans) for a Python source; ([], []) if it won't parse."""
    import ast
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return [], []
    strings, named = [], []
    parent: dict = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    for node in ast.walk(tree):
        end = getattr(node, "end_lineno", None)
        if end is None:
            continue
        if isinstance(node, ast.JoinedStr) or (
                isinstance(node, ast.Constant) and isinstance(node.value, str)
                and not isinstance(parent.get(node), ast.JoinedStr)):
            val = (node.value if isinstance(node, ast.Constant) else
                   "".join(v.value for v in node.values
                           if isinstance(v, ast.Constant) and isinstance(v.value, str)))
            size = len(val)
            par = parent.get(node)
            is_default = (isinstance(par, ast.Call) and node in par.args[1:]
                          and getattr(par.func, "attr", getattr(par.func, "id", ""))
                          in ("get", "getenv"))
            is_doc = isinstance(par, ast.Expr)
            strings.append((node.lineno, end, size, "doc" if is_doc else is_default, val))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            named.append((node.lineno, end, node.name))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            tgts = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in tgts if isinstance(t, ast.Name)]
            if names:
                named.append((node.lineno, end, names[0]))
    return strings, named


def migration_plan(root: str | os.PathLike, hits: list[Hit]) -> list[dict]:
    """Where each blocking hit in Python code should move, per enclosing unit.

    kind "prompt"   -> a long instruction string: becomes an ORG SKILL row
    kind "default"  -> an os.environ.get/getenv default: becomes an ORG SETTING
    kind "literal"  -> any other literal: an org setting or an identity lookup
    kind "docstring"-> documentation only: neutral wording, no behaviour change
    kind "code"     -> not inside a string (identifiers etc.): rename/refactor
    """
    root = Path(root)
    units: dict[tuple[str, str, str], dict] = {}
    cache: dict[str, tuple] = {}
    for h in blocking(hits):
        if not h.file.endswith(".py"):
            continue
        if h.file not in cache:
            try:
                cache[h.file] = _py_units((root / h.file).read_text("utf-8", "replace"))
            except OSError:
                cache[h.file] = ([], [])
        strings, named = cache[h.file]
        inside = [s for s in strings if s[0] <= h.line <= s[1]]
        if inside:
            # Smallest span wins; on a tie (two strings on one line) the one
            # that actually contains the match.
            lo, hi, size, is_default, _ = min(
                inside, key=lambda s: (s[1] - s[0], h.match not in s[4]))
            kind = ("docstring" if is_default == "doc" else
                    "prompt" if size >= PROMPT_MIN_CHARS else
                    "default" if is_default else "literal")
        else:
            kind = "code"
        owners = [n for n in named if n[0] <= h.line <= n[1]]
        owner = min(owners, key=lambda n: n[1] - n[0])[2] if owners else "<module>"
        key = (h.file, owner, kind)
        u = units.setdefault(key, {"file": h.file, "unit": owner, "kind": kind,
                                   "hits": 0, "lines": [], "patterns": {}})
        u["hits"] += 1
        if h.line not in u["lines"]:
            u["lines"].append(h.line)
        u["patterns"][h.pattern] = u["patterns"].get(h.pattern, 0) + 1
    order = {"prompt": 0, "default": 1, "literal": 2, "docstring": 3, "code": 4}
    return sorted(units.values(), key=lambda u: (order[u["kind"]], -u["hits"], u["file"]))


def migration_markdown(plan: list[dict]) -> str:
    target = {"prompt": "org skill", "default": "org setting (org_config)",
              "literal": "org setting / identity lookup",
              "docstring": "neutral wording", "code": "refactor"}
    out = ["| kind -> target | file | unit | hits | lines |", "|---|---|---|---|---|"]
    for u in plan:
        ls = u["lines"]
        span = f"{ls[0]}-{ls[-1]}" if len(ls) > 1 else str(ls[0])
        out.append(f"| {u['kind']} -> {target[u['kind']]} | `{u['file']}` | `{u['unit']}` "
                   f"| {u['hits']} | {span} |")
    return "\n".join(out)


# ---------------------------------------------------------------- git-ref mode

def export_ref(repo: Path, ref: str, dest: Path, *, apply_excludes: bool = True,
               profile: str = "artifact") -> dict:
    """git archive <ref> into dest, then apply neo/release/EXCLUDE (unless told not to)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from neo_release import export_tree  # local import: no cycle at module load
    return export_tree(repo, ref, dest, None if apply_excludes else [], profile=profile)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("path", nargs="?", help="tree to scan")
    ap.add_argument("--git-ref", help="scan this ref of --repo (EXCLUDE applied)")
    ap.add_argument("--repo", default=str(REPO))
    ap.add_argument("--allowlist", default=str(DEFAULT_ALLOWLIST))
    ap.add_argument("--node-modules", default=None,
                    help="the installed web/node_modules a built web app came from; needed for "
                         "allowlist entries with 'vendor'")
    ap.add_argument("--roster", default=None,
                    help=f"publisher roster of names/customers/products (else ${ROSTER_ENV}); "
                         "kept OUTSIDE the tree so this tool carries no org's names")
    ap.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                    help="skip paths matching GLOB (relative to the scanned tree; 'dir/**' "
                         "drops a directory). For local state that never ships: a venv, a "
                         "generated .env, build output")
    ap.add_argument("--require-roster", action="store_true",
                    help="exit 2 when no roster is configured (use for release builds)")
    ap.add_argument("--no-excludes", action="store_true",
                    help="with --git-ref: scan the WHOLE ref, ignoring EXCLUDE (source-release audit)")
    ap.add_argument("--profile", choices=("artifact", "source"), default="artifact",
                    help="with --git-ref: artifact = EXCLUDE + EXCLUDE.artifact-only (server tarball); "
                         "source = EXCLUDE only (public source tree: keeps tests and clients)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--markdown", action="store_true")
    ap.add_argument("--notes", action="store_true", help="include comment-name notes in --markdown")
    ap.add_argument("--migration-plan", action="store_true",
                    help="group blocking Python hits by enclosing unit: prompt -> org skill, "
                         "env default / literal -> org setting")
    args = ap.parse_args(argv)

    try:
        allow = load_allowlist(args.allowlist)
    except AllowlistError as exc:
        print(f"leakcheck: {exc}", file=sys.stderr)
        return 2

    try:
        roster = load_roster(args.roster or os.environ.get(ROSTER_ENV)
                             or (DEFAULT_ROSTER if DEFAULT_ROSTER.is_file() else None))
    except RosterError as exc:
        print(f"leakcheck: {exc}", file=sys.stderr)
        return 2
    if roster is None:
        msg = (f"leakcheck: NO ROSTER (--roster, ${ROSTER_ENV} or {DEFAULT_ROSTER}): "
               "person/customer/product names are NOT checked, only generic shapes")
        print(msg, file=sys.stderr)
        if args.require_roster:
            return 2

    tmp = None
    if args.git_ref:
        tmp = tempfile.TemporaryDirectory(prefix="neo-leak-")
        export_ref(Path(args.repo), args.git_ref, Path(tmp.name),
                   apply_excludes=not args.no_excludes, profile=args.profile)
        root = Path(tmp.name)
    elif args.path:
        root = Path(args.path)
    else:
        ap.error("give a path or --git-ref")
    allow = bind_vendor(allow, args.node_modules, root / "web" / "package-lock.json")
    try:
        hits = scan_tree(root, allow, roster, exclude=args.exclude)
        plan = migration_plan(root, hits) if args.migration_plan else None
    finally:
        if tmp:
            tmp.cleanup()

    if plan is not None:
        print(json.dumps(plan, indent=1) if args.json else migration_markdown(plan))
        return 1 if blocking(hits) else 0

    if args.json:
        print(json.dumps({"summary": summarize(hits),
                          "hits": [asdict(h) for h in hits]}, indent=1))
    elif args.markdown:
        print(markdown(hits, include_notes=args.notes))
    else:
        s = summarize(hits)
        for h in blocking(hits)[:200]:
            print(f"{h.file}:{h.line}: [{h.pattern}] {h.match}")
        print(f"leakcheck: {s['blocking']} blocking hit(s) in {s['blocking_files']} file(s); "
              f"{s['allowed']} allowlisted; {s['notes']} notes", file=sys.stderr)
    return 1 if blocking(hits) else 0


if __name__ == "__main__":
    sys.exit(main())
