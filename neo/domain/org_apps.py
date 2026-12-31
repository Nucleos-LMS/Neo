"""Runtime app layer — org-level integrations that live in the DB, not git.

WHY: "echo adding new apps shouldn't just push to git tree
as these are kind of deployment specific — different orgs and users may have
different apps and customizations." Neo had been growing the checked-in
registry (airbnb/booking/hotels rows) with entries that are really
THIS org's configuration. The git tree is the product; which apps an org has
turned on is data.

WHAT LIVES HERE vs THE TREE. An app whose behavior is fully DECLARATIVE — a
captured browser session, an API key with a token file, a service account —
is a row: slug, name, kind, identity_mode, category, icon, token/flag files.
Those belong in the ``org_apps`` table and take effect immediately, no commit,
no restart. An app that needs CODE (an OAuth callback route, a wrapper with
logic) still goes through the selfmod-branch flow; only its org-specific
enablement should ever be a row.

OWNERSHIP + SHARING: "any user (org based by default, not
external invited users) should be able to make apps and set them to be
private, shared with individual users external or internal, shared within
org … It is editing echo itself that needs to be admin gated." So apps follow
the same model as tasks and devices — creator-owned, DEFAULT PRIVATE, shared
per person or org-wide — and the admin gate stays where it belongs, on
workspace_guard (self-modification), not here.

  visibility: private (default) | org | org_guests | public
    - private:    owner + explicit per-person shares
    - org:        every org MEMBER (guests still need a share)
    - org_guests: org members + external invited users (guests)
    - public:     REFUSED for now — "we will wait on public until we can put
                  better security safeguards in place". The enum knows it so
                  rows never need migrating when it lands.

Security shape:
  - creators must be ORG members (member/admin/super_admin/owner) — a guest
    row can view what's shared with them, never mint apps.
  - kinds are whitelisted; "oauth" is deliberately NOT registrable at runtime
    (an OAuth app without its callback code is a dead Connect button, and a
    row must never be able to point auth flows somewhere new).
  - identity_mode is REQUIRED, same as the static registry (Phase C) — the
    credential choke point dispatches on it.
  - slugs must not shadow a built-in registry row.
  - edit/delete/share: the OWNER (or a super-admin, for cleanup).
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import os
import re
import sqlite3
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import threading
import time
from fnmatch import fnmatchcase
import uuid
from pathlib import Path
from typing import Any

log = logging.getLogger("org_apps")

_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
# "app" (Avery: "a connector to an app ... is a connection") is a
# USER-GENERATED APP: a UI + data record with NO credential. The other three
# are CONNECTIONS to an external service. The two are different citizens —
# connections live on the Connections page; app records are what the apps
# gallery, the launcher and the start-page picker show.
# "service" is an "app" that also runs a PROCESS: static files
# plus a server on loopback that nginx proxies to, with identity decided by
# /t/<token>/_echo/authz rather than by a sign-in the app invented. It is a
# user-generated app, not a connection — same citizenship as "app".
# "oauth" (slice S1 of Slack de-hardcoding): a connection whose
# OAuth parameters live in the record's ``oauth`` block and are served by the
# ONE generic /auth/<slug>/start + callback engine (neo/domain/app_auth.py).
ALLOWED_KINDS = ("api_key", "browser_session", "service_account", "app", "service",
                 "oauth")
# Of those, the kinds that actually HOLD a credential of their own. An "app"
# is a UI and a "service" is a process: neither stores a key, so neither files
# one. See the token_file/flag_file defaults in add_app for why that matters.
CREDENTIAL_KINDS = ("api_key", "browser_session", "service_account", "oauth")
CONNECTION_KINDS = ("api_key", "browser_session", "service_account", "oauth")
# Kinds that may carry UI files. A connection stores a credential and has no
# pages; both app kinds do.
UI_KINDS = ("app", "service")

# Loopback ports a service app may be assigned. Neo picks; the record never
# chooses, because two apps choosing the same number is a collision that only
# shows up as the second one silently failing to bind.
SERVICE_PORT_RANGE = (18500, 18599)
_UNIT_RE = re.compile(r"^neo-app-[a-z][a-z0-9_]{1,40}\.service$")
# Fields ECHO writes onto a record and no caller may set. They are absent
# from ALLOWED_FIELDS so ``update_app`` keeps refusing them as a CHANGE, and
# listed here so ``validate_spec`` tolerates a record that already CARRIES
# one. Without the split, assigning a port made the record permanently
# un-editable: every later update_app re-validated the merged spec and died
# on "unknown fields: ['port']" (caught by the lifecycle tests).
# "kept_files": the credential names it had before its kind changed (add_app).
MANAGED_FIELDS = ("port", "kept_files")
# One path segment, no dots and no slashes: it becomes part of an nginx
# `location ~ ^/t/(?<echo_token>[A-Za-z0-9_.-]+)/<prefix>/` regex.
_API_PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
ALLOWED_IDENTITY = ("personal", "org", "split")
# Declarative fields a runtime row may set. Everything else (validate_fn,
# start_route, oauth_client_file, setup recipes) is code and stays in-tree.
ALLOWED_FIELDS = (
    "slug", "display_name", "kind", "identity_mode", "per_user_only",
    "category", "icon", "token_file", "flag_file", "actions", "note",
    "key_help", "key_url",
    # Declarative connection data, so a record can describe how to
    # reach and verify a service without shipping a Python wrapper. STILL not
    # settable: validate_fn, start_route, oauth_client_file, setup — those are
    # code or a rendered URL, and a record is attacker-controlled input.
    "api_base_url", "validate_endpoint", "auth_header_style", "api_docs",
    "own_address", "login_url", "warm_url",
    # Which GET paths of this API only read, e.g. ["/orders", "/orders/*"]. A
    # task's call to any other path asks the person (app_sends._why_ask).
    "read_paths",
    # How to RUN a kind="service" app. "port" is deliberately
    # absent — Neo assigns it (assign_service_port), a record cannot ask
    # for one and so cannot collide with another app or with a real port.
    "start_command", "health_path", "db", "api_prefix",
    # The service's OWN userspace, e.g.
    #   {"distro": "ubuntu", "suite": "noble",
    #    "packages": ["jq", "curl"]}
    # Built by app_image from signature-verified Ubuntu archives into a
    # content-addressed rootfs and used as the unit's RootDirectory=, so an
    # app can run binaries the host does not have WITHOUT anything being
    # installed on the host. Data, not code: a closed distro/suite set and
    # package NAMES only — no URLs, no versions, no scripts.
    "runtime_image",
    # A PRIVATE NETWORK for a kind="service" app, e.g.
    #   {"tun": true, "allow": ["vpn.example.com", "10.20.0.0/24"],
    #    "caps": ["CAP_SETUID", "CAP_SETGID"], "scratch": ["/opt/example"]}
    # The service then runs in its OWN user+net+mount+pid namespaces
    # (app_private_net): /dev/net/tun and the declared capabilities exist only
    # inside that user namespace, the host's routes, links and resolv.conf
    # are never touched, and the namespace reaches exactly the declared
    # hosts (via a zero-capability relay) and CIDRs (via whatever tunnel the
    # app itself builds) plus its own egress proxy. The ONE field that buys
    # capabilities, so the VALUE is gated: only a super admin sets or changes
    # it, and that approval is pinned to the value's sha256
    # (org_app_private_net_approvals). Which program uses the tun is the
    # app's own code; Neo names no vendor.
    "private_network",
    # App-owned files laid READ-ONLY into the app's runtime image
    # at app_private_net.IN_ARTIFACTS/<file>, e.g.
    #   [{"file": "client.tar.gz", "sha256": "<64 hex>"}]
    # Read from the app's OWN store ($ECHO_APP_SERVICE_ROOT/<slug>/artifacts/),
    # sha256-verified at every build and part of the image id. Never fetched,
    # never executed by Neo: the app's own code decides what to do with them.
    "artifacts",
    # WHICH machine this app's automation runs on. A
    # browser_session app's session lives in ONE Chrome profile, so the device
    # is part of the app's run configuration — not something to guess at
    # dispatch. Without it, devices.pick_device() hands back whichever paired
    # box heartbeated most recently: with two live devices a walker can
    # hit device A (signed in) on one run and device B (signed out) on
    # the next. A device_id string; the sandbox refuses rather than falling
    # back to another box, because a silent fallback IS the bug.
    "device",
    # Which Chromium PROFILE (its own --user-data-dir,
    # its own cookie jar) this app's home-VM runs use, e.g. "photos". Google
    # scores a browser by its whole jar, so one account's sign-in must never
    # share a profile with another's. A name ([a-z0-9_-], 1-40), "default"
    # for the VM's original profile; "scratch" is reserved for tasks with no
    # profile. Absent = runs drive the front window as before.
    "vm_profile",
    # When this record's own script runs, and where its result
    # lands. A cadence is data: a card that refreshes itself needs no commit.
    "schedule",
    # Declarative behaviour. A rule is DATA walked by
    # app_rules.evaluate — never code, never eval'd. This is what lets a
    # finding like "a transaction needs a receipt when its receipts list is
    # empty" be a setting Neo derived from a real payload, instead of a
    # guess committed to a repo that runs as root.
    "rules",
    # Extra registrable domains an app's AUTOMATION may reach
    # (an SSO host, a CDN the login page needs). The sandbox's egress proxy
    # allows the record's URL domains plus these — nothing else. Owner-edit
    # only, like every field; data, never code.
    "egress_domains",
    # EXTERNAL INSTALLS. An admin of ANOTHER
    # organisation's Google Workspace installs this app read-only and picks
    # what it should look at (neo/domain/app_installs.py). Read-only scopes
    # only; the OAuth client is an operator-placed file named from the slug,
    # never a field here, so a record cannot point itself at a credential.
    "install",
    # Slack de-hardcoding S2: the ORG credentials this app runs
    # on, e.g. {"bot": {"what": "…", "prefix": "xoxb-"}}. Each is a vault
    # system secret whose name and label are DERIVED from (slug, key) —
    # neo/domain/app_credentials.py; a record never names a location.
    "org_credentials",
    # Narrow who may read / write a SHARED app-data
    # key to the app's managers (app_ui.data_acl_rule). Only narrows.
    "data_acl",
    # What this app READS from the person's other connections, by name and path
    # (app_reads.validate_reads). Needs the `connections` permission.
    "reads",
    # ENTITLEMENTS. A record DECLARES the capabilities its
    # automation needs; a human GRANTS them once (org_app_permissions), and
    # the sandbox enforces exactly the granted set. This is the iOS model
    # (installing an app never needs an operating-system
    # update): adding a capability to an app becomes DATA, where
    # growing one ad-hoc boolean field per capability made every new app
    # need a schema change — i.e. an OS release.
    "permissions",
    # Should the server's headless browser report the values a desktop Chrome
    # reports (user agent, plugins, graphics)? Declarative because it is a
    # property of the SITE, not of Neo: amazon.com answers headless Chromium
    # on this server with an empty 202. Our own pages do not need it. Opt-in
    # per record, never global. Ignored on a device_browser run, which already
    # uses the person's own Chrome (see neo/domain/browser_stealth.py).
    "stealth",
    # CAPABILITIES THIS ACCOUNT PROVIDES, e.g.
    # ("mail:microsoft_graph",). The same vocabulary the committed registry
    # rows use, so a provider can move from the tree to a record without the
    # platform interface noticing. Validated against a closed set: a record is
    # attacker-controlled input, so an unknown capability or protocol is
    # REFUSED, never stored for some later code path to trust.
    "provides",
    # HOME DASHBOARD surface (Avery: "dashboard apps can be a
    # subset of echo apps"). A record that sets this is offered as a card in
    # the per-user Home grid picker. Data, like every field:
    #   {"mode": "auto"|"widget"|"launcher"|"stat",
    #    "subtitle": "<one line>", "data_key": "<key in the app data store>",
    #    "path": "card.html"}
    # widget iframes the app's own UI (its own origin, per-viewer token, so
    # auth stays per user); launcher is an icon shortcut; auto picks widget
    # iff the app ships a UI. "path" is the page INSIDE the
    # app's UI the widget frames instead of index.html — a compact card the
    # app ships for Home, so a full portal is not squeezed into a tile
    # (Avery: "I see the whole app in a small card it doesn't fit in"). A
    # relative path under the app's own token prefix, nothing else. "stat" is rendered NATIVELY by Home from the
    # app's own data store (dashboard.data_key, default "card") — no iframe,
    # which means no cross-origin frame and no app HTML on the page. The
    # stored layout itself is per-user data in user_settings — this field
    # only says "this app can be a card".
    "dashboard",
    # NAMED ACTIONS the app's UI may ask Neo to perform AS THE
    # VIEWER, with the viewer's OWN connected account (Avery: "anyone can view
    # the OU Manager, but to make changes you need your own admin account
    # connected"). Data, validated by neo.domain.app_actions.validate_actions:
    #   {"set_policy": {"label": "...", "connection": "tenant_gadmin",
    #                   "executor": "google_admin", "op": "policies.set"}}
    # or a sandboxed script entry ({"entry": "fn", "connection": ...}). The
    # scope an action may touch is NOT on the record — it is per-connection
    # policy a super admin owns (app_action_scopes), so an app owner cannot
    # widen what a viewer's credential reaches by editing their own record.
    # Named app_actions because "actions" already means the connection
    # verbs (pause/enable/disconnect) on every record.
    "app_actions",
    # A kind="oauth" record's provider parameters (authorize +
    # token URLs, scopes, how to read the token response). DATA validated by
    # neo.domain.app_auth.validate_oauth; the start route, client file and
    # setup credential file are DERIVED from the slug, never stored.
    "oauth",
)

def valid_card_path(path) -> bool:
    """A ``dashboard.path`` that can only ever point INSIDE the app's own UI.

    The widget appends it to the app's per-viewer token URL, so anything that
    could escape that prefix — a scheme, a leading slash, a ``..`` segment, a
    query/fragment — is refused rather than normalised."""
    if not isinstance(path, str):
        return False
    p = path.strip()
    if not p or len(p) > 120 or p != path:
        return False
    # No scheme of any kind (":" anywhere), no absolute path, no query or
    # fragment, no backslash, no whitespace.
    if p.startswith("/") or any(ch in p for ch in (":", "?", "#", "\\", " ")):
        return False
    return all(seg and seg not in (".", "..") for seg in p.split("/"))


# Dashboard card render modes — closed set, same reasoning as everything else
# here: a record is attacker-controlled input.
_DASHBOARD_MODES = ("auto", "widget", "launcher", "stat")

# === HOME DASHBOARD BUILT-IN TILES ==========================================
# The Home grid's shipped widgets. Each renders the REQUESTER'S OWN data (their
# mail, calendar, devices, tasks) through requester-scoped endpoints, so every
# signed-in person, guests included, may add any of them. Anything that shows
# an ORGANISATION's data is an app with its own card, and the app's sharing
# decides who sees it.
#
# "hello" is the one default tile: a new user's Home starts as just the
# greeting card (deletable + configurable like everything else).
HOME_TILES: dict[str, dict[str, str]] = {
    "hello":    {"title": "Hello",
                 "subtitle": "Greeting, your next meeting, and what needs you"},
    "inbox":    {"title": "Inbox",
                 "subtitle": "Your latest mail, reply with Neo"},
    "triage":   {"title": "Inbox flags",
                 "subtitle": "Mail Neo flagged for you, by priority"},
    "meetings": {"title": "Today's meetings",
                 "subtitle": "Your calendar with prep threads"},
    "activity": {"title": "Recent tasks",
                 "subtitle": "Your latest Neo tasks across every channel"},
    "devices":  {"title": "Connected devices",
                 "subtitle": "Your paired machines and their bridges"},
}

# capability -> the protocols this platform can actually speak for it. Closed
# on purpose; each protocol is real adapter code, while the APPS on top of it
# are an open set.
PROVIDES: dict[str, tuple[str, ...]] = {
    "mail": ("microsoft_graph", "gmail"),
    # The calendar capability, same shape. Must stay
    # equal to neo.domain.calendars.CALENDAR_PROTOCOLS (pinned by a test).
    "calendar": ("microsoft_graph", "google_calendar"),
}

# The entitlement vocabulary: what an app may ASK for, and the sentence a
# human reads before granting it. Closed set on purpose — a record is
# attacker-controlled input, so an unknown permission is refused, never
# ignored and never trusted by some later code path.
PERMISSIONS: dict[str, str] = {
    "device_browser":
        "Run this app in the browser on your OWN computer instead of one on "
        "the server. Needed when the site does not work from a server. The run "
        "uses your signed-in Chrome and closes only the tab it opened.",
    "files":
        "Hand this app files you have approved, so its script can upload them "
        "into the site's own file picker. The run can read only the files "
        "attached to that run, and nothing else of yours.",
    "voice_events":
        "Let this app react while you talk to Neo by voice: an action it "
        "declares runs when Neo starts or stops speaking, or when you start "
        "talking (for example, lowering music). It runs with your own "
        "connected account, only if you turned on app voice hooks in "
        "Settings.",
    # Google refuses sign-in from a browser under automation (CDP) or on a
    # server, so a personal Google account cannot be used from either the
    # server browser or device_browser. This one drives a
    # plain Chromium in a small VM on the owner's own Mac, by screenshots and
    # mouse/keyboard only (neo/domain/home_vm.py). Pinned to the record's
    # `device`, and only the device's OWNER can run it.
    "home_vm":
        "Let this app use the browser in the Neo VM on your own Mac, by looking at its screen and moving its mouse and "
        "keyboard. It reaches only that VM's browser, which you sign in to "
        "yourself; nothing else on your Mac. Uses the Mac named on the app, or "
        "else your Mac whose VM last worked. Runs only while that Mac is awake "
        "with Neo Desktop's terminal turned on.",
    # A service app normally lives on, and may
    # reach, only its own loopback address. This keeps the older shape, where
    # it can reach EVERY service on this server's loopback (Neo's own web app
    # included). Only for an app that depends on a host-local tunnel or
    # daemon (for example, a local agent tunnel).
    "host_loopback":
        "Let this service app reach programs running on Neo's own server "
        "(for example a local tunnel it depends on). Without this it can "
        "reach only its own proxy. Grant it only to an app you trust as much "
        "as Neo itself.",
    # neo/domain/app_reads.py. The yes covers the record and the script as they
    # are now, and only runs for the person who gave it.
    "connections":
        "Let this app read, never change, the connected services listed on it, "
        "with your own sign-ins, and notify the people listed on it. Neo makes "
        "each call; the app never holds a key. Your yes ends when the app's "
        "script or settings change.",
}

# Entitlements that only make sense for one kind of app.
_PERMISSION_KINDS = {"device_browser": ("browser_session",),
                     "host_loopback": ("service",)}

#: One path of ``read_paths``, and after "?" the parameters it may be given
#: (/orders?page&limit). Never the whole API: the first part is written out.
READ_PATH_RE = re.compile(r"(?!.*/\.\.?([/?]|$))/[A-Za-z0-9._~-]+(/([A-Za-z0-9._~-]+|\*))*(/\*\*)?"
                          r"(\?[A-Za-z0-9._$\[\]-]+(&[A-Za-z0-9._$\[\]-]+)*)?")

# Which of the new fields belong to which kind. Cross-kind values are refused
# rather than ignored: a field nobody validated for THIS kind must never sit in
# a record waiting for a future code path to trust it.
_FIELDS_BY_KIND = {
    "api_key": ("api_base_url", "validate_endpoint", "auth_header_style",
                "api_docs", "own_address", "read_paths"),
    "browser_session": ("login_url", "warm_url", "device", "stealth"),
    "service_account": ("api_base_url", "api_docs"),
    # A user app is not a connection: it reaches no external service, so every
    # connection field is refused on it rather than stored-and-ignored.
    "app": (),
    "oauth": (),
}

# `schedule` is allowed on EVERY kind: it says when the record's own script
# runs and where its result lands, which is not a property of how the record
# authenticates. Keeping it out of _FIELDS_BY_KIND is deliberate -- a cadence
# is not a connection field.
_UNIVERSAL_FIELDS = ("schedule", "reads")

# A cadence is a closed vocabulary, not free text: the tick compares against
# these and an unknown string would silently never be due.
SCHEDULE_EVERY = {"15m": 900, "hourly": 3600, "daily": 86400,
                  "weekly": 604800, "monthly": 2592000}


def _schedule_problem(value) -> str | None:
    """Why this schedule is not storable, or None.

    Validated at write time so a typo is a refusal the author reads now,
    rather than a card that quietly never refreshes.
    """
    if not isinstance(value, dict):
        return "schedule must be an object, e.g. {\"every\": \"hourly\"}"
    every = value.get("every")
    if not isinstance(every, str) or every not in SCHEDULE_EVERY:
        return f"schedule.every must be one of {sorted(SCHEDULE_EVERY)}"
    writes = value.get("writes")
    if writes is not None:
        if not isinstance(writes, dict):
            return "schedule.writes must be an object"
        if not isinstance(writes.get("app"), str) or not writes["app"].strip():
            return "schedule.writes.app must name the app whose data store the result lands in"
        if not isinstance(writes.get("key"), str) or not writes["key"].strip():
            return "schedule.writes.key must name the data key to merge into"
        if writes.get("scope", "user") not in ("user", "shared"):
            return "schedule.writes.scope must be 'user' or 'shared'"
    return None

# The only ways a key may become a header. An allowlist, not a template: free
# text here is header injection, and a mismatch between what we validate a key
# with and what we later send would make "verified" meaningless.
_AUTH_HEADER_STYLES = (
    "bearer",        # Authorization: Bearer <key>
    "token",         # Authorization: token <key>
    "raw",           # Authorization: <key>
    "basic_key",     # Authorization: Basic base64(<key>:)
    "x_api_key",     # X-API-Key: <key>
)

# Leading "//" is rejected by the lookahead: "//evil.com/x" is a
# PROTOCOL-RELATIVE url, and joined onto a base it resolves to another
# host entirely. Caught by its own test while building this.
_ENDPOINT_RE = re.compile(r"^/(?!/)[A-Za-z0-9._~/\-]{0,199}$")


def _url_problem(value: str, field: str) -> str | None:
    """Why this URL is not safe to store, or None.

    Deliberately strict. `login_url` is opened in a real browser with the
    user's keystrokes forwarded into it, and `api_base_url` is fetched by the
    server — so a record could otherwise aim either at the cloud metadata
    endpoint or at an internal host. Public DNS name over https only.
    """
    from urllib.parse import urlparse

    v = str(value or "").strip()
    if not v:
        return f"{field} must not be empty"
    if any(c in v for c in "\r\n\t "):
        return f"{field} must not contain whitespace or newlines"
    try:
        u = urlparse(v)
    except Exception:  # noqa: BLE001
        return f"{field} is not a URL"
    if u.scheme != "https":
        return f"{field} must be https"
    if u.username or u.password:
        return f"{field} must not embed credentials"
    host = (u.hostname or "").lower()
    if not host:
        return f"{field} has no host"
    if "%" in host or "\\" in v:   # some clients end the host at a backslash
        return f"{field} must be a plain host name"
    if u.port not in (None, 443):
        return f"{field} must use the default https port"
    # No IP literals (v4 or v6) — blocks 169.254.169.254 and friends outright.
    import ipaddress
    try:
        ipaddress.ip_address(host)
        return f"{field} must be a hostname, not an IP address"
    except ValueError:
        pass
    if host in ("localhost",) or host.endswith(
        (".local", ".internal", ".lan", ".localhost", ".home.arpa")
    ):
        return f"{field} must be a public host"
    if "." not in host:
        return f"{field} must be a fully-qualified hostname"
    return None


def _registrable_domain(url: str) -> str:
    """Last two labels of the host — good enough to tell 'same service' from
    'somewhere else' without bundling a public-suffix list."""
    from urllib.parse import urlparse
    host = (urlparse(str(url or "")).hostname or "").lower()
    return ".".join(host.split(".")[-2:]) if host else ""


def _db_path() -> Path:
    from neo.core.paths import state_db_path

    return Path(state_db_path())


# Files whose schema this process has already bootstrapped, keyed by
# (path, st_dev, st_ino). Previously, every _conn() re-ran the whole
# bootstrap below — 9 statements (7 CREATE IF NOT EXISTS, PRAGMA table_info)
# on EVERY connection, and one Home load opens dozens of them (each tile gate
# alone is 3). Each statement is a GIL release/reacquire, and on a busy web
# process that handoff, not the SQL, is what the loop paid: the loop sampler
# named this function the hottest frame while Home requests
# ended in clumps of identical durations. The schema only ever GROWS
# (additive CREATE / ADD COLUMN), so once is enough per process: another
# process migrating the same file can only add what this code doesn't read.
# The inode is in the key so a file REPLACED under the same path (a restore,
# a test re-pointing NEO_STATE_DB) is bootstrapped again.
_schema_ready: set[tuple[str, int, int]] = set()
_schema_ready_lock = threading.Lock()


def _schema_key(path: str) -> tuple[str, int, int] | None:
    """None = "don't trust the memo": no file, or an EMPTY one (a database
    just created — possibly on a recycled inode — that nobody has written)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    if st.st_size == 0:
        return None
    return (path, st.st_dev, st.st_ino)


def _conn() -> sqlite3.Connection:
    path = str(_db_path())
    conn = _db_connect(path, timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.row_factory = sqlite3.Row
    conn.text_factory = _readable       # damaged text is read, and matches nobody
    key = _schema_key(path)
    if key is not None and key in _schema_ready:
        return conn
    try:
        _ensure_schema(conn)
    except BaseException:
        conn.close()
        raise
    key = _schema_key(path)  # the file exists now even if it did not before
    if key is not None:
        with _schema_ready_lock:
            _schema_ready.add(key)
    return conn


# --- what a turn changed and no person has looked at ------------------------
#
# An app's record, script and pages decide where its key is sent and what is
# done with it. A turn may write them, but until a person said yes to exactly
# that text (neo/domain/app_sends.py, "app.approve") nothing of the app runs
# with a key. The row is written in the transaction of the change itself.

#: Fields that cannot move a key or change what is done with it.
_HARMLESS_FIELDS = frozenset({
    "display_name", "icon", "note", "category", "api_docs", "key_help", "key_url", "port"})
UNAPPROVED_TEXT = ("Neo's task changed this app and nobody has approved the change yet, so it "
                   "can't use a key or run. Its owner approves it with one yes "
                   "(tools/app_run.py {slug} --approve asks for it)")


class Unapproved(ValueError):
    """The app was changed by a turn and waits for a person's yes."""

    def __init__(self, slug: str):
        super().__init__(UNAPPROVED_TEXT.format(slug=slug))


def note_turn_change(conn: sqlite3.Connection, slug: str, what: str) -> None:
    """Called by every writer inside its own transaction; ``what`` is
    "record", "script" or "files". Does nothing for a person's change."""
    from neo.core import turn_principal as tp  # noqa: WPS433
    if tp.by_turn():
        conn.execute("INSERT OR REPLACE INTO app_unapproved (slug, what, since) VALUES (?,?,?)",
                     (slug, what, int(time.time())))
    elif what == "script":
        # A person saved the whole script by hand: that is the approved text.
        conn.execute("DELETE FROM app_unapproved WHERE slug = ? AND what = 'script'", (slug,))


def _record_moved(old: dict | None, new: dict) -> bool:
    old = old or {}
    return any(old.get(k) != new.get(k) for k in (set(old) | set(new)) - _HARMLESS_FIELDS
               if not k.startswith("_"))


def _as_shipped(spec: dict, owner: str) -> bool:
    """Neo's own record in the text Neo ships. A new version may be seeded by
    the first request that needs it, and that can be a task's."""
    if owner != SYSTEM_OWNER:
        return False
    from neo.domain import app_seed  # noqa: WPS433 (it imports this module)
    entry = app_seed.seeds().get(spec["slug"])
    return bool(entry) and not _record_moved(entry["spec"], spec)


def unapproved(slug: str, conn: sqlite3.Connection | None = None) -> list[str]:
    own = conn is None
    conn = _conn() if own else conn
    try:
        return [r[0] for r in conn.execute(
            "SELECT what FROM app_unapproved WHERE slug = ? ORDER BY what", (slug,))]
    finally:
        if own:
            conn.close()


def require_approved(slug: str, what: str | None = None) -> None:
    """Ask AFTER reading what will be used, so a change in between is seen.
    ``what``: only that part matters. Connecting uses the record, not the script."""
    waiting = unapproved(slug)
    if waiting if what is None else what in waiting:
        raise Unapproved(slug)


def _add_column(conn: sqlite3.Connection, ddl: str) -> None:
    """ALTER TABLE ... ADD COLUMN that tolerates losing the race to another
    process running the same migration between our PRAGMA and our ALTER."""
    try:
        conn.execute(ddl)
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """The org_apps tables, created or migrated in place. Idempotent; _conn()
    runs it once per process per database file."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS org_apps ("
        " slug TEXT PRIMARY KEY,"
        " org TEXT NOT NULL DEFAULT 'default',"
        " spec_json TEXT NOT NULL,"
        " enabled INTEGER NOT NULL DEFAULT 1,"
        " created_by TEXT,"
        " created_at INTEGER,"
        " owner_email TEXT,"
        " visibility TEXT NOT NULL DEFAULT 'private')"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_unapproved ("
        " slug TEXT NOT NULL, what TEXT NOT NULL, since INTEGER NOT NULL,"
        " PRIMARY KEY (slug, what))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_standing_runs ("
        " slug TEXT NOT NULL, requester TEXT NOT NULL, code TEXT NOT NULL,"
        " params TEXT NOT NULL, approved_at INTEGER NOT NULL,"
        " PRIMARY KEY (slug, requester, params))"
    )
    # Migration for rows minted before ownership landed.
    have = {r[1] for r in conn.execute("PRAGMA table_info(org_apps)")}
    if "owner_email" not in have:
        _add_column(conn, "ALTER TABLE org_apps ADD COLUMN owner_email TEXT")
    if "visibility" not in have:
        _add_column(conn, "ALTER TABLE org_apps ADD COLUMN visibility TEXT "
                          "NOT NULL DEFAULT 'private'")
    # Archive: put an app away without destroying its
    # files, data and grants. Archived rows stay owned and restorable; the
    # gallery and launcher hide them. A delete is forever; an archive is not.
    if "archived_at" not in have:
        _add_column(conn, "ALTER TABLE org_apps ADD COLUMN archived_at INTEGER")
    if "archived_by" not in have:
        _add_column(conn, "ALTER TABLE org_apps ADD COLUMN archived_by TEXT")
    # Which registration a row is (``record_stamp``). NULL on a row from before.
    if "reg_id" not in have:
        _add_column(conn, "ALTER TABLE org_apps ADD COLUMN reg_id TEXT")
    conn.execute(
        # The GRANT half of the entitlement model. Declaring a permission on
        # the record is the app asking; a row here is a human having said yes,
        # and it records who and when so "what is this allowed to do, and who
        # allowed it" is answerable from the data.
        "CREATE TABLE IF NOT EXISTS org_app_permissions ("
        " slug TEXT NOT NULL,"
        " permission TEXT NOT NULL,"
        " granted_by TEXT,"
        " granted_at INTEGER,"
        " PRIMARY KEY (slug, permission))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS org_app_shares ("
        " slug TEXT NOT NULL,"
        " email TEXT NOT NULL,"
        " shared_by TEXT,"
        " created_at INTEGER,"
        " PRIMARY KEY (slug, email))"
    )
    conn.execute(
        # Delegated MANAGEMENT (Avery: "person the app creator
        # gives owner permissions on app"). A row here makes someone a
        # co-owner: they pass can_manage like the owner does. Only the owner
        # (or a super admin) writes rows — a co-owner managing the app is the
        # point; a co-owner minting MORE co-owners is not.
        "CREATE TABLE IF NOT EXISTS org_app_owners ("
        " slug TEXT NOT NULL,"
        " email TEXT NOT NULL,"
        " granted_by TEXT,"
        " created_at INTEGER,"
        " PRIMARY KEY (slug, email))"
    )
    conn.execute(
        # Share-with-a-GROUP. Membership is resolved LIVE
        # at every can_view, so joining a group grants access to everything
        # shared with it and leaving revokes the lot — no per-app cleanup.
        "CREATE TABLE IF NOT EXISTS org_app_group_shares ("
        " slug TEXT NOT NULL,"
        " group_id INTEGER NOT NULL,"
        " shared_by TEXT,"
        " created_at INTEGER,"
        " PRIMARY KEY (slug, group_id))"
    )
    conn.execute(
        # The super-admin YES for one exact private_network value.
        # Sharing and co-ownership follow the normal app rules; what stays
        # privileged is the network CONFIG, so the approval is pinned to the
        # sha256 of that value and to WHO approved it. A changed value, a
        # demoted approver or a missing row all stop the unit render
        # (private_network_blockers).
        "CREATE TABLE IF NOT EXISTS org_app_private_net_approvals ("
        " slug TEXT PRIMARY KEY,"
        " sha256 TEXT NOT NULL,"
        " approved_by TEXT NOT NULL,"
        " approved_at INTEGER)"
    )
    conn.execute(
        # The super-admin YES for an app that uses a key which is not its own,
        # pinned to the record as it was approved (borrowed_key_refusal).
        "CREATE TABLE IF NOT EXISTS org_app_borrowed_key_approvals ("
        " slug TEXT PRIMARY KEY,"
        " sha256 TEXT NOT NULL,"
        " approved_by TEXT NOT NULL,"
        " approved_at INTEGER)"
    )
    conn.execute(
        # Signing out of Neo must also end any app tab already open on that
        # app's own origin (Avery — a signed-out tab that still
        # loaded an app read as a public-access bug; it was really a 12h
        # capability token in neo/web/routes/app_ui.py outliving the session
        # that minted it). One row per person: the cutoff for every app-UI
        # token they hold. A token minted AFTER this timestamp (a fresh
        # sign-in + a fresh /ui/token mint) is unaffected.
        "CREATE TABLE IF NOT EXISTS app_token_revocations ("
        " email TEXT PRIMARY KEY,"
        " revoked_at REAL NOT NULL)"
    )


# runtime_image vocabulary. CLOSED sets on purpose: every value here ends up
# in a URL Neo fetches and a tree systemd chroots into, and a record is
# attacker-controlled input. A new suite is a reviewed change (it needs its
# base tarball location and a keyring that verifies it), never a string a
# record can pick.
RUNTIME_IMAGE_DISTROS = ("ubuntu",)
RUNTIME_IMAGE_SUITES = {"ubuntu": ("noble",)}
RUNTIME_IMAGE_MAX_PACKAGES = 40
_DEB_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,62}$")


def _protected_hosts() -> set[str]:
    """Neo's own hostnames plus the parent of every app UI host, or their
    pattern when they have no parent of their own (``*-apps.x.org``).
    An egress grant overlapping one of these would let an app's sandbox talk
    to Neo itself or to another app's UI origin. Raises when the settings
    cannot be read: an empty answer would refuse nothing."""
    from neo.core import public_urls  # noqa: WPS433
    out = public_urls.neo_hosts(strict=True)
    tpl = (public_urls.apps_host_template() or "").strip().lower()
    if "{slug}" in tpl:
        parent = (tpl[len("{slug}."):] if tpl.startswith("{slug}.")
                  else tpl.replace("{slug}", "*"))
        if "." in parent:
            out.add(parent.split(":")[0])
    dom = public_urls.apps_base_domain()
    if dom:
        out.add(dom)
    out = {public_urls._clean_host(h) for h in out} - {""}
    # An IP as it is dialled too, however the setting spells it.
    return out | {str(ip) for ip in map(public_urls._ip, out) if ip}


def is_neo_host(host: str) -> bool:
    """True when a REQUESTED host is Neo's own or sits under one (the proxy's
    per-connection check; narrower than _covers_neo_host on purpose)."""
    from neo.core import public_urls  # noqa: WPS433
    h = public_urls._clean_host(host or "")
    return any(fnmatchcase(h, p) or h.endswith("." + p)
               for p in _protected_hosts()) if h else False


def _covers_neo_host(domain: str) -> bool:
    """True when ``domain`` (an egress grant, which also covers subdomains)
    is, contains, or sits under a protected host."""
    d = (domain or "").strip().lower().rstrip(".")
    for h in _protected_hosts():
        h = h.rstrip(".")
        if fnmatchcase(d, h) or h.endswith("." + d) or d.endswith("." + h):
            return True
    return False


def validate_runtime_image(ri) -> list[str]:
    """Reasons a ``runtime_image`` value is refused ([] = fine)."""
    if not isinstance(ri, dict):
        return ["runtime_image must be an object: "
                "{distro, suite, packages}"]
    errs: list[str] = []
    unknown = set(ri) - {"distro", "suite", "packages"}
    if unknown:
        errs.append(f"runtime_image: unknown field(s) {sorted(unknown)}")
    distro = ri.get("distro")
    if distro not in RUNTIME_IMAGE_DISTROS:
        errs.append(f"runtime_image.distro must be one of {RUNTIME_IMAGE_DISTROS}")
    elif ri.get("suite") not in RUNTIME_IMAGE_SUITES[distro]:
        errs.append(f"runtime_image.suite must be one of "
                    f"{RUNTIME_IMAGE_SUITES[distro]}")
    pk = ri.get("packages")
    if not isinstance(pk, list) or not pk or len(pk) > RUNTIME_IMAGE_MAX_PACKAGES:
        errs.append(f"runtime_image.packages must be a list of 1-"
                    f"{RUNTIME_IMAGE_MAX_PACKAGES} Debian package names")
    else:
        for name in pk:
            if not isinstance(name, str) or not _DEB_NAME_RE.fullmatch(name):
                errs.append(f"runtime_image.packages: {name!r} is not a "
                            f"Debian package name")
    return errs


# private_network vocabulary. CLOSED: every capability here is granted only
# inside the app's own user namespace (app_private_net), and each is one a
# userspace network client can plausibly need. Anything wider (SYS_ADMIN,
# SYS_PTRACE, SYS_MODULE, MKNOD, DAC_*) is refused outright.
PRIVATE_NET_CAPS = ("CAP_NET_ADMIN", "CAP_NET_RAW", "CAP_NET_BIND_SERVICE",
                    "CAP_SETUID", "CAP_SETGID", "CAP_CHOWN", "CAP_FOWNER")
PRIVATE_NET_MAX_ALLOW = 8
PRIVATE_NET_MAX_SCRATCH = 4
# Who may SET or CHANGE a private_network value (and so be its approver).
# Re-checked at every unit render, so a demotion takes effect at the next
# install/restart/sweep.
PRIVATE_NET_ROLES = ("super_admin", "owner")
# Inside the app's netns Neo uses this /30 for the decoy uplink the launcher
# creates (app_private_net_launcher.DECOY_NET). A CIDR may not overlap it.
_PNET_RESERVED = ("10.255.0.0/30", "127.0.0.0/8", "169.254.0.0/16", "0.0.0.0/8")
_PNET_HOST_RE = re.compile(
    r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
# A writable tmpfs the launcher mounts inside the app's own mount namespace,
# for software that insists on writing beside its own install path.
# A segment may start with a dot (software that keeps state in a hidden dir
# beside its install path), but "." and ".." are refused below.
_PNET_SCRATCH_RE = re.compile(r"^/(opt|srv|var/opt)(/[a-z0-9._][a-z0-9._-]{0,63}){1,4}$")
# Size (MB) of EACH scratch tmpfs. RAM-backed, so the org setting
# app_scratch_max_mb (storage.Store.set_app_scratch_max_mb) caps it; a record
# may ask for less via private_network.scratch_mb. Same numbers as
# neo.core.storage.APP_SCRATCH_* and the launcher's (parity-tested).
APP_SCRATCH_DEFAULT_MB = 256
APP_SCRATCH_MIN_MB = 64
APP_SCRATCH_MAX_MB = 4096
ARTIFACTS_MAX = 8
_ARTIFACT_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")


def parse_private_net_allow(entry) -> tuple[str, object]:
    """('host', (name, port)) or ('cidr', IPv4Network). Raises ValueError.

    A HOST is a public endpoint the app dials from inside its namespace
    (e.g. its tunnel's server) — reached through the relay on exactly that
    port, TCP and UDP. A CIDR is a PRIVATE range that only becomes reachable
    through a tunnel the app itself builds; the host never routes to it."""
    import ipaddress
    if not isinstance(entry, str) or not entry or len(entry) > 260:
        raise ValueError(f"{entry!r} is not a host or CIDR")
    if "://" in entry:
        raise ValueError(f"{entry!r}: a host must be a lowercase DNS name "
                         "(optionally :port), not an IP, URL or path")
    if "/" in entry:
        try:
            net = ipaddress.ip_network(entry, strict=True)
        except ValueError:
            raise ValueError(f"{entry!r} is not a CIDR in network form "
                             "(e.g. 10.20.0.0/24)") from None
        if net.version != 4:
            raise ValueError(f"{entry}: only IPv4 CIDRs")
        if not net.is_private or net.prefixlen < 8:
            raise ValueError(f"{entry} is not a private range")
        if any(net.overlaps(ipaddress.ip_network(r)) for r in _PNET_RESERVED):
            raise ValueError(f"{entry} overlaps a range Neo reserves inside "
                             "the sandbox")
        return "cidr", net
    host, _, port = entry.partition(":")
    if not _PNET_HOST_RE.fullmatch(host):
        raise ValueError(f"{entry!r}: a host must be a lowercase DNS name "
                         "(optionally :port), not an IP, URL or path")
    if port:
        if not port.isdigit() or not (1 <= int(port) <= 65535) or port != str(int(port)):
            raise ValueError(f"{entry!r}: bad port")
        p = int(port)
    else:
        p = 443
    return "host", (host, p)


def validate_private_network(pn) -> list[str]:
    """Reasons a ``private_network`` value is refused ([] = fine). Shape
    only — whether it may be RENDERED is private_network_blockers."""
    if not isinstance(pn, dict):
        return ["private_network must be an object: {tun, allow, caps, scratch, "
                "scratch_mb}"]
    errs: list[str] = []
    unknown = set(pn) - {"tun", "allow", "caps", "scratch", "scratch_mb"}
    if unknown:
        errs.append(f"private_network: unknown field(s) {sorted(unknown)}")
    if not isinstance(pn.get("tun", False), bool):
        errs.append("private_network.tun must be true or false")
    allow = pn.get("allow")
    if not isinstance(allow, list) or not allow or len(allow) > PRIVATE_NET_MAX_ALLOW:
        errs.append(f"private_network.allow must be a list of 1-"
                    f"{PRIVATE_NET_MAX_ALLOW} hosts or private IPv4 CIDRs")
    else:
        for a in allow:
            try:
                parse_private_net_allow(a)
            except ValueError as e:
                errs.append(f"private_network.allow: {e}")
        if len({str(a) for a in allow}) != len(allow):
            errs.append("private_network.allow must not repeat")
        if not pn.get("tun") and any(isinstance(a, str) and "/" in a for a in allow):
            errs.append("private_network.allow: a CIDR is only reachable through "
                        "a tunnel the app builds, so it needs \"tun\": true")
    caps = pn.get("caps", [])
    if not isinstance(caps, list) or len(caps) > len(PRIVATE_NET_CAPS):
        errs.append("private_network.caps must be a list")
    else:
        for c in caps:
            if c not in PRIVATE_NET_CAPS:
                errs.append(f"private_network.caps: {c!r} is not one of "
                            f"{PRIVATE_NET_CAPS}")
        if len(set(map(str, caps))) != len(caps):
            errs.append("private_network.caps must not repeat")
    scratch = pn.get("scratch", [])
    if not isinstance(scratch, list) or len(scratch) > PRIVATE_NET_MAX_SCRATCH:
        errs.append(f"private_network.scratch must be a list of at most "
                    f"{PRIVATE_NET_MAX_SCRATCH} paths")
    else:
        for d in scratch:
            if not isinstance(d, str) or not _PNET_SCRATCH_RE.fullmatch(d) \
                    or any(x in (".", "..") for x in d.split("/")):
                errs.append(f"private_network.scratch: {d!r} must be an absolute "
                            "lowercase path under /opt, /srv or /var/opt")
        if len(set(map(str, scratch))) != len(scratch):
            errs.append("private_network.scratch must not repeat")
    if "scratch_mb" in pn:
        mb = pn["scratch_mb"]
        if isinstance(mb, bool) or not isinstance(mb, int) \
                or not (APP_SCRATCH_MIN_MB <= mb <= APP_SCRATCH_MAX_MB):
            errs.append(f"private_network.scratch_mb must be an integer "
                        f"{APP_SCRATCH_MIN_MB}..{APP_SCRATCH_MAX_MB} (MB per "
                        f"scratch path; the org setting app_scratch_max_mb "
                        f"caps it)")
        elif not scratch:
            errs.append("private_network.scratch_mb sizes the scratch paths, "
                        "so it needs at least one in private_network.scratch")
    return errs


def app_scratch_max_mb() -> int:
    """The org's cap (MB) on one scratch path: org_settings.app_scratch_max_mb,
    or APP_SCRATCH_DEFAULT_MB when it is unset, out of range, or unreadable
    (a missing table/column is a db that predates the setting — today's
    behaviour, not an error)."""
    try:
        # Read-only: reading a setting must never mint an empty state.db.
        conn = sqlite3.connect(_db_path().resolve().as_uri() + "?mode=ro",
                               uri=True, timeout=15)
        try:
            row = conn.execute("SELECT app_scratch_max_mb FROM org_settings"
                               " WHERE id = 1").fetchone()
        finally:
            conn.close()
        v = int(row[0]) if row and row[0] is not None else 0
    except (sqlite3.Error, TypeError, ValueError):
        return APP_SCRATCH_DEFAULT_MB
    return v if APP_SCRATCH_MIN_MB <= v <= APP_SCRATCH_MAX_MB else APP_SCRATCH_DEFAULT_MB


def effective_scratch_mb(pn, org_max: int | None = None) -> int:
    """Size (MB) of each of this record's scratch tmpfs: the record's
    scratch_mb if it asked for one, else the org cap — never above the org
    cap. ``org_max`` None reads the org setting."""
    cap = app_scratch_max_mb() if org_max is None else int(org_max)
    want = (pn or {}).get("scratch_mb") if isinstance(pn, dict) else None
    if isinstance(want, bool) or not isinstance(want, int):
        want = cap
    return max(APP_SCRATCH_MIN_MB, min(want, cap))


def validate_artifacts(arts) -> list[str]:
    if not isinstance(arts, list) or not arts or len(arts) > ARTIFACTS_MAX:
        return [f"artifacts must be a list of 1-{ARTIFACTS_MAX} "
                "{file, sha256} objects"]
    errs: list[str] = []
    seen = set()
    for a in arts:
        if not isinstance(a, dict) or set(a) != {"file", "sha256"}:
            errs.append("artifacts: each entry is exactly {file, sha256}")
            continue
        f, h = a.get("file"), a.get("sha256")
        if not isinstance(f, str) or not _ARTIFACT_FILE_RE.fullmatch(f) or ".." in f:
            errs.append(f"artifacts: {f!r} is not a plain file name")
        if not isinstance(h, str) or not re.fullmatch(r"[0-9a-f]{64}", h):
            errs.append(f"artifacts: sha256 for {f!r} must be 64 lowercase hex")
        if f in seen:
            errs.append(f"artifacts: {f!r} listed twice")
        seen.add(f)
    return errs


def private_network_hash(pn) -> str:
    """sha256 of the CANONICAL value (sorted keys, no spaces). An approval is
    pinned to this, so any change needs a fresh super-admin yes."""
    import hashlib
    return hashlib.sha256(json.dumps(pn, sort_keys=True, separators=(",", ":"))
                          .encode()).hexdigest()


def private_network_approval(slug: str) -> dict | None:
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT sha256, approved_by, approved_at FROM"
            " org_app_private_net_approvals WHERE slug = ?", (slug,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def _pnet_approval_valid_for(approval: dict | None, pn) -> bool:
    return bool(approval and pn
                and approval.get("sha256") == private_network_hash(pn)
                and _role_of(approval.get("approved_by")) in PRIVATE_NET_ROLES)


def _set_pnet_approval(conn, slug: str, pn, approver: str | None, *,
                       sha256: str | None = None) -> None:
    if not pn:
        conn.execute("DELETE FROM org_app_private_net_approvals WHERE slug = ?",
                     (slug,))
        return
    conn.execute(
        "INSERT INTO org_app_private_net_approvals (slug, sha256, approved_by,"
        " approved_at) VALUES (?, ?, ?, ?) ON CONFLICT(slug) DO UPDATE SET"
        " sha256 = excluded.sha256, approved_by = excluded.approved_by,"
        " approved_at = excluded.approved_at",
        (slug, sha256 or private_network_hash(pn), (approver or "").strip().lower(),
         int(time.time())))


def private_network_change_blockers(pn_new, *, actor: str | None, pn_old=None,
                                    approval: dict | None = None) -> list[str]:
    """Why ``actor`` may NOT move a record's private_network from ``pn_old``
    to ``pn_new`` ([] = they may). Removing it is always fine (it only drops
    privilege). Keeping the SAME value under a still-valid approval is fine
    for anyone who can edit the record. Anything else needs a super admin,
    who becomes the approver. Fails closed: an unknown role is not one."""
    if not pn_new:
        return []
    if (pn_old is not None
            and private_network_hash(pn_old) == private_network_hash(pn_new)
            and _pnet_approval_valid_for(approval, pn_new)):
        return []
    a = (actor or "").strip().lower()
    if _role_of(a) in PRIVATE_NET_ROLES:
        return []
    return [f"only a super admin can set or change private_network; "
            f"{a or '?'} is not one. Everything else on the app follows the "
            f"normal sharing rules"]


def approve_private_network(slug: str, *, actor: str) -> dict:
    """A super admin approves the record's CURRENT private_network as it
    stands (e.g. after the previous approver was demoted)."""
    stamp = record_stamp(slug)      # before the question it answers
    a = (actor or "").strip().lower()
    if _role_of(a) not in PRIVATE_NET_ROLES:
        raise PermissionError("only a super admin can approve a private_network")
    pn = (get_spec(slug) or {}).get("private_network")
    if not pn:
        raise ValueError(f"'{slug}' has no private_network to approve")
    errs = validate_private_network(pn)
    if errs:
        raise ValueError("; ".join(errs))
    conn = _conn()
    try:
        _hold_registration(conn, slug, stamp)
        _set_pnet_approval(conn, slug, pn, a)
        conn.commit()
    finally:
        conn.close()
    log.info("org_apps: %s approved private_network on %s", a, slug)
    return private_network_approval(slug) or {}


def private_network_blockers(slug: str | None, spec: dict | None = None) -> list[str]:
    """Why this record's private_network may NOT be rendered into a
    privileged unit ([] = it may). Checked by app_service at EVERY render
    (install, restart, sweep bounce). Fails closed on an unknown role, a
    missing row or a missing table."""
    spec = spec if spec is not None else (get_spec(slug) if slug else None)
    if not spec or not spec.get("private_network"):
        return []
    errs: list[str] = []
    if spec.get("kind") != "service":
        errs.append("private_network only means something on kind='service'")
    pn = spec["private_network"]
    ap = private_network_approval(slug) if slug else None
    if not ap:
        errs.append("private_network has no super-admin approval on record; a "
                    "super admin must set it or run approve_private_network")
    elif ap.get("sha256") != private_network_hash(pn):
        errs.append("private_network changed since it was approved (sha256 "
                    f"{ap.get('sha256', '')[:12]}... approved, "
                    f"{private_network_hash(pn)[:12]}... on record); a super "
                    "admin must approve the new value")
    elif _role_of(ap.get("approved_by")) not in PRIVATE_NET_ROLES:
        errs.append(f"private_network approver {ap.get('approved_by') or '?'} is "
                    "no longer a super admin; a super admin must re-approve it")
    return errs


def _brand_key(text: Any) -> str:
    """Normalised form for the shipped-brand collision check: NFKC (folds
    full-width/compat lookalikes), casefold, whitespace collapsed."""
    import unicodedata  # noqa: WPS433
    t = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return " ".join(t.split())


def _reserved_brands() -> tuple[dict[str, str], dict[str, str]]:
    """(names, icons) the SHIPPED records own: normalised -> owning slug.
    Names are each shipped record's display_name, its brand part before
    " (", and its slug; icons are its icon. Read from the shipped files, never
    from the editable store."""
    names: dict[str, str] = {}
    icons: dict[str, str] = {}
    try:
        from neo.domain import app_seed  # noqa: WPS433
        shipped = app_seed.seeds()
    except Exception:  # noqa: BLE001 — no seed files: nothing reserved
        return names, icons
    for slug, entry in shipped.items():
        spec = (entry or {}).get("spec") or {}
        dn = str(spec.get("display_name") or "")
        for n in (dn, dn.split(" (", 1)[0], slug):
            if _brand_key(n):
                names[_brand_key(n)] = slug
        if _brand_key(spec.get("icon")):
            icons[_brand_key(spec.get("icon"))] = slug
    return names, icons


HEALTH_PATH_RE = re.compile(r"/[A-Za-z0-9._~/?=&+:@!,;()*-]{0,199}")


def _brand_collisions(spec: dict, old: dict | None = None) -> list[str]:
    """A record that is not itself a shipped one may not wear a shipped
    app's name or icon (a member registered "Slack" with
    the slack icon, visible org-wide, beside the real one). What ``old``, the
    same record before this edit, already wears stays: an app from before the
    name was shipped must remain editable."""
    old = old or {}
    slug = str(spec.get("slug") or "")
    names, icons = _reserved_brands()
    if slug in set(names.values()) | set(icons.values()):
        return []  # the shipped record itself (seeding, admin edits)
    errs = []
    owner = names.get(_brand_key(spec.get("display_name")))
    if owner and spec.get("display_name") != old.get("display_name"):
        errs.append(f"display_name is reserved for the built-in '{owner}' app")
    owner = icons.get(_brand_key(spec.get("icon")))
    if owner and spec.get("icon") != old.get("icon"):
        errs.append(f"icon is reserved for the built-in '{owner}' app")
    return errs


def _too_deep(value, limit: int = 50) -> bool:
    """Whether ``value`` has more levels than ``limit``. A record nested
    hundreds deep saves, and then nothing that copies the list can read it."""
    level = [value]
    for _ in range(limit + 1):
        level = [x for v in level if isinstance(v, (dict, list, tuple))
                 for x in (v.values() if isinstance(v, dict) else v)]
        if not level:
            return False
    return True


def _cannot_be_shown(value) -> bool:
    """Whether a web answer cannot carry ``value``: a number that is none, or
    half a letter. Refused when saved; an older one stays in the list, because
    what withdraws a key or stops a service has to see it too."""
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, TypeError, RecursionError):
        return True
    return False


# Every list and every key check reads all records.
_MAX_RECORD_BYTES = 1_000_000

# Fields the lists sort, join or strip as text. An ``icon`` of another kind is
# not refused, only left out (_tidy).
_TEXT_FIELDS = ("slug", "display_name", "kind", "identity_mode", "category", "note",
                "key_help", "key_url", "token_file", "flag_file", "api_base_url",
                "validate_endpoint", "auth_header_style", "api_docs", "login_url",
                "warm_url", "start_command", "health_path", "db", "api_prefix")


def _wrong_types(spec: dict) -> list[str]:
    errs = [f"{f} must be text" for f in _TEXT_FIELDS
            if spec.get(f) is not None and not isinstance(spec[f], str)]
    acts = spec.get("actions")
    if acts is not None and not (isinstance(acts, (list, tuple))
                                 and all(isinstance(a, str) for a in acts)):
        errs.append("actions must be a list of names")
    return errs


def _loads(stored) -> Any:
    """A stored record. As bytes, which json reads whatever they are encoded in."""
    return json.loads(stored.encode("utf-8", "surrogatepass") if isinstance(stored, str) else stored)


def _whole(value) -> int:
    """A stored number, 0 for a damaged one: SQLite keeps any kind in any column."""
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _text(value) -> str:
    return _readable(value) if isinstance(value, bytes) else str(value or "")


def _is_web_address(value) -> bool:
    return isinstance(value, str) and bool(re.match(r"https?://[^\s/]", value, re.I))


def _tidy(spec: dict) -> dict:
    """A stored record without the values that would break a list for everybody:
    an older version let them in. What names the app, its key or what it may
    reach stays as it is: who withdraws a key must see that."""
    out = {k: v for k, v in spec.items() if not _too_deep(v)}
    for f in ("display_name", "category", "icon", "note", "key_help", "key_url",
              "api_base_url", "validate_endpoint", "auth_header_style", "api_docs",
              "login_url", "warm_url"):
        if out.get(f) is not None and not isinstance(out[f], str):
            del out[f]
    if not out.get("display_name"):
        out["display_name"] = out.get("slug")
    link = out.get("key_url")
    if link and not _is_web_address(link):
        if re.match(r"\s*[a-z][a-z0-9+.-]*:", link, re.I):
            del out["key_url"]
        else:
            out["key_url"] = f"https://{link.strip().lstrip('/')}"
    for f in ("actions", "provides"):
        if out.get(f) is not None:
            got = out[f] if isinstance(out[f], (list, tuple)) else ()
            out[f] = [x for x in got if isinstance(x, str)]
    sched = out.get("schedule")
    if sched is not None and not (isinstance(sched, dict) and isinstance(sched.get("every"), str)):
        del out["schedule"]
    dash = out.get("dashboard")
    if dash is not None and not isinstance(dash, dict):
        del out["dashboard"]
    elif dash and not isinstance(dash.get("builtin") or "", str):
        out["dashboard"] = {k: v for k, v in dash.items() if k != "builtin"}
    return out


def validate_spec(spec: dict, old: dict | None = None) -> list[str]:
    """All the reasons this spec can't be registered ([] = registrable).
    ``old``: the stored record this one replaces, if any."""
    if _too_deep(spec):
        return ["the record is nested too deeply"]
    if _cannot_be_shown(spec):
        return ["the record holds a number or a letter that cannot be shown"]
    if len(json.dumps(spec, ensure_ascii=False).encode()) > _MAX_RECORD_BYTES:
        return ["the record is too large (at most 1 MB)"]
    # First, because the checks below read these fields as text. One such record
    # would take the connections page from everybody who can see it.
    if wrong := _wrong_types(spec):
        return wrong
    errs: list[str] = []
    slug = str(spec.get("slug") or "")
    if not _SLUG_RE.fullmatch(slug):
        errs.append("slug must be lowercase [a-z0-9_], 2-41 chars, letter-first")
    if not str(spec.get("display_name") or "").strip():
        errs.append("display_name is required")
    errs.extend(_brand_collisions(spec, old))
    if spec.get("kind") not in ALLOWED_KINDS:
        errs.append(f"kind must be one of {ALLOWED_KINDS}")
    if spec.get("kind") == "oauth" or spec.get("oauth") is not None:
        if spec.get("kind") != "oauth":
            errs.append("oauth only means something on kind='oauth'")
        else:
            from neo.domain import app_auth as _auth  # noqa: WPS433
            errs += _auth.validate_oauth(spec.get("oauth"), slug)
    if spec.get("identity_mode") not in ALLOWED_IDENTITY:
        errs.append(f"identity_mode is required: one of {ALLOWED_IDENTITY}")
    if spec.get("kind") == "service":
        if not str(spec.get("start_command") or "").strip():
            errs.append("a service app needs start_command — what to run")
        hp = str(spec.get("health_path") or "/healthz")
        if not HEALTH_PATH_RE.fullmatch(hp):
            # It is written into the service's unit file, where a space starts
            # another variable.
            errs.append("health_path must be an absolute path on the service, "
                        "without spaces, quotes, '%' or line breaks")
        if spec.get("db") not in (None, "", "none", "sqlite"):
            errs.append("db must be 'none' or 'sqlite' — postgres needs a "
                        "daemon this runtime does not host")
        ap = spec.get("api_prefix")
        if ap is not None and not _API_PREFIX_RE.fullmatch(str(ap).strip("/")):
            # This string is interpolated into a generated nginx `location`,
            # and a bad nginx config takes down every site on the box. One
            # plain path segment is all a service needs, so the field refuses
            # everything else rather than trying to escape it.
            errs.append("api_prefix must be one path segment of "
                        "[a-z0-9][a-z0-9_-]* (e.g. 'api')")
        if spec.get("runtime_image") is not None:
            errs += validate_runtime_image(spec.get("runtime_image"))
        for fld, fn in (("private_network", validate_private_network),
                        ("artifacts", validate_artifacts)):
            if spec.get(fld) is not None:
                errs += fn(spec.get(fld))
                if spec.get("runtime_image") is None:
                    # The launcher and the artifacts live in the app's own
                    # userspace; the host's /usr is never this unit's root.
                    errs.append(f"{fld} needs a runtime_image (it runs inside "
                                "the app's own userspace)")
    else:
        extra = [f for f in ("start_command", "health_path", "db", "api_prefix",
                             "runtime_image", "private_network", "artifacts")
                 if spec.get(f)]
        if extra:
            errs.append(f"{sorted(extra)} only mean something on kind='service'")
    rd = spec.get("read_paths")
    if rd is not None and (not isinstance(rd, list) or len(rd) > 100 or not all(
            isinstance(r, str) and len(r) <= 200 and READ_PATH_RE.fullmatch(r) for r in rd)):
        errs.append("read_paths must be a list of at most 100 paths like \"/orders\" or \"/orders/*?page&limit\" "
                    "(* is one whole part; /** at the end is everything below; after ? come the "
                    "names of the parameters that only read)")
    eg = spec.get("egress_domains")
    if eg is not None:
        if not isinstance(eg, list) or len(eg) > 20:
            errs.append("egress_domains must be a list of at most 20 domains")
        else:
            for d in eg:
                if not isinstance(d, str) or not re.fullmatch(
                        r"(?=.{4,253}$)([a-z0-9-]+\.)+[a-z]{2,}", d.strip().lower()):
                    errs.append(f"egress_domains: {d!r} is not a domain name")
                else:
                    try:
                        covers = _covers_neo_host(d.strip().lower())
                    except Exception:  # noqa: BLE001 — not known, so not allowed
                        errs.append("egress_domains: Neo's settings cannot be read right now, so "
                                    f"{d!r} could not be checked. Try again in a minute")
                        continue
                    if covers:
                        errs.append(f"egress_domains: {d!r} covers Neo's own host or "
                                    "its apps domain; an app may not reach them")
    dev = spec.get("device")
    if dev is not None and not (
            isinstance(dev, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{3,64}", dev)):
        errs.append("device must be a device_id (3-64 chars of [A-Za-z0-9_.:-])")
    if spec.get("vm_profile") is not None:
        from neo.domain import vm_profiles as _vmp  # noqa: WPS433
        errs += _vmp.validate_field(spec.get("vm_profile"))
    perms = spec.get("permissions")
    if perms is not None:
        if not isinstance(perms, list) or len(perms) > 8:
            errs.append("permissions must be a list of at most 8 entitlements")
        else:
            for pm in perms:
                if not isinstance(pm, str) or pm not in PERMISSIONS:
                    errs.append(f"unknown permission {pm!r} — one of "
                                f"{sorted(PERMISSIONS)}")
                elif spec.get("kind") not in _PERMISSION_KINDS.get(
                        pm, ALLOWED_KINDS):
                    errs.append(
                        f"permission '{pm}' applies to a "
                        f"{'/'.join(_PERMISSION_KINDS[pm])} app")
            if all(isinstance(p, str) for p in perms) and len(set(perms)) != len(perms):
                errs.append("permissions must not repeat")
    if spec.get("app_actions") is not None:
        from neo.domain import app_actions as _acts  # noqa: WPS433
        errs += _acts.validate_actions(spec.get("app_actions"))
    if spec.get("data_acl") is not None:
        from neo.domain import app_ui as _aui  # noqa: WPS433
        errs += _aui.validate_data_acl(spec.get("data_acl"))
    if spec.get("reads") is not None:
        from neo.domain import app_reads as _reads  # noqa: WPS433
        errs += _reads.validate_reads(spec.get("reads"))
    if spec.get("org_credentials") is not None:
        from neo.domain import app_credentials as _creds  # noqa: WPS433
        errs += _creds.validate_org_credentials(spec.get("org_credentials"))
    if spec.get("install") is not None:
        from neo.domain import app_installs as _inst  # noqa: WPS433
        errs += _inst.validate_install(spec.get("install"), spec.get("kind"))
    unknown = set(spec) - set(ALLOWED_FIELDS) - set(MANAGED_FIELDS)
    if unknown:
        errs.append(f"unknown fields: {sorted(unknown)}")
    prov = spec.get("provides")
    if prov is not None:
        if isinstance(prov, str) or not isinstance(prov, (list, tuple)):
            errs.append("provides must be a list of '<capability>:<protocol>'")
        else:
            for token in prov:
                cap, sep, proto = str(token).partition(":")
                if not sep or cap not in PROVIDES:
                    errs.append(
                        f"provides '{token}': unknown capability — this "
                        f"platform provides {sorted(PROVIDES)}")
                elif proto not in PROVIDES[cap]:
                    errs.append(
                        f"provides '{token}': {cap} is spoken over "
                        f"{list(PROVIDES[cap])}, not '{proto}'")
            if len(set(prov)) != len(prov):
                errs.append("provides must not repeat")
    dash = spec.get("dashboard")
    if dash is not None:
        if not isinstance(dash, dict):
            errs.append('dashboard must be an object, e.g. {"mode": "auto"}')
        else:
            bad = set(dash) - {"mode", "subtitle", "data_key", "builtin", "path"}
            if bad:
                errs.append(f"dashboard: unknown keys {sorted(bad)}")
            cp = dash.get("path")
            if cp is not None and not valid_card_path(cp):
                errs.append("dashboard.path must be a relative file path inside "
                            "the app's UI (e.g. \"card.html\"): no scheme, no "
                            "leading slash, no '..', at most 120 characters")
            # A record from before org-wide tiles became apps may carry a
            # "builtin" marker: it still saves as it is, and means nothing.
            was = (old or {}).get("dashboard")
            was = was if isinstance(was, dict) else {}
            if (dash.get("mode") is not None and dash["mode"] not in _DASHBOARD_MODES
                    and dash["mode"] != was.get("mode")):
                errs.append(f"dashboard.mode must be one of {_DASHBOARD_MODES}")
            bi = dash.get("builtin")
            if bi is not None and bi != was.get("builtin"):
                errs.append("dashboard.builtin is no longer used: give the app "
                            "its own card instead")
            sub = dash.get("subtitle")
            if sub is not None and (not isinstance(sub, str) or len(sub) > 120):
                errs.append("dashboard.subtitle must be a string of at most "
                            "120 characters")
            dk = dash.get("data_key")
            if dk is not None and (not isinstance(dk, str) or not dk.strip()
                                   or len(dk) > 64 or "/" in dk):
                errs.append("dashboard.data_key must be a short data-store "
                            "key, with no slash")
    for f in ("token_file", "flag_file"):
        v = spec.get(f)
        if v is not None and ("/" in str(v) or str(v).startswith(".")):
            errs.append(f"{f} must be a bare filename inside the creds dir")

    # --- declarative connection data ----------------------------------------
    kind = spec.get("kind")
    for f in ("api_base_url", "login_url", "warm_url", "api_docs"):
        if spec.get(f) is not None:
            problem = _url_problem(spec[f], f)
            if problem:
                errs.append(problem)
    # A sign-in page and the page used to re-check it must be the same service.
    if spec.get("login_url") and spec.get("warm_url"):
        if _registrable_domain(spec["login_url"]) != _registrable_domain(
            spec["warm_url"]
        ):
            errs.append("login_url and warm_url must be the same service")
    if spec.get("key_url") and not _is_web_address(spec["key_url"]):
        errs.append("key_url must start with https:// or http://")
    style = spec.get("auth_header_style")
    if style is not None and style not in _AUTH_HEADER_STYLES:
        errs.append(f"auth_header_style must be one of {_AUTH_HEADER_STYLES}")
    ep = spec.get("validate_endpoint")
    if ep is not None and not _ENDPOINT_RE.fullmatch(str(ep)):
        errs.append("validate_endpoint must be a plain path like '/user' "
                    "(no scheme, no '//', no query)")
    if spec.get("own_address") is not None:
        if not isinstance(spec["own_address"], bool):
            errs.append("own_address must be true or false")
        elif spec["own_address"] and spec.get("api_base_url"):
            errs.append("own_address and api_base_url do not go together: the "
                        "address is either the person's or the app's")
        elif spec["own_address"] and not ep:
            errs.append("own_address needs a validate_endpoint, so the key and "
                        "the address can be checked together")
    if spec.get("rules") is not None:
        try:
            from neo.domain import app_rules  # noqa: WPS433 — lazy; keeps org_apps importable

            errs += app_rules.validate_rules_field(spec["rules"])
        except ImportError:
            errs.append("rules are unavailable on this deployment")
    if spec.get("schedule") is not None:
        problem = _schedule_problem(spec["schedule"])
        if problem:
            errs.append(problem)
    if kind in _FIELDS_BY_KIND:
        wrong = [
            f for f in ("api_base_url", "validate_endpoint",
                        "auth_header_style", "own_address", "login_url",
                        "warm_url", "device",
                        "stealth")
            if spec.get(f) is not None and f not in _FIELDS_BY_KIND[kind]
        ]
        if wrong:
            errs.append(f"{sorted(wrong)} do not apply to kind '{kind}'")
    # No shadowing the built-in registry (import here to avoid a cycle).
    from neo.core.integrations_registry import REGISTRY  # noqa: WPS433
    if any(i.slug == slug for i in REGISTRY):
        errs.append(f"slug '{slug}' shadows a built-in registry row")
    return errs


# --- register-time DNS probe -------------
# validate_spec is SHAPE-only and stays offline (seeds, copies and unit tests
# call it). A record whose sign-in page does not resolve (portal.vendor.example)
# still passed it, and the first anyone heard of it was a browser
# session dying on net::ERR_NAME_NOT_RESOLVED minutes later. The HTTP create /
# edit routes call unresolvable_urls() so the person registering the app hears
# it at once. ``resolve_host`` is the seam: tests monkeypatch it, so no test
# ever touches the network.
_DNS_PROBE_FIELDS = ("login_url", "warm_url", "api_base_url")
_DNS_PROBE_TIMEOUT_S = 5.0


def resolve_host(host: str) -> bool | None:
    """True = resolves; False = NXDOMAIN / no address; None = could not tell
    (resolver timed out or errored in a way that is not "no such name")."""
    import concurrent.futures as _cf
    import socket as _socket

    def _lookup():
        return _socket.getaddrinfo(host, 443, proto=_socket.IPPROTO_TCP)

    ex = _cf.ThreadPoolExecutor(max_workers=1)
    try:
        return bool(ex.submit(_lookup).result(timeout=_DNS_PROBE_TIMEOUT_S))
    except _socket.gaierror as e:
        if e.errno in (getattr(_socket, "EAI_NONAME", -2),
                       getattr(_socket, "EAI_NODATA", -5)):
            return False
        return None
    except Exception:  # noqa: BLE001 — timeout / resolver trouble: unknown
        return None
    finally:
        ex.shutdown(wait=False)


def unresolvable_urls(spec: dict) -> list[str]:
    """Human-readable errors for URL fields whose host has no DNS record.

    Fails OPEN on an inconclusive lookup (None): a flaky resolver must not
    block app creation; only a definite "no such host" refuses.
    ``NEO_APP_DNS_PROBE=0`` turns it off (the test suites do, in conftest —
    an env var survives the ``importlib.reload(org_apps)`` many tests do,
    where a monkeypatched function would not)."""
    from urllib.parse import urlparse

    from neo.core.config import setting  # noqa: WPS433

    if str(setting("APP_DNS_PROBE", "1") or "1").strip().lower() in (
            "0", "false", "no", "off"):
        return []

    errs: list[str] = []
    seen: dict[str, bool | None] = {}
    for f in _DNS_PROBE_FIELDS:
        v = spec.get(f)
        if not v:
            continue
        try:
            host = (urlparse(str(v).strip()).hostname or "").lower()
        except Exception:  # noqa: BLE001 — shape errors are validate_spec's job
            continue
        if not host:
            continue
        if host not in seen:
            seen[host] = resolve_host(host)
        if seen[host] is False:
            errs.append(f"{f} host '{host}' does not resolve (no DNS record) "
                        "— check the address; nothing was saved")
    return errs


VISIBILITIES = ("private", "org", "org_guests", "public")
# Owner of the records Neo ships (neo/domain/app_records, seeded by
# neo.domain.app_seed). Never an email, so no signed-in person can be it.
# Such a record replaced a committed registry row, which every requester
# could resolve — so it is visible to everyone, exactly as the row was.
SYSTEM_OWNER = "system"
ORG_ROLES = ("member", "admin", "super_admin", "owner")


def _role_of(email: str | None) -> str | None:
    """Role from the users table in the same state.db; None = unknown."""
    if not email:
        return None
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT role, is_primary FROM users WHERE email = ?",
            ((email or "").strip().lower(),),
        ).fetchone()
    except sqlite3.OperationalError:  # no users table (single-tenant test db)
        return None
    finally:
        conn.close()
    if not row:
        return None
    if row["is_primary"]:
        return "owner"
    return (row["role"] or "member").lower()


def _is_org_member(email: str | None) -> bool:
    return _role_of(email) in ORG_ROLES


def _is_super(email: str | None) -> bool:
    return _role_of(email) in ("super_admin", "owner")


def _borrowed_credentials(spec: dict, old: dict, actor: str) -> list[str]:
    """Why ``actor`` may not file this record's credential where it says.

    The files are shared by name, and a record's owner decides who its
    credential is for and where it is sent. So naming another app's file is
    taking its key: only a super admin may. A name the record already has stays
    allowed, so its owner can still edit the rest."""
    from neo.core.integrations_registry import creds_dir  # noqa: WPS433
    from neo.domain import app_seed  # noqa: WPS433 (it imports this module)
    slug = spec["slug"]
    if actor == app_seed.SYSTEM_OWNER or _is_super(actor) or not _has_users():
        # A super admin may let an app use another one's key by naming the file. What
        # the app is called must not do it unasked: 'crm_token' would read crm's key.
        bare = f"{slug}.json"
        unasked = lambda s: _reads_bare_name(s) and s.get("token_file") != bare  # noqa: E731
        if (actor != app_seed.SYSTEM_OWNER and unasked(spec) and not (old and unasked(old))
                and any(bare in _own_credential_names(s) for s in _every_record() if s["slug"] != slug)):
            return [f"an app called '{slug}' would use the key of another app, which is stored "
                    f"as {bare}; choose another name"]
        if actor == app_seed.SYSTEM_OWNER or not _has_users():
            return []
        return _read_by_a_members_app(spec, old) or _takes_a_name(spec, old)
    new = {str(spec[f]) for f in ("token_file", "flag_file") if spec.get(f)}
    if spec.get("kind") == "browser_session" and old.get("kind") != "browser_session":
        # What the name of a new record alone leads to (see connections.
        # _browser_capture_fallback): 'facebook' would find facebook_browser's.
        new |= set(_slug_credential_names(slug))
    new -= {str(old.get(f)) for f in ("token_file", "flag_file")}
    taken = _credential_names_in_use(besides=slug, strict=True) if new else set()
    bad = {n for n in new if n in taken or n not in _slug_credential_names(slug)}
    if _reads_bare_name(spec) and not (old and _reads_bare_name(old)):
        # Without a name connections.py reads <slug>.json: 'clickup_token' would
        # find ClickUp's key.
        bad |= {n for n in (f"{slug}.json",) if not _is_free_credential_name(slug)}
    # What is on disk under a free name was filed for something else: a deleted
    # app takes its own files along.
    client = f"{slug}_oauth_client.json"
    if not old:
        bad |= {n for n in (*_slug_credential_names(slug), client, f"{slug}.json")
                if os.path.lexists(creds_dir() / n)}
        # Nor may a new name make another app's own file look borrowed.
        bad |= ({*_slug_credential_names(slug), client}
                & (_credential_names_in_use(besides=slug, strict=True) - _neos_credential_names()))
    if spec.get("kind") == "oauth" and old.get("kind") != "oauth":
        # app_auth reads this one and sends its secret to the record's token_url.
        bad |= {client} & _shipped_client_files()
    bad = sorted(bad)
    return [f"{n} is not this app's own credential file; only a super admin "
            "can let an app use another one's" for n in bad] or _takes_a_name(spec, old)


def _read_by_a_members_app(spec: dict, old: dict) -> list[str]:
    """Why even a super admin may not newly file a key under the name this record
    gives: an app that names no key file reads ``<slug>.json``, so a key filed there
    would reach a member's app of that name without anybody having said so."""
    new = {str(spec[f]) for f in ("token_file", "flag_file") if spec.get(f)}
    new -= {str(old.get(f)) for f in ("token_file", "flag_file")}
    out = []
    for s in _every_record() if new else ():
        slug = s["slug"]
        if (slug != spec["slug"] and f"{slug}.json" in new and "damaged" not in s
                and _reads_bare_name(s)
                and any(o != SYSTEM_OWNER and not _is_super(o) for o in {_owner_of(slug), *list_owners(slug)} - {None})):
            out.append(f"{slug}.json is read by the app '{slug}', which a member manages, so a "
                       "key filed there would reach that app too; choose another file name")
    return out


def _takes_a_name(spec: dict, old: dict) -> list[str]:
    """A new name (or file) that has another app's own key file for its own: that
    app would look like the borrower, and its owners could change nothing more.
    'crm' always owns crm_token.json, which an app 'crm_token' without a key reads."""
    gained = _own_credential_names(spec)
    if old:
        gained -= _own_credential_names({**old, "slug": spec["slug"]})
    for s in _every_record():
        if s["slug"] == spec["slug"] or "damaged" in s:     # one that cannot be read blocks no name
            continue
        bare, named = f"{s['slug']}.json", str(s.get("token_file") or "")
        for n in ([bare] if _reads_bare_name(s) else []) + [named]:
            if n in gained and (n == bare or n in _own_credential_names(s)):
                # A plain app's token_file is not looked at, so naming one frees nothing.
                advice = "" if s.get("kind") == "app" else (
                    ", or have that app's owner give it a key file of its own first (token_file)")
                return [f"{n} is where another app keeps its key; choose another name{advice}"]
    return []


# The shapes Neo gives its own credential files, which an app's bare name could spell.
_CREDENTIAL_STEM_RE = re.compile(
    r"oauth_.*|app_install_.*|.*_(tokens?|oauth_client|api_key|app_secret|session|browser_cookies)"
    r"|github_app_(client|installation)|desktop_(bridge|devices)|provider_keys|ein_presswire"
    r"|hubspot|credentials|user_identity|approval_prefs")


def _shipped_client_files() -> set[str]:
    from neo.core.integrations_registry import REGISTRY  # noqa: WPS433
    # Slack's record is seeded, but its client file also signs people in.
    out = {ig.oauth_client_file for ig in REGISTRY if ig.oauth_client_file} | {"slack_oauth_client.json"}
    return out | {f"{s['slug']}_oauth_client.json" for s in _shipped_sign_ins()}


def _shipped_sign_ins() -> list[dict]:
    """The shipped records people sign in to. Their files are protected like a
    registry row's: whatever happened to the record on this deployment."""
    from neo.domain import app_seed  # noqa: WPS433
    return [row["spec"] for row in app_seed.seeds().values()
            if row["spec"].get("kind") == "oauth"]


def _reads_bare_name(spec: dict) -> bool:
    """Whether connections.token_path reads ``<slug>.json`` for this record. A plain
    app is no connection, so the key file it names is not looked at there."""
    return not spec.get("token_file") or spec.get("kind") == "app"


def _credential_names_read(spec: dict) -> set[str]:
    """The credential filenames this record leads Neo to."""
    slug = spec["slug"]
    names = {str(spec.get("token_file") or ""), str(spec.get("flag_file") or "")}
    if _reads_bare_name(spec):
        names.add(f"{slug}.json")
    if spec.get("kind") == "browser_session":
        names |= set(_slug_credential_names(slug))
    if spec.get("kind") == "oauth":
        names.add(f"{slug}_oauth_client.json")
    return names - {""}


def _keep_known_files(spec: dict, old: dict, *, trusted: bool) -> None:
    """For a record that is saved again. What is on disk under a name it did not
    lead to before was put there for something else, as with a new record: only a
    super admin (``trusted``) may pick it up. Its own files of an earlier kind
    are known by ``kept_files``."""
    known = _credential_names_read({**old, "slug": spec["slug"]})
    kept = old.get("kept_files")
    known |= {str(n) for n in kept} if isinstance(kept, list) else set()
    if not trusted:
        from neo.core.integrations_registry import creds_dir  # noqa: WPS433
        bad = sorted(n for n in _credential_names_read(spec) - known
                     if os.path.lexists(creds_dir() / n))
        if bad:
            raise ValueError("; ".join(
                f"{n} is already there and was not filed by this app; only a super "
                "admin can let the app use it" for n in bad))
    if kept or not _credential_names_read(spec) >= known:
        spec["kept_files"] = sorted(known)


def _is_free_credential_name(slug: str) -> bool:
    """Whether ``<slug>.json`` is no credential of anything but this app."""
    return not (_CREDENTIAL_STEM_RE.fullmatch(slug)
                or f"{slug}.json" in (_credential_names_in_use(besides=slug, strict=True)
                                      | _shipped_client_files()))


# --- keys an app uses that are not its own ----------------------------------
#
# A record may name a key file that belongs to Neo or to another app. Whoever
# edits such an app decides where that key is sent, so everything that steers
# it is a super admin's to change, and the app gets no key until a super admin
# has approved the record as it stands. An app that uses its own key has none
# of this.

# The shapes of Neo's own files, as opposed to an app's own <slug>_api_key.json.
_NEO_STEM_RE = re.compile(
    r"(oauth|app_install|github|desktop|provider|ein|slack|google|gmail|ms_graph|vault|user)_.*"
    r"|hubspot|credentials|approval_prefs")

# What says nothing about where a key goes. ``port`` is Neo's own.
_NOT_STEERING = ("display_name", "icon", "category", "port")
_BORROW_MEMO_S = 5.0
_borrow_memo: dict[tuple[str, str], tuple[float, int, str | None]] = {}


def _readable(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


# What a stored record says about its key files, by the hash of its bytes: one
# huge record must not be parsed again at every key check.
_key_fields_memo: dict[bytes, dict] = {}


_KEY_FIELD_RE = re.compile(r'"(?:token_file|flag_file)"\s*:\s*("(?:[^"\\]|\\.){1,300}")')


def _key_fields_of_damaged(raw: bytes) -> dict:
    """The key files a record names that is cut off or otherwise no JSON: its
    key is still that app's, for when the record is repaired. All of them, as
    which one counted can no longer be told."""
    names = []
    for value in _KEY_FIELD_RE.findall(raw.decode(json.detect_encoding(raw), "replace")):
        try:
            names.append(json.loads(value))
        except ValueError:
            continue
    return {"damaged": names}


def _key_fields(raw: bytes) -> dict:
    """What can still be told, for a record that cannot be read."""
    sha = hashlib.sha256(raw).digest()
    hit = _key_fields_memo.get(sha)
    if hit is not None:
        return hit
    out: dict = {"damaged": []}
    for text in (raw, _readable(raw)):      # as get_spec reads it, then without its bad bytes
        try:
            spec = json.loads(text)
        except RecursionError:
            return _key_fields_of_damaged(raw)      # not remembered: how deep is too deep can vary
        except ValueError:
            continue
        if isinstance(spec, dict):
            out = {f: spec[f] for f in ("token_file", "flag_file", "kept_files", "kind")
                   if f in spec and not _too_deep(spec[f])}
        break
    else:
        out = _key_fields_of_damaged(raw)
    if len(_key_fields_memo) >= 2000:
        _key_fields_memo.clear()
    _key_fields_memo[sha] = out
    return out


def _every_record() -> list[dict]:
    """The key files every record names, under its registered name, for telling
    whose one is. A record that cannot be read counts with the names its app
    always has: it must stop no other app."""
    conn = _conn()
    try:
        rows = conn.execute("SELECT CAST(slug AS BLOB) AS slug, CAST(spec_json AS BLOB)"
                            " AS spec FROM org_apps ORDER BY slug").fetchall()
    finally:
        conn.close()
    return [{**_key_fields(r["spec"] or b""), "slug": _readable(r["slug"] or b"")} for r in rows]


def borrowed_key_names(spec: dict | None, *, records: list[dict] | None = None) -> list[str]:
    """The key files this record leads to that are not its own ([] = none).
    ``records``: what _every_record() said, for a caller with many apps to ask about."""
    slug = str((spec or {}).get("slug") or "").strip()
    if not slug:
        return []
    from neo.core.integrations_registry import REGISTRY, creds_dir  # noqa: WPS433
    own = set(_slug_credential_names(slug))
    neos = _neos_credential_names(strict=True)
    shipped = _shipped_client_files()
    others = neos | shipped
    for s in _every_record() if records is None else records:
        if s["slug"] != slug:
            # Not what it borrows: a key lent stays its app's own. A name that fits two
            # apps ('hub_portal_x' for 'hub' and 'hub_portal') is the longer one's, unless
            # it is one the shorter one's own name always gives it.
            theirs = s.get("own_names")
            if theirs is None:      # worked out once for each list of records
                theirs = s["own_names"] = _own_credential_names(s) | (
                    {f"{s['slug']}.json"} if _reads_bare_name(s) else set())
            if slug.startswith(f"{s['slug']}_"):
                fixed = {*_slug_credential_names(s["slug"]), f"{s['slug']}_oauth_client.json"}
                theirs = {n for n in theirs if n in fixed or not n.startswith(f"{slug}_")}
            others |= theirs
    kind = spec.get("kind")
    out: set[str] = set()
    # The name of a built-in connection leads to that one's key, whatever the
    # record says.
    out |= {str(ig.token_file) for ig in REGISTRY if ig.slug == slug and ig.token_file}
    named = str(spec.get("token_file") or "")
    if named in own:
        out |= {named} & neos
    elif named:
        stem = named.removesuffix(".json")
        if (not (named == f"{slug}.json" or named.startswith(f"{slug}_")) or "/" in named
                or (stem not in (f"{slug}_api_key", f"{slug}_app-token")     # what Neo names an app's own
                    and _NEO_STEM_RE.fullmatch(stem)) or named in others):
            out.add(named)
    if _reads_bare_name(spec):
        bare = f"{slug}.json"       # what connections.py reads without a name
        if bare in others or (
                _CREDENTIAL_STEM_RE.fullmatch(slug) and os.path.lexists(creds_dir() / bare)):
            out.add(bare)
    if kind == "browser_session":
        out |= {f"{slug}_browser_cookies.json", f"{slug}_browser_session.json"} & neos
    if kind == "oauth":
        # app_auth sends this one's secret to the record's token_url.
        from neo.core import conn_providers  # noqa: WPS433
        client = f"{slug}_oauth_client.json"
        if client in shipped or conn_providers.for_slug(slug) is not None:
            out.add(client)
    # A script action on another connection hands the script that one's key.
    acts = spec.get("app_actions")
    for a in (acts.values() if isinstance(acts, dict) else ()):
        if isinstance(a, dict) and a.get("entry") and a.get("connection") != slug:
            out.add(f"the {a.get('connection')} key of whoever uses it")
    return sorted(out)


def _steering(spec: dict) -> dict:
    return {k: v for k, v in spec.items()
            if v is not None and k not in _NOT_STEERING and not k.startswith("_")}


def borrowed_key_hash(spec: dict) -> str:
    return hashlib.sha256(json.dumps(_steering(spec), sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def borrowed_key_approval(slug: str) -> dict | None:
    conn = _conn()
    try:
        row = conn.execute("SELECT sha256, approved_by, approved_at FROM"
                           " org_app_borrowed_key_approvals WHERE slug = ?",
                           (slug,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def _borrow_approved(slug: str, spec: dict) -> bool:
    """A super admin approved this record as it stands, or it is one Neo ships,
    as shipped."""
    sha = borrowed_key_hash(spec)
    if _owner_of(slug) == SYSTEM_OWNER:
        from neo.domain import app_seed  # noqa: WPS433 (it imports this module)
        seed = (app_seed.seeds().get(slug) or {}).get("spec")
        if app_seed.is_unedited(slug, spec) or (
                isinstance(seed, dict) and borrowed_key_hash(seed) == sha):
            return True
    ap = borrowed_key_approval(slug)
    return bool(ap and ap["sha256"] == sha and _is_super(ap["approved_by"]))


def borrowed_key_refusal(slug: str, *, records: list[dict] | None = None,
                         gen: int | None = None) -> str | None:
    """Why this app may not use a key now, or None. Only ever about an app that
    uses a key which is not its own. Raises when that cannot be told.
    ``records`` and ``gen``: _every_record() and the cache generation it was read at."""
    memo = (str(_db_path()), slug)
    hit = _borrow_memo.get(memo)
    now = time.monotonic()
    if hit and hit[1] == _registry_cache_gen and now - hit[0] < _BORROW_MEMO_S:
        return hit[2]
    if records is None or gen is None:
        records, gen = None, _registry_cache_gen
    spec = get_spec(slug)
    why = None
    if spec is not None and _has_users():
        names = borrowed_key_names({**spec, "slug": slug}, records=records)
        if names and not _borrow_approved(slug, spec):
            why = (f"The app '{spec.get('display_name') or slug}' ({slug}) uses a key that is "
                   f"not its own ({', '.join(names)}), and no super admin has approved that. "
                   "It gets no key until one does. A super admin should check where the app "
                   "sends the key (its settings, script and files), then run on the server: "
                   f"tools/app_run.py {slug} --approve-key --as <their email>")
    _borrow_memo[memo] = (now, gen, why)
    return why


def apps_awaiting_key_approval() -> list[dict[str, str]]:
    """Every app that is stopped by ``borrowed_key_refusal``, with the reason."""
    out = []
    for spec in _every_record():
        try:
            why = borrowed_key_refusal(spec["slug"])
        except Exception:  # noqa: BLE001 (one bad record must not hide the others)
            log.warning("org_apps: %r: key check failed", spec["slug"], exc_info=True)
            why = "Neo could not read this app's record, so it gets no key."
        if why:
            out.append({"slug": spec["slug"], "reason": why})
    return out


def _may_steer_borrowed(actor: str) -> bool:
    return actor == SYSTEM_OWNER or _is_super(actor) or not _has_users()


def require_may_steer(slug: str, actor: str | None) -> None:
    """For everything besides the record that decides what an app does with its
    key (script, files, releases, permissions) and for who may use it. Refuses anyone but a super admin
    when the key is not the app's own."""
    a = (actor or "").strip().lower()
    if _may_steer_borrowed(a):
        return
    names = borrowed_key_names({**(get_spec(slug) or {}), "slug": slug})
    if names:
        raise ValueError(f"'{slug}' uses a key that is not its own ({', '.join(names)}), so "
                         "only a super admin can change what it does or who uses it")


def who_may_share(slug: str, owners: list[str]) -> list[str]:
    """Whose yes lets someone else use this app: its owners, or for one that uses
    a key which is not its own the super admins (owners among them first)."""
    try:
        if not owners or not borrowed_key_names(get_spec(slug)):
            return owners
        conn = _conn()
        try:
            supers = [str(r["email"]).strip().lower() for r in conn.execute(
                "SELECT email FROM users ORDER BY is_primary DESC, email")]
        finally:
            conn.close()
        supers = [e for e in supers if _is_super(e)]
    except Exception:  # noqa: BLE001 (share_app itself still refuses)
        log.warning("org_apps: could not tell who may share %s", slug, exc_info=True)
        return owners
    return [o for o in owners if o in supers] + [s for s in supers if s not in owners] or owners


def _borrow_save_errors(old: dict, new: dict, actor: str) -> list[str]:
    """Why ``actor`` may not replace the record ``old`` with ``new``."""
    if _may_steer_borrowed(actor):
        return []
    was, now = borrowed_key_names(old), borrowed_key_names(new)
    if was and _steering(old) != _steering(new):
        return [f"'{new['slug']}' uses a key that is not its own ({', '.join(was)}), so only a "
                "super admin can change its settings (its name, icon and category stay yours)"]
    if set(now) - set(was):
        return [f"{', '.join(now)} is not this app's own credential file; only a super admin "
                "can let an app use another one's"]
    return []


def _recheck_keys(slug: str, new: dict, actor: str, org: str) -> None:
    """Under the write lock, against the record as it is now: a key file that was
    free or this app's own at the first check may have become another app's since."""
    now = get_spec(slug, org) or {}
    errs = _borrow_save_errors(now, new, actor) or _borrowed_credentials(new, now, actor)
    if errs:
        raise ValueError("; ".join(errs))


def _save_carries_approval(slug: str, old: dict, new: dict, actor: str) -> bool:
    """Whether a super admin's own save is also their yes. Not when the app was
    already waiting for one: a small edit must not approve what they never saw.
    And never when a turn saves in their name: no person looked at that."""
    from neo.core import turn_principal
    if turn_principal.by_turn() or not _is_super(actor) or not borrowed_key_names(new):
        return False
    return not borrowed_key_names(old) or _borrow_approved(slug, old)


def _set_borrow_approval(conn: sqlite3.Connection, slug: str, spec: dict,
                         approver: str) -> None:
    conn.execute("INSERT OR REPLACE INTO org_app_borrowed_key_approvals"
                 " (slug, sha256, approved_by, approved_at) VALUES (?, ?, ?, ?)",
                 (slug, borrowed_key_hash(spec), approver, int(time.time())))


def approve_borrowed_key(slug: str, *, actor: str) -> dict:
    """A super admin lets this app, as it stands, use the key it borrows. Never a
    turn in their name."""
    from neo.core import turn_principal
    if turn_principal.by_turn():
        raise PermissionError("a super admin approves this themselves, not a turn")
    stamp = record_stamp(slug)      # before the question it answers
    a = (actor or "").strip().lower()
    if not _is_super(a):
        raise PermissionError("only a super admin can approve the use of another app's key")
    spec = get_spec(slug)
    if spec is None:
        raise ValueError(f"no app '{slug}'")
    names = borrowed_key_names({**spec, "slug": slug})
    if not names:
        raise ValueError(f"'{slug}' uses only its own key, so there is nothing to approve")
    conn = _conn()
    try:
        _hold_registration(conn, slug, stamp)
        _same_record(conn, slug, spec)
        _set_borrow_approval(conn, slug, spec, a)
        conn.commit()
    finally:
        conn.close()
    _bump_platform_cache()
    log.info("org_apps: %s approved the borrowed key of %s", a, slug)
    return {"slug": slug, "keys": names, **(borrowed_key_approval(slug) or {})}


def withdraw_borrow_approvals(lender: str, files: list[Path], org: str = "default") -> list[str]:
    """After ``lender``'s connection is shared with fewer people: an app that borrows
    its key (``files``), and whose owner may no longer use that connection, waits for a
    super admin's yes again. Returns those apps."""
    from neo.core import connections  # noqa: WPS433
    names, lost = {os.path.basename(f) for f in files}, []
    shared = {os.path.realpath(f) for f in files}
    for spec in list_specs(org):
        slug = spec["slug"]
        if slug == lender or not borrowed_key_approval(slug) or not names & set(
                borrowed_key_names({**(get_spec(slug, org) or spec), "slug": slug})):
            continue        # the stored record: the list leaves out what it cannot show
        owner = _owner_of(slug)
        if owner:       # with this key, that is: a key of their own is another one
            may = connections.credentials_for(owner, lender, action="app_service")
            if may.available and may.token_path and os.path.realpath(may.token_path) in shared:
                continue
        lost.append(slug)
    if lost:
        conn = _conn()
        try:
            conn.executemany("DELETE FROM org_app_borrowed_key_approvals WHERE slug = ?", [(s,) for s in lost])
            conn.commit()
        finally:
            conn.close()
        _bump_platform_cache()
        log.info("org_apps: %s is shared with fewer people; %s wait for a super admin again",
                 lender, ", ".join(lost))
    return lost


def _same_record(conn: sqlite3.Connection, slug: str, seen: dict) -> None:
    """Under the write lock: the stored settings are still the ones the checks
    were made on (the port aside, which Neo sets itself)."""
    row = conn.execute("SELECT CAST(spec_json AS BLOB) AS spec_json FROM org_apps WHERE slug = ?", (slug,)).fetchone()
    try:
        now = _loads(row["spec_json"]) if row else {}
    except Exception:  # noqa: BLE001 (a corrupt row reads as no spec, as in get_spec)
        now = {}
    if not isinstance(now, dict):
        now = {}
    drop = lambda s: {k: v for k, v in s.items() if k not in ("port", "slug") and not k.startswith("_")}  # noqa: E731
    if drop(now) != drop(seen):
        raise ValueError(f"'{slug}' was changed by someone else meanwhile. Nothing was "
                         "saved; look at it again and retry")


def _opens_org_leg(spec: dict) -> bool:
    return (spec.get("identity_mode") in ("org", "split")
            and not spec.get("per_user_only"))


def credential_destinations(spec: dict) -> dict:
    """Where this record sends the credentials saved for it."""
    oauth = spec.get("oauth") if isinstance(spec.get("oauth"), dict) else {}
    out = {f: spec.get(f) or None for f in ("api_base_url", "own_address")}
    out.update({f"oauth.{f}": oauth.get(f) or None
                for f in ("authorize_url", "token_url")})   # validate_spec ties revoke to the latter
    return out


def _shared_credential_exists(names: set[str]) -> bool:
    """A credential at the shared path: the organization's, or the primary
    user's own, which lives in the same place."""
    from neo.core.integrations_registry import creds_dir  # noqa: WPS433
    return any(os.path.lexists(creds_dir() / n) for n in names)


def _others_credential_exists(names: set[str], mine: Path) -> bool:
    if _shared_credential_exists(names):
        return True
    from neo.core.integrations_registry import creds_dir  # noqa: WPS433
    users = creds_dir() / "users"
    if not users.is_dir():
        return False
    for person in users.iterdir():
        if person == mine or not person.is_dir():
            continue
        for folder in (person, *person.glob("accounts/*")):
            if any(os.path.lexists(folder / n) for n in names):
                return True
    return False


def _credential_question(slug: str, actor: str) -> dict | None:
    """What _refuse_redirected_credentials needs and may not look up itself:
    these write to the database, which its caller holds locked. None when
    ``actor`` may decide it alone."""
    from neo.core import connections  # noqa: WPS433
    from neo.domain import app_auth, app_seed  # noqa: WPS433 (they import this module)
    if actor == app_seed.SYSTEM_OWNER or _is_super(actor) or not _has_users():
        return None
    return {"org_file": connections.org_credential_file(slug).name,
            "mine": connections.user_creds_dir(connections.canonical_user(email=actor) or actor),
            "client": app_auth.has_client(slug)}


def _refuse_redirected_credentials(spec: dict, old: dict, ask: dict | None) -> None:
    """ValueError when the person ``ask`` is about (_credential_question) may
    not make this change to a record people have connected. Call it with the write lock held, on the record as it is
    now: a sign-in is saved under the same lock (still_registered).

    A record's owner decides who its credential is for and where it goes BEFORE
    anybody hands one over. Afterwards the same edit would take it: the
    connections that are there were made for the old answer."""
    from neo.domain import app_auth  # noqa: WPS433 (it imports this module)
    if not old or ask is None:
        return
    slug = spec["slug"]
    names = {f"{slug}.json", ask["org_file"],
             *_slug_credential_names(slug)}
    names |= {str(s["token_file"]) for s in (old, spec) if s.get("token_file")}
    names = {n for n in names if not n.endswith(".flag")}
    errs = []
    if _opens_org_leg(spec) and not _opens_org_leg(old) and _shared_credential_exists(names):
        errs.append(f"'{slug}' is connected to somebody's own account; only a super admin "
                    "can turn that into the organization's connection")
    was, now = credential_destinations(old), credential_destinations(spec)
    moved = sorted(f for f in now if now[f] and was[f] != now[f])
    if moved and (_others_credential_exists(names, ask["mine"])
                  or (spec.get("kind") == "oauth"
                      and (ask["client"] or app_auth.client_path(slug).exists()))):
        errs.append(f"{', '.join(moved)}: people have already connected '{slug}' or an "
                    "administrator has set it up, so only a super admin can change where "
                    "it sends their credentials. You can make a copy instead")
    if errs:
        raise ValueError("; ".join(errs))


def _has_users() -> bool:
    """False on a single-tenant box from before there was a users table."""
    conn = _conn()
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                            " AND name = 'users'").fetchone() is not None
    finally:
        conn.close()


def _record_for_update(conn: sqlite3.Connection, slug: str, *,
                       seen_owner: str | None, actor: str,
                       may_take_ownerless: bool = False) -> dict:
    """The stored spec add_app is about to replace, {} when the name is free.
    Refuses when someone else took the name after ``seen_owner`` was read, and
    an app without an owner unless ``may_take_ownerless``."""
    row = conn.execute("SELECT CAST(spec_json AS BLOB) AS spec_json, owner_email, created_by FROM org_apps"
                       " WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        return {}
    now = _text(row["owner_email"] or row["created_by"]).strip().lower()
    if now and now not in (seen_owner, actor):
        raise ValueError(f"app '{slug}' belongs to {now}")
    if not now and not may_take_ownerless:
        raise ValueError(_ownerless(slug))
    try:
        return _loads(row["spec_json"]) or {}
    except Exception:  # noqa: BLE001 — a corrupt row is "no spec", as in get_spec
        return {}


def _ownerless(slug: str) -> str:
    return (f"app '{slug}' already exists and has no owner on record, so only a "
            "super admin can change it")


def add_app(spec: dict, *, created_by: str, org: str = "default",
            visibility: str = "private", _pnet_source: str | None = None) -> None:
    """Create (or, as the owner, update) an app. DEFAULT PRIVATE."""
    errs = validate_spec(spec, get_spec(str(spec.get("slug") or ""), org))
    if errs:
        raise ValueError("; ".join(errs))
    owner = (created_by or "").strip().lower()
    role = _role_of(owner)
    # Org members create apps; guests (external invited users) never do.
    # None-role = the users table doesn't know them: fail closed, with the
    # one deliberate exception of a box with NO users table at all (legacy
    # single-tenant), where role lookups are meaningless.
    if role is not None and role not in ORG_ROLES:
        raise ValueError("only org members can create apps (guests can use "
                         "apps shared with them, not mint new ones)")
    if visibility == "public":
        raise ValueError("public apps are not enabled yet — waiting on "
                         "security safeguards")
    if visibility not in VISIBILITIES:
        raise ValueError(f"visibility must be one of {VISIBILITIES[:-1]}")
    existing = _owner_of(spec["slug"])
    if existing is not None and existing != owner and not _is_super(owner):
        raise ValueError(f"app '{spec['slug']}' belongs to {existing}")
    # An app without an owner is not a free name.
    exists = record_stamp(spec["slug"]) is not None
    privileged = _may_steer_borrowed(owner)
    if exists and existing is None and not privileged:
        raise ValueError(_ownerless(spec["slug"]))
    if not exists and owner != SYSTEM_OWNER and not _is_super(owner):
        # Free only because an admin removed the shipped app. Its people's keys
        # may still be on disk under this name, and a record decides where a
        # key is sent.
        from neo.core import app_plugins  # noqa: WPS433
        if spec["slug"] in app_plugins.shipped_slugs():
            raise ValueError(f"'{spec['slug']}' is reserved for a built-in app; "
                             "only a super admin can register it again")
    # private_network: the VALUE needs a super admin; who owns the app does
    # not. An upsert of an unchanged, still-approved value keeps its approval;
    # a copy (copy_app) inherits the source's approval only for an IDENTICAL
    # value whose approval still holds.
    pn_new = spec.get("private_network")
    if exists:
        pn_old = (get_spec(spec["slug"], org) or {}).get("private_network")
        approval = private_network_approval(spec["slug"])
    elif _pnet_source:
        pn_old = (get_spec(_pnet_source, org) or {}).get("private_network")
        approval = private_network_approval(_pnet_source)
    else:
        pn_old, approval = None, None
    blockers = private_network_change_blockers(pn_new, actor=owner, pn_old=pn_old,
                                               approval=approval)
    if blockers:
        raise ValueError("; ".join(blockers))
    keep_approval = bool(pn_new) and pn_old is not None and \
        private_network_hash(pn_old) == private_network_hash(pn_new) and \
        _pnet_approval_valid_for(approval, pn_new)
    as_shipped = _as_shipped(spec, owner)       # before the defaults below
    spec = {k: v for k, v in spec.items() if k in ALLOWED_FIELDS}
    # Sensible defaults so a minimal spec is a working row.
    # ONLY a record that holds a credential files one. Defaulting a token and
    # a flag onto every app made the record CLAIM a private credential it does
    # not have, and the claim has teeth: status_for reads `flag_file is not
    # None` as "this integration requires a flag", so an app that was never
    # going to hold a key rendered Disconnected until a human touched a flag
    # for it — a secret card asking for a credential nobody needs. Take
    # `acme_app`, a kind="service" app that holds nothing and reuses a
    # key the vault already has. Credential-holding kinds keep
    # the convention; the rest start with an empty hand, and may still point
    # token_file at a credential they BORROW (which remove_app won't delete —
    # see _delete_credential_files).
    before = (get_spec(spec["slug"], org) or {}) if exists else {}
    if spec["kind"] in CREDENTIAL_KINDS:
        token = f"{spec['slug']}_token.json"
        if token in _NEOS_OWN_TOKENS and before.get("token_file") != token:
            # Neo's own key is not this app's, and outlives it. No slug has a "-",
            # so this name is no other app's, and it goes with the app.
            token = f"{spec['slug']}_app-token.json"
        spec.setdefault("token_file", token)
        spec.setdefault("flag_file", f"{spec['slug']}_enabled.flag")
    errs = _borrowed_credentials(spec, before, owner)
    if errs:
        raise ValueError("; ".join(errs))
    spec.setdefault("category", "Other")
    if not isinstance(spec.get("icon"), str):
        spec["icon"] = ""
    if not spec.get("actions"):
        # "rotate_key" renders the Add-key button. Only offer it when the
        # record can actually verify a key (needs api_base_url) — otherwise the
        # button is visible and guaranteed to fail, which is the exact defect
        # this release fixes. Add the API address later and the action appears.
        can_verify = spec["kind"] == "api_key" and bool(
            spec.get("api_base_url") or spec.get("own_address"))
        spec["actions"] = (
            ["rotate_key", "pause", "enable", "disconnect"] if can_verify
            else ["pause", "enable", "disconnect"]
        )
    errs = _borrow_save_errors(before, spec, owner)
    if errs:
        raise ValueError("; ".join(errs))
    approves = _save_carries_approval(spec["slug"], before, spec, owner)
    borrows = bool(borrowed_key_names(before) or borrowed_key_names(spec))
    from neo.domain import app_leftovers  # noqa: WPS433 — it imports this module
    shipped = app_leftovers.is_shipped(spec["slug"])
    trusted = owner == SYSTEM_OWNER or _is_super(owner) or not _has_users()
    ask = _credential_question(spec["slug"], owner) if existing is not None else None
    conn = _conn()
    try:
        # The write lock is held from here until the record is in, so what is
        # read now stays true. ``existing`` may not be: someone can have taken
        # the name since, and an app without an owner looks like a free name.
        conn.execute("BEGIN IMMEDIATE")
        old = _record_for_update(conn, spec["slug"], seen_owner=existing, actor=owner,
                                 may_take_ownerless=privileged)
        if borrows:
            _same_record(conn, spec["slug"], before)
        _refuse_redirected_credentials(spec, old, ask)
        _recheck_keys(spec["slug"], spec, owner, org)
        if old.get("port"):
            if spec["kind"] != old.get("kind"):
                raise ValueError(f"'{spec['slug']}' has a service on this server, so its "
                                 "kind can't change. Delete the app first, or use "
                                 "another name")
            # Neo's, not the caller's. Registering an app again must not lose it:
            # the service runs on, and the port would be given to another app.
            spec["port"] = old["port"]
        if old:
            _keep_known_files(spec, old, trusted=trusted)
        # A new record starts without what a deleted app of this name left
        # behind. purge() does nothing while the name is taken. Never for a
        # shipped app: its script may be stored before its record is.
        if not shipped and app_leftovers.purge(conn, spec["slug"]):
            app_leftovers.delete_install_files(spec["slug"], client=False)
            app_leftovers.delete_source_folder(spec["slug"])
        conn.execute(
            "INSERT INTO org_apps (slug, org, spec_json, enabled, created_by,"
            " created_at, owner_email, visibility, reg_id) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?) "
            "ON CONFLICT(slug) DO UPDATE SET spec_json = excluded.spec_json",
            (spec["slug"], org, json.dumps(spec), owner, int(time.time()),
             owner, visibility, uuid.uuid4().hex),
        )
        if (_record_moved(old if exists else None, spec)
                and not as_shipped):
            note_turn_change(conn, spec["slug"], "record")
        elif as_shipped:
            # The record is Neo's own text again: nothing in it waits for a yes.
            conn.execute("DELETE FROM app_unapproved WHERE slug = ? AND what = 'record'",
                         (spec["slug"],))
        if not exists:
            # A brand-new record never inherits a stale row for its slug.
            for table in ("org_app_private_net_approvals", "org_app_borrowed_key_approvals"):
                conn.execute(f"DELETE FROM {table} WHERE slug = ?", (spec["slug"],))
        if approves:
            _set_borrow_approval(conn, spec["slug"], spec, owner)
        if not pn_new:
            _set_pnet_approval(conn, spec["slug"], None, None)
        elif keep_approval:
            # Same value, approval still valid: carried as-is (a copy keeps
            # the ORIGINAL approver and hash, so a later demotion of that
            # approver reaches every copy at its next render).
            _set_pnet_approval(conn, spec["slug"], pn_new, approval["approved_by"],
                               sha256=approval["sha256"])
        else:
            _set_pnet_approval(conn, spec["slug"], pn_new, owner)
        conn.commit()
    finally:
        conn.close()
    log.info("org_apps: registered %s (owner %s, %s)", spec["slug"], owner, visibility)
    _bump_platform_cache()


def get_spec(slug: str, org: str = "default") -> dict | None:
    """One record's stored spec (no _owner/_visibility metadata), or None.

    One row, read fresh — never through the registry cache. This is what the
    authorization and render paths ask (``can_view``, the private-network
    tamper check), so it must see a row the moment it changes, by any
    writer, and it must not pay for the whole registry to answer for one
    slug (it did: every app-asset request walked all N rows and their
    shares)."""
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT CAST(spec_json AS BLOB) AS spec_json FROM org_apps WHERE slug = ? AND org = ?",
            (slug, org),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    try:
        return {**{k: v for k, v in _loads(row["spec_json"]).items() if not k.startswith("_")},
                "slug": slug}
    except Exception:  # noqa: BLE001 — a corrupt row is "no record", as before
        log.warning("org_apps: corrupt spec for %r — skipped", slug)
        return None


def _sync_git_config(slug: str, actor: str, reason: str) -> None:
    """Mirror a record change into the app's source tree, if it has one.

    Best-effort by design: the record is already written and committed when
    this runs, so a git failure must not turn a successful config change into
    an exception the caller has to unwind. It logs loudly instead — a missing
    manifest commit is a gap in history, not a corrupt app.
    """
    try:
        from neo.domain import app_git  # noqa: WPS433 — optional, and imports org_apps back
        app_git.sync_config(slug, actor=actor, reason=reason)
    except Exception:  # noqa: BLE001
        log.warning("org_apps: git config sync failed for %s", slug,
                    exc_info=True)


def update_app(slug: str, changes: dict, *, actor: str,
               org: str = "default") -> dict:
    """PARTIALLY update a record. Returns the new spec.

    ``add_app`` upserts a WHOLE spec, so "change the API address" previously
    meant re-sending every field — and getting one wrong silently rewrote it.
    This merges, re-validates the merged result, and writes only on success.

    Renaming is FREE and never costs a reconnect: the ``slug`` is the
    permanent identifier that credentials are filed under, and
    ``display_name`` is a pure label. So the slug is immutable here (change it
    and you have a different app), while the name can change freely — which
    is why Avery's "sure why not" to renaming needed no reconnect tradeoff.
    """
    a = (actor or "").strip().lower()
    stamp = record_stamp(slug)
    if not can_manage(slug, a):
        owner = _owner_of(slug)
        raise ValueError(
            f"only {owner or 'its owner'} can edit '{slug}' — you can copy it "
            "or suggest a change instead"
        )
    current = get_spec(slug, org)
    if current is None:
        raise ValueError(f"no app '{slug}'")

    unknown = set(changes) - set(ALLOWED_FIELDS)
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")
    if "slug" in changes and changes["slug"] != slug:
        raise ValueError(
            "an app's identifier can't change (credentials are filed under "
            "it) — edit display_name to rename it, which is free"
        )
    if "kind" in changes and changes["kind"] != current.get("kind"):
        raise ValueError(
            "an app's kind can't change — a key and a browser sign-in store "
            "different credentials. Make a new app instead."
        )

    merged = {**_tidy(current), **{k: v for k, v in changes.items() if k != "slug"}}
    merged["slug"] = slug
    # Dropping a field means dropping it, not merging a None over it.
    merged = {k: v for k, v in merged.items() if v is not None}
    errs = (validate_spec(merged, current)
            or _borrow_save_errors(current, merged, a)
            or _borrowed_credentials(merged, current, a))
    if errs:
        raise ValueError("; ".join(errs))
    if not isinstance(merged.get("icon") or "", str):
        merged["icon"] = ""
    approves = _save_carries_approval(slug, current, merged, a)
    borrows = bool(borrowed_key_names(current) or borrowed_key_names(merged))
    # Only the network CONFIG is privileged: any co-owner may edit the rest
    # (start_command, files, artifacts...) without touching the approval;
    # changing private_network needs a super admin, who becomes the approver.
    pn_old, pn_new = current.get("private_network"), merged.get("private_network")
    pn_changed = (bool(pn_old) != bool(pn_new)) or (
        bool(pn_new) and private_network_hash(pn_old) != private_network_hash(pn_new))
    if pn_changed:
        errs = private_network_change_blockers(
            pn_new, actor=a, pn_old=pn_old, approval=private_network_approval(slug))
        if errs:
            raise ValueError("; ".join(errs))

    trusted = a == SYSTEM_OWNER or _is_super(a) or not _has_users()
    ask = _credential_question(slug, a)
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if stamp is None or record_stamp(slug, conn) != stamp:
            raise ValueError(f"'{slug}' was deleted meanwhile")
        if borrows:
            _same_record(conn, slug, current)
        now = conn.execute("SELECT spec_json FROM org_apps WHERE slug = ?", (slug,)).fetchone()
        _refuse_redirected_credentials(merged, _loads(now["spec_json"]) or {}, ask)
        if not can_manage(slug, a):     # removed as a co-owner since the first look
            raise ValueError(f"only {_owner_of(slug) or 'its owner'} can edit '{slug}'")
        _recheck_keys(slug, merged, a, org)
        # The port is Neo's: an install may have set it since the record was read.
        merged.pop("port", None)
        port = _ports(conn).get(slug)
        if port:
            merged["port"] = port
        _keep_known_files(merged, current, trusted=trusted)
        conn.execute("UPDATE org_apps SET spec_json = ? WHERE slug = ?",
                     (json.dumps(merged), slug))
        if _record_moved(current, merged):
            note_turn_change(conn, slug, "record")
        if pn_changed:
            _set_pnet_approval(conn, slug, pn_new, a)
        if approves:
            _set_borrow_approval(conn, slug, merged, a)
        # An entitlement removed from the record loses its grant for good.
        # Without this, dropping a permission and adding it back would
        # silently restore the old yes — approval has to be pinned to the
        # declaration it was given for.
        keep = declared_permissions(slug, merged)
        if keep:
            conn.execute(
                "DELETE FROM org_app_permissions WHERE slug = ? AND permission "
                f"NOT IN ({','.join('?' * len(keep))})", (slug, *keep))
        else:
            conn.execute("DELETE FROM org_app_permissions WHERE slug = ?", (slug,))
        conn.commit()
    finally:
        conn.close()
    _bump_platform_cache()
    log.info("org_apps: %s updated %s (%s)", a, slug, sorted(changes))
    _sync_git_config(slug, a, "Config: " + ", ".join(sorted(changes)))
    return merged


def copy_app(slug: str, *, actor: str, new_slug: str | None = None,
             org: str = "default") -> dict:
    """Clone a record as a PRIVATE app owned by ``actor``.

    The honest alternative to editing somebody else's shared config out from
    under the people relying on it. Credentials are NOT copied — the clone is
    a fresh app the actor connects themselves, which is the whole point:
    copying config is safe, copying a credential would not be.
    """
    a = (actor or "").strip().lower()
    src = get_spec(slug, org)
    if src is None:
        raise ValueError(f"no app '{slug}'")
    if not can_view(slug, a):
        raise ValueError(f"'{slug}' isn't shared with you")

    target = (new_slug or f"{slug}_copy").strip().lower()
    if not _SLUG_RE.fullmatch(target):
        raise ValueError("new identifier must be lowercase [a-z0-9_]")
    if get_spec(target, org) is not None:
        raise ValueError(f"'{target}' already exists — pick another name")

    clone = {k: v for k, v in src.items() if k not in ("token_file", "flag_file")}
    clone["slug"] = target
    clone["display_name"] = f"{src.get('display_name') or slug} (copy)"
    if isinstance(clone.get("dashboard"), dict) and clone["dashboard"].get("builtin"):
        del clone["dashboard"]          # a Home tile has one record that governs it
    # The copy writes to its own card, never to the first app's, and not to the
    # data of the one person the first app wrote it for.
    sched = clone.get("schedule")
    if isinstance(sched, dict) and isinstance(sched.get("writes"), dict):
        clone["schedule"] = {**sched, "writes": {
            **{k: v for k, v in sched["writes"].items() if k != "viewer"}, "app": target}}
    # What the first app did with its own key the copy does with its own.
    acts = clone.get("app_actions")
    if isinstance(acts, dict):
        clone["app_actions"] = {
            n: {**d, "connection": target} if isinstance(d, dict) and d.get("connection") == slug else d
            for n, d in acts.items()}
    add_app(clone, created_by=a, org=org, visibility="private", _pnet_source=slug)
    # A copy is a NEW app, so its history starts where the original stood
    # rather than being shared or moved. app_git.fork re-checks can_manage on
    # the SOURCE: copy_app itself only requires that the actor can VIEW it,
    # and a viewer who cannot manage the original must not walk off with its
    # source — they get the config clone they asked for and an empty tree.
    try:
        from neo.domain import app_git  # noqa: WPS433
        app_git.fork(slug, target, actor=a)
    except PermissionError:
        log.info("org_apps: %s copied %s without its source tree (view-only)",
                 a, slug)
    except Exception:  # noqa: BLE001
        log.warning("org_apps: source fork %s -> %s failed", slug, target,
                    exc_info=True)
    log.info("org_apps: %s copied %s -> %s", a, slug, target)
    return get_spec(target, org) or clone


def _visibility_of(slug: str) -> str:
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT visibility FROM org_apps WHERE slug = ?", (slug,)
        ).fetchone()
        return _text(row["visibility"] if row else "") or "private"
    finally:
        conn.close()


def _emails(conn: sqlite3.Connection, table: str, slug: str) -> list[str]:
    return [_text(r["email"]) for r in conn.execute(
        f"SELECT email FROM {table} WHERE slug = ? ORDER BY email", (slug,))]


def _groups(conn: sqlite3.Connection, slug: str) -> list[int]:
    """Without the damaged ones: they share with nobody, and must not stop the
    question who may see the app (connections lets people in when it fails)."""
    got = conn.execute("SELECT group_id FROM org_app_group_shares WHERE slug = ?"
                       " ORDER BY group_id", (slug,)).fetchall()
    return [g for g in (_whole(r["group_id"]) for r in got) if g]


def visibility_facts(slug: str) -> dict[str, Any] | None:
    """The facts ``visible_to`` needs about ONE record — owner, visibility,
    email shares, group shares — from one connection; None when there is no
    such record (a built-in, or a slug nobody registered).

    ``list_specs`` answers the same question for EVERY app at 1 + 3N SQLite
    connections. The credential choke point asks it about one slug, on every
    wrapper call, from many threads at once — once, a dashboard
    refresh resolving one credential 42 times from 8 threads was
    10,000 ``fcntl`` calls per query against one SQLite file, a
    600,000-context-switch convoy that stalled the web app's event loop. One
    record, one connection.
    """
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT owner_email, created_by, visibility FROM org_apps"
            " WHERE slug = ?", (slug,),
        ).fetchone()
        if not row:
            return None
        shares = _emails(conn, "org_app_shares", slug)
        groups = _groups(conn, slug)
        co_owners = _emails(conn, "org_app_owners", slug)
    finally:
        conn.close()
    owner = _text(row["owner_email"] or row["created_by"]).strip().lower() or None
    return {"owner": owner, "visibility": _text(row["visibility"]) or "private",
            "shares": shares, "group_shares": groups, "co_owners": co_owners}


def authz_facts(slug: str, viewer: str | None,
                org: str = "default") -> dict[str, Any] | None:
    """Everything the per-request app authorization asks, from ONE connection.

    The app-UI check behind every request to an app's own host
    (``neo/web/routes/app_ui.py:_authorized``, and the nginx ``auth_request``
    subrequest ``/_echo/authz`` behind every proxied SERVICE-app request)
    used to answer its questions one helper at a time: get_spec, can_view
    (get_spec again, _owner_of, _visibility_of, list_shares,
    list_group_shares, list_owners, _role_of), is_archived,
    app_tokens_revoked_at, can_manage (_owner_of again, _role_of,
    list_owners) - 11 to 13 SQLite open/close cycles per request. Once,
    a trackpad scroll over the Device Lab VM page sent 305
    input POSTs in a minute, each one an authz subrequest: ~350 connects/s
    against state.db from up to 40 threads, 440k context switches/s, and
    every other sync route (healthz included) waited 3-6s behind it (
    slow_diag4). Same convoy shape as the freeze storm that
    produced ``visibility_facts``.

    Nothing is cached: every call reads the live rows, so an unshare, an
    archive or a sign-out (``revoke_app_tokens``) is still effective on the
    very next request. Group membership is NOT read here - it lives in
    org_groups; the caller asks it only when ``group_shares`` is non-empty.

    Returns None when there is no such record in ``org`` or its spec is
    corrupt (exactly when ``get_spec`` returns None). Otherwise: ``spec``
    (as get_spec), ``archived``, ``owner``, ``visibility``, ``shares``,
    ``group_shares``, ``co_owners``, ``revoked_at`` (as
    app_tokens_revoked_at) and ``role`` (as _role_of) for ``viewer``, and
    ``pins``: is ANYBODY fixed to a version of this app (app_pins.resolve
    then says who and to what)?
    """
    v = (viewer or "").strip().lower()
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT CAST(spec_json AS BLOB) AS spec_json, archived_at, owner_email, created_by, visibility"
            " FROM org_apps WHERE slug = ? AND org = ?", (slug, org),
        ).fetchone()
        if row is None:
            return None
        shares = _emails(conn, "org_app_shares", slug)
        groups = _groups(conn, slug)
        co_owners = _emails(conn, "org_app_owners", slug)
        revoked_at = 0.0
        role: str | None = None
        if v:
            rr = conn.execute(
                "SELECT revoked_at FROM app_token_revocations WHERE email = ?",
                (v,),
            ).fetchone()
            revoked_at = float(rr["revoked_at"]) if rr else 0.0
            try:
                ur = conn.execute(
                    "SELECT role, is_primary FROM users WHERE email = ?", (v,),
                ).fetchone()
            except sqlite3.OperationalError:  # no users table (test db)
                ur = None
            if ur:
                role = "owner" if ur["is_primary"] else (ur["role"] or "member").lower()
        try:
            pins = conn.execute("SELECT 1 FROM app_store_installs WHERE slug = ? LIMIT 1",
                                (slug,)).fetchone() is not None
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):
                raise
            pins = False                      # nothing was ever installed here
    finally:
        conn.close()
    try:
        spec = _loads(row["spec_json"])
    except Exception:  # noqa: BLE001 — a corrupt row is "no record", as get_spec
        log.warning("org_apps: corrupt spec for %s — skipped", slug)
        return None
    owner = _text(row["owner_email"] or row["created_by"]).strip().lower() or None
    return {
        "spec": {**{k: val for k, val in spec.items() if not k.startswith("_")}, "slug": slug},
        "archived": bool(row["archived_at"]),
        "owner": owner,
        "visibility": _text(row["visibility"]) or "private",
        "shares": shares,
        "group_shares": groups,
        "co_owners": co_owners,
        "revoked_at": revoked_at,
        "role": role,
        "pins": pins,
    }


def facts_can_view(facts: dict[str, Any], viewer: str | None) -> bool:
    """``can_view`` answered from ``authz_facts`` - the same rule
    (``visible_to``), the same inputs; org_groups is asked only when the app
    has a group share."""
    v = (viewer or "").strip().lower() if viewer is not None else None
    in_group = False
    if v and facts["group_shares"]:
        from neo.core import org_groups  # noqa: WPS433 — lazy; imports this module
        in_group = bool(set(facts["group_shares"]) & org_groups.group_ids_of(v))
    return visible_to(viewer, owner=facts["owner"],
                      visibility=facts["visibility"], shares=facts["shares"],
                      in_shared_group=in_group, co_owners=facts["co_owners"],
                      role=facts["role"])


def facts_can_manage(facts: dict[str, Any], actor: str | None) -> bool:
    """``can_manage`` answered from ``authz_facts`` (the same rule)."""
    a = (actor or "").strip().lower()
    return bool(a) and (a == facts["owner"]
                        or facts["role"] in ("super_admin", "owner")
                        or a in facts["co_owners"])


def record_stamp(slug: str, conn: sqlite3.Connection | None = None
                 ) -> tuple | None:
    """Which registration of ``slug`` this is, or None without a record.

    A slug can be deleted and registered again while something started for the
    old app is still going, within the same second too. Compare two stamps to
    tell the apps apart: an update or a change of owner keeps the stamp, a new
    registration does not."""
    c = conn or _conn()
    try:
        row = c.execute("SELECT created_by, CAST(created_at AS INTEGER) AS created_at, reg_id"
                        " FROM org_apps WHERE slug = ?",
                        (slug,)).fetchone()
    finally:
        if conn is None:
            c.close()
    return _row_stamp(row) if row else None


def _row_stamp(row: sqlite3.Row) -> tuple:
    """(by, when, id). A row from before there were ids keeps (by, when): stamps
    of it are saved in other places."""
    stamp = (_text(row["created_by"]), _whole(row["created_at"]))
    return (*stamp, _text(row["reg_id"])) if row["reg_id"] else stamp


def registered_after(slug: str, when: int | None) -> bool:
    """Whether the app now called ``slug`` was registered after ``when``: a card
    from before that asked about another app of the same name. By the clock, so
    blind within one second: for what was kept without a mark (see below)."""
    stamp = record_stamp(slug)
    return bool(when and stamp and stamp[1] > int(when))


def same_registration(slug: str, mark: str | None, when: int | None) -> bool:
    """Whether the app now called ``slug`` is the one a yes, a card or a grant
    was about. ``mark`` is ``_stamp_mark`` from then.

    Without a mark it is from before those were kept, ``when`` being its time.
    An app with a number was registered after that, so it is another one; two
    without a number are told apart by the clock."""
    if mark:
        return mark == _stamp_mark(slug)
    stamp = record_stamp(slug)
    return not (stamp and len(stamp) > 2) and not registered_after(slug, when)


class DeletedMeanwhile(ValueError):
    """The app was deleted, or deleted and registered again, since the stamp."""


class TakenMeanwhile(ValueError):
    """A credential file that was no app's when it was asked for is one's now."""


def _hold_registration(conn: sqlite3.Connection, slug: str,
                       stamp: tuple | None) -> None:
    """Take the write lock and refuse if ``slug`` is not the app it was at
    ``stamp``. The stamp is taken before asking who may do this: the answer was
    about that app, not about one registered under its name since."""
    conn.execute("BEGIN IMMEDIATE")
    if record_stamp(slug, conn) != stamp:
        raise DeletedMeanwhile(f"'{slug}' was deleted meanwhile")


@contextlib.contextmanager
def still_registered(slug: str, stamp: tuple | None, *, tries: int = 1):
    """For a file saved for ``slug`` after something slow: ``slug`` stays the app
    it was at ``stamp`` for the block. DeletedMeanwhile when it no longer is. ``tries``
    is how often to wait for a busy database before sqlite3.Error."""
    conn = _conn()
    try:
        for left in reversed(range(tries)):
            try:
                _hold_registration(conn, slug, stamp)
                break
            except sqlite3.OperationalError:
                if not left:
                    raise
        yield
    finally:
        conn.close()


def _owner_of(slug: str) -> str | None:
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT owner_email, created_by FROM org_apps WHERE slug = ?",
            (slug,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return _text(row["owner_email"] or row["created_by"]).strip().lower() or None


def can_manage(slug: str, actor: str | None) -> bool:
    """Owner, a co-owner the owner appointed, or a super-admin (cleanup when
    the owner has left)."""
    a = (actor or "").strip().lower()
    owner = _owner_of(slug)
    return bool(a) and (a == owner or _is_super(a) or a in list_owners(slug))


# --- delegated ownership -----------------------------------------------------
#
# Avery: delete/archive is "only app owner, or super admin, or
# person the app creator gives owner permissions on app". A co-owner is that
# third person: they manage the app (edit, share, archive, delete) exactly
# like the owner. Appointing and removing co-owners stays with the OWNER and
# super admins only — management is delegable, the power to delegate is not.


def list_owners(slug: str) -> list[str]:
    """Co-owners only — the record owner comes from _owner_of."""
    conn = _conn()
    try:
        return _emails(conn, "org_app_owners", slug)
    finally:
        conn.close()


def _require_owner_or_super(slug: str, actor: str | None) -> str:
    a = (actor or "").strip().lower()
    if not a or (a != (_owner_of(slug) or "") and not _is_super(a)):
        raise PermissionError("owner_only")
    return a


def add_owner(slug: str, email: str, *, actor: str, mark: str | None = None) -> None:
    stamp = _stamp_for(slug, mark)  # before the question it answers
    a = _require_owner_or_super(slug, actor)
    e = (email or "").strip().lower()
    if "@" not in e:
        raise ValueError("co-owner must be an email")
    if get_spec(slug) is None:
        raise ValueError(f"no app {slug!r}")
    require_may_steer(slug, a)
    if e == (_owner_of(slug) or ""):
        raise ValueError(f"{e} already owns {slug!r}")
    conn = _conn()
    try:
        _hold_registration(conn, slug, stamp)
        conn.execute(
            "INSERT OR IGNORE INTO org_app_owners (slug, email, granted_by,"
            " created_at) VALUES (?, ?, ?, ?)",
            (slug, e, a, int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()
    _bump_registry_cache()
    log.info("org_apps: %s made %s a co-owner of %s", a, e, slug)


def remove_owner(slug: str, email: str, *, actor: str) -> None:
    a = _require_owner_or_super(slug, actor)
    conn = _conn()
    try:
        conn.execute("DELETE FROM org_app_owners WHERE slug = ? AND email = ?",
                     (slug, (email or "").strip().lower()))
        conn.commit()
    finally:
        conn.close()
    _bump_registry_cache()
    log.info("org_apps: %s removed co-owner %s from %s", a, email, slug)


# --- archive -----------------------------------------------------------------


def is_archived(slug: str) -> bool:
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT archived_at FROM org_apps WHERE slug = ?", (slug,)
        ).fetchone()
        return bool(row and row["archived_at"])
    finally:
        conn.close()


def set_archived(slug: str, archived: bool, *, actor: str) -> None:
    """Put an app away (or bring it back) without destroying anything.

    Archived apps keep their files, data, shares and grants; the gallery and
    launcher hide them, and managers see them under an Archived filter. Same
    gate as delete — can_manage — because hiding an app the org relies on is
    the same class of act as removing it.
    """
    a = (actor or "").strip().lower()
    stamp = record_stamp(slug)      # before the question it answers
    if not can_manage(slug, a):
        raise PermissionError("owner_only")
    if get_spec(slug) is None:
        raise ValueError(f"no app {slug!r}")
    conn = _conn()
    try:
        _hold_registration(conn, slug, stamp)
        if archived:
            conn.execute(
                "UPDATE org_apps SET archived_at = ?, archived_by = ?"
                " WHERE slug = ?", (int(time.time()), a, slug))
        else:
            conn.execute(
                "UPDATE org_apps SET archived_at = NULL, archived_by = NULL"
                " WHERE slug = ?", (slug,))
        conn.commit()
    finally:
        conn.close()
    _bump_registry_cache()
    log.info("org_apps: %s %s %s", a, "archived" if archived else "unarchived",
             slug)


# --- entitlements ----------------------------------------------------------
#
# Two halves that must BOTH be true before the sandbox hands a capability to a
# script: the record DECLARES it (the app asked) and a human GRANTED it (the
# owner said yes). Either half alone is nothing. Declaring is free, so the
# record stays editable data; granting is the act, so a record that quietly
# grows a capability cannot quietly gain it.


def declared_permissions(slug: str, spec: dict | None = None) -> list[str]:
    """What this app ASKS for (record data), in vocabulary order."""
    sp = spec if spec is not None else (get_spec(slug) or {})
    want = sp.get("permissions")
    return [p for p in PERMISSIONS if p in want] if isinstance(want, (list, tuple)) else []


def granted_permissions(slug: str) -> set[str]:
    """What a human has SAID YES to — intersected with what is still
    declared, so a permission dropped from the record stops applying the
    moment it is dropped, without waiting for a cleanup pass."""
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT permission FROM org_app_permissions WHERE slug = ?",
            (slug,)).fetchall()
    finally:
        conn.close()
    return {r["permission"] for r in rows
            if _still_covers(slug, r["permission"])} & set(declared_permissions(slug))


def _still_covers(slug: str, permission: str, spec: dict | None = None) -> bool:
    """A yes to `connections` is a yes to one script and one record; the other
    permissions are a yes to the app."""
    if permission != "connections":
        return True
    from neo.domain import app_reads  # noqa: WPS433
    return app_reads.granter(slug, spec) is not None


def has_permission(slug: str, permission: str, spec: dict | None = None) -> bool:
    """The one question every enforcement point asks."""
    if permission not in PERMISSIONS:
        return False
    if permission not in declared_permissions(slug, spec):
        return False
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM org_app_permissions WHERE slug = ? AND permission = ?",
            (slug, permission)).fetchone()
    finally:
        conn.close()
    return row is not None and _still_covers(slug, permission, spec)


def pending_permissions(slug: str, spec: dict | None = None) -> list[str]:
    """Declared but not yet granted — what an approval card should show."""
    granted = granted_permissions(slug)
    return [p for p in declared_permissions(slug, spec) if p not in granted]


def grant_permission(slug: str, permission: str, *, actor: str,
                     seen: str | None = None) -> None:
    """Record a human's yes. Owner (or a super-admin) only, and only for a
    permission the record actually asks for: granting something undeclared
    would let a grant outlive the app that justified it."""
    stamp = record_stamp(slug)      # before the question it answers
    a = (actor or "").strip().lower()
    if not can_manage(slug, a):
        raise PermissionError("owner_only")
    require_may_steer(slug, a)
    if permission not in PERMISSIONS:
        raise ValueError(f"unknown permission {permission!r} — one of "
                         f"{sorted(PERMISSIONS)}")
    if permission not in declared_permissions(slug):
        raise ValueError(
            f"'{slug}' does not ask for '{permission}' — add it to the "
            "record's permissions first, so what was approved is what the "
            "app declared")
    covers = None
    if permission == "connections":
        from neo.domain import app_reads  # noqa: WPS433
        covers = app_reads.check_grant(slug, a, seen)
    conn = _conn()
    try:
        _hold_registration(conn, slug, stamp)
        if covers is not None:
            app_reads.remember(conn, slug, a, covers)
        conn.execute(
            "INSERT OR REPLACE INTO org_app_permissions "
            "(slug, permission, granted_by, granted_at) VALUES (?, ?, ?, ?)",
            (slug, permission, a, int(time.time())))
        conn.commit()
    finally:
        conn.close()
    _bump_platform_cache()
    log.info("org_apps: %s granted %s to %s", a, permission, slug)
    _sync_git_config(slug, a, f"Granted permission: {permission}")


def revoke_permission(slug: str, permission: str, *, actor: str) -> None:
    a = (actor or "").strip().lower()
    if not can_manage(slug, a):
        raise PermissionError("owner_only")
    conn = _conn()
    try:
        conn.execute(
            "DELETE FROM org_app_permissions WHERE slug = ? AND permission = ?",
            (slug, permission))
        conn.commit()
    finally:
        conn.close()
    _bump_platform_cache()
    log.info("org_apps: %s revoked %s from %s", a, permission, slug)
    _sync_git_config(slug, a, f"Revoked permission: {permission}")


def permission_state(slug: str, spec: dict | None = None, *,
                     viewer: str | None = None) -> list[dict]:
    """Everything a UI needs for one app: each declared entitlement, its
    human sentence, whether it is granted, and by whom. A ``viewer`` who
    cannot open the app is not told what it reads."""
    conn = _conn()
    try:
        rows = {r["permission"]: r for r in conn.execute(
            "SELECT permission, granted_by, granted_at FROM org_app_permissions"
            " WHERE slug = ?", (slug,)).fetchall()}
    finally:
        conn.close()
    out = []
    for pm in declared_permissions(slug, spec):
        r = rows.get(pm)
        text, more = PERMISSIONS[pm], {}
        if pm == "connections":
            from neo.domain import app_reads  # noqa: WPS433
            spec = spec if spec is not None else get_spec(slug)
            if viewer is None or can_view(slug, viewer):
                text += " It asks for: " + (app_reads.describe(spec) or "nothing yet") + "."
                more = {"seen": app_reads._current(slug, spec)}
            r = r if r and _still_covers(slug, pm, spec) else None
        out.append({"permission": pm, "description": text,
                    "granted": r is not None,
                    "granted_by": r["granted_by"] if r else None,
                    "granted_at": r["granted_at"] if r else None, **more})
    return out


def set_visibility(slug: str, visibility: str, *, actor: str) -> None:
    if visibility == "public":
        raise ValueError("public apps are not enabled yet — waiting on "
                         "security safeguards")
    if visibility not in VISIBILITIES:
        raise ValueError(f"visibility must be one of {VISIBILITIES[:-1]}")
    stamp = record_stamp(slug)      # before the question it answers
    if not can_manage(slug, actor):
        raise PermissionError("owner_only")
    if visibility != "private":
        require_may_steer(slug, actor)      # whoever can use the app can use its key
    conn = _conn()
    try:
        _hold_registration(conn, slug, stamp)
        conn.execute("UPDATE org_apps SET visibility = ? WHERE slug = ?",
                     (visibility, slug))
        conn.commit()
    finally:
        conn.close()
    _bump_registry_cache()


def _stamp_for(slug: str, mark: str | None) -> tuple | None:
    """``record_stamp``, refusing an app that is not the one of ``mark``."""
    stamp = record_stamp(slug)
    if mark and _mark_of(slug, stamp) != mark:
        raise DeletedMeanwhile(f"'{slug}' was deleted meanwhile")
    return stamp


def share_app(slug: str, email: str, *, actor: str, mark: str | None = None) -> None:
    """Per-person share — internal or external invited users alike. ``mark``:
    which registration the yes was about."""
    stamp = _stamp_for(slug, mark)  # before the question it answers
    if not can_manage(slug, actor):
        raise PermissionError("owner_only")
    e = (email or "").strip().lower()
    if "@" not in e:
        raise ValueError("share target must be an email")
    require_may_steer(slug, actor)
    conn = _conn()
    try:
        _hold_registration(conn, slug, stamp)
        conn.execute(
            "INSERT OR IGNORE INTO org_app_shares (slug, email, shared_by,"
            " created_at) VALUES (?, ?, ?, ?)",
            (slug, e, (actor or "").strip().lower(), int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()
    _bump_registry_cache()


def revoke_share(slug: str, email: str, *, actor: str) -> None:
    if not can_manage(slug, actor):
        raise PermissionError("owner_only")
    conn = _conn()
    try:
        conn.execute("DELETE FROM org_app_shares WHERE slug = ? AND email = ?",
                     (slug, (email or "").strip().lower()))
        conn.commit()
    finally:
        conn.close()
    _bump_registry_cache()


def list_shares(slug: str) -> list[str]:
    conn = _conn()
    try:
        return _emails(conn, "org_app_shares", slug)
    finally:
        conn.close()


def share_app_group(slug: str, group_id: int, *, actor: str) -> None:
    """Share with an org group — membership resolves live at view time."""
    stamp = record_stamp(slug)      # before the question it answers
    if not can_manage(slug, actor):
        raise PermissionError("owner_only")
    from neo.core import org_groups  # noqa: WPS433 — lazy; org_groups imports this module
    if org_groups.get_group(int(group_id)) is None:
        raise ValueError(f"no group {group_id}")
    require_may_steer(slug, actor)
    conn = _conn()
    try:
        _hold_registration(conn, slug, stamp)
        conn.execute(
            "INSERT OR IGNORE INTO org_app_group_shares (slug, group_id,"
            " shared_by, created_at) VALUES (?, ?, ?, ?)",
            (slug, int(group_id), (actor or "").strip().lower(),
             int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()
    _bump_registry_cache()


def revoke_group_share(slug: str, group_id: int, *, actor: str) -> None:
    if not can_manage(slug, actor):
        raise PermissionError("owner_only")
    conn = _conn()
    try:
        conn.execute(
            "DELETE FROM org_app_group_shares WHERE slug = ? AND group_id = ?",
            (slug, int(group_id)))
        conn.commit()
    finally:
        conn.close()
    _bump_registry_cache()


def list_group_shares(slug: str) -> list[int]:
    conn = _conn()
    try:
        return _groups(conn, slug)
    finally:
        conn.close()


def _in_shared_group(slug: str, viewer: str) -> bool:
    gids = list_group_shares(slug)
    if not gids:
        return False
    from neo.core import org_groups  # noqa: WPS433
    return bool(set(gids) & org_groups.group_ids_of(viewer))


_ROLE_UNSET = object()


def visible_to(viewer: str | None, *, owner: str | None, visibility: str,
               shares: list[str], in_shared_group: bool = False,
               co_owners: list[str] | tuple[str, ...] = (),
               role: Any = _ROLE_UNSET) -> bool:
    """The one visibility rule, kept together so it can't drift apart.

    ``in_shared_group`` is the caller's live answer to "is this viewer a
    member of any group the app is shared with" — passed in rather than
    computed here so the rule stays a pure function of its inputs.

    ``co_owners`` are the people the owner appointed via ``add_owner``. They
    MANAGE the app (``can_manage``), so they must also be able to SEE and open
    it: before this change a co-owner could edit the record and still got
    bounced to a login page when opening the app.
    """
    if viewer is None:
        return True  # primary-user/legacy surfaces (single-tenant semantics)
    if owner == SYSTEM_OWNER:
        return True  # a shipped record is a built-in (see SYSTEM_OWNER)
    v = viewer.strip().lower()
    # ``role`` lets a caller that checks MANY rows for one viewer (the list
    # rebuild) look the viewer's role up once instead of once per row; it
    # must be exactly what _role_of(v) returns. Left unset, it is looked up
    # here lazily, as before.
    _memo: list = [] if role is _ROLE_UNSET else [role]

    def _role() -> str | None:
        if not _memo:
            _memo.append(_role_of(v))
        return _memo[0]

    if _role() in ("super_admin", "owner") or (owner and v == owner):
        return True
    if v and v in co_owners:
        return True
    if v in shares or in_shared_group:
        return True
    if visibility == "org":
        return _role() in ORG_ROLES
    if visibility == "org_guests":
        return _role() is not None  # any signed-in user, guests included
    return False  # private (and public-until-enabled)


def can_view(slug: str, viewer: str | None) -> bool:
    """Whether ``viewer`` may see this app, asked against the LIVE record.

    ``visible_to`` is the rule; this is the rule applied to what the database
    says right now. Every surface that hands an app out — the list, and the
    per-request check behind an app's own UI — goes through here, so a share
    that was revoked a second ago is revoked for all of them. A capability
    minted ten minutes ago is not an answer to this question.
    """
    if get_spec(slug) is None:
        return False
    v = (viewer or "").strip().lower() if viewer is not None else None
    return visible_to(viewer, owner=_owner_of(slug),
                      visibility=_visibility_of(slug), shares=list_shares(slug),
                      in_shared_group=bool(v) and _in_shared_group(slug, v),
                      co_owners=list_owners(slug))


def revoke_app_tokens(email: str) -> None:
    """Invalidate every app-UI capability token already minted for ``email``,
    as of now (Avery: "sign out needs to sign you out of all echo
    services"). Called on logout. A token's own signature and 12h max-age
    stay as they are — this adds a second, per-person cutoff that the app
    host checks on every request (see ``neo/web/routes/app_ui.py``), so a
    tab that already has an app open stops working on its very next request
    rather than staying good until the token's unrelated expiry.
    """
    e = (email or "").strip().lower()
    if not e:
        return
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO app_token_revocations (email, revoked_at) VALUES (?, ?)"
            " ON CONFLICT(email) DO UPDATE SET revoked_at = excluded.revoked_at",
            # Whole seconds, matching itsdangerous's own timestamp resolution
            # (TimestampSigner.get_timestamp() is `int(time.time())`). Storing
            # a sub-second float here would make a token re-minted in the SAME
            # second as this sign-out (a fast sign-out, then straight back in)
            # look older than the cutoff and get rejected too.
            (e, int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()


def app_tokens_revoked_at(email: str | None) -> float:
    """Epoch seconds (whole) before which ``email``'s app-UI tokens no longer
    work, or 0.0 if they were never revoked (every real token's mint time is
    greater than 0.0, so that is "no cutoff")."""
    e = (email or "").strip().lower()
    if not e:
        return 0.0
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT revoked_at FROM app_token_revocations WHERE email = ?", (e,)
        ).fetchone()
    finally:
        conn.close()
    return float(row["revoked_at"]) if row else 0.0


def home_tiles() -> list[dict]:
    """The built-in Home tiles, for the picker and the layout filter."""
    return [{"id": tid, **meta} for tid, meta in HOME_TILES.items()]


def card_feed(slug: str, org: str = "default") -> dict | None:
    """The record whose run FILLS this card, and the scope it writes in.

    A dashboard card and the thing that produces its number are two records:
    the card is a display record (``dashboard``), the producer carries the
    script and the ``schedule.writes`` that says where its result lands. The
    scope is declared ONCE, by the producer. Nothing is allowed to declare it
    a second time on the card: two fields that must agree eventually disagree,
    and the symptom of disagreeing here is a card that renders "nothing stored
    yet" forever while the number sits one row away.

    Returns ``{"slug", "key", "scope", "viewer"}`` for the producer, or None
    when nothing feeds this card. Deliberately NOT viewer-filtered — the
    caller has already decided the viewer may see the CARD, and running the
    producer is gated separately by app_runner.
    """
    for spec in list_specs(org):
        sched = spec.get("schedule")
        writes = sched.get("writes") if isinstance(sched, dict) else None
        if not isinstance(writes, dict):
            continue
        if str(writes.get("app") or "").strip() != slug:
            continue
        # Anyone can name any card. Only who manages it decides what fills it.
        feeder = _owner_of(spec["slug"])
        if feeder and not can_manage(slug, feeder):
            continue
        return {
            "slug": spec.get("slug"),
            "key": str(writes.get("key") or "").strip(),
            "scope": writes.get("scope", "user"),
            "viewer": writes.get("viewer"),
        }
    return None


def _slug_credential_names(slug: str) -> tuple[str, ...]:
    """The credential filenames an app OWNS, by construction.

    Everything in the creds dir is filed under the slug that owns it:
    ``add_app`` names a credential-holding record's token/flag
    ``f"{slug}_..."`` and ``browser_platforms`` derives the capture files the
    same way. So the slug prefix IS the ownership marking — a file inside an
    app's own name space belongs to that app and to nothing else.

    Derived rather than stored on the record on purpose. A settable
    "I own this" field is one more thing every caller has to remember, it can
    disagree with where the bytes actually live, and the failure mode of
    getting it wrong is deleting somebody else's credential.
    """
    return (
        f"{slug}_token.json",
        f"{slug}_enabled.flag",
        f"{slug}_browser_cookies.json",
        f"{slug}_browser_session.json",
    )


# Keys Neo's own code reads that no registry row or shipped record names.
_NEOS_OWN_TOKENS = frozenset({
    "ms_graph_admin_token.json", "buffer_token.json", "github_installation_token.json", "notion_token.json",
    "slack_user_token.json", "microsoft_app_secret.json", "homevm_agent_tokens.json",
    "wellfound_session.json", "provider_keys.json"})


def _neos_credential_names(*, strict: bool = False) -> set[str]:
    """Credential filenames that are Neo's own, whatever any record says.
    ``strict``: raise when a source cannot be read, instead of a shorter list."""
    from neo.core.spawn_options import ORG_CARD_FILE  # noqa: WPS433
    # Neo's own, which no record or registry row names in full.
    in_use: set[str] = {"vault_enabled.flag", "neo_system_secrets.json",
                        "ms_graph_admin_enabled.flag", ORG_CARD_FILE, *_NEOS_OWN_TOKENS}
    try:
        from neo.core.providers import PROVIDERS  # noqa: WPS433
        in_use |= {p["card_keyfile"] for p in PROVIDERS.values() if p.get("card_keyfile")}
        from neo.core import org_rows  # noqa: WPS433
        from neo.domain.social_browser import _STATIC_PLATFORMS  # noqa: WPS433
        for row in _STATIC_PLATFORMS.values():
            in_use |= {row[k] for k in ("flag", "session", "cookies") if row.get(k)}
        for row in org_rows.list_rows("provisioned_identity"):
            in_use |= {str(row[k]) for k in ("token_file", "flag_file") if row.get(k)}
    except Exception:  # noqa: BLE001
        if strict:
            raise
        log.warning("org_apps: could not read Neo's own credential names", exc_info=True)
    try:
        from neo.core.integrations_registry import REGISTRY  # noqa: WPS433
        for ig in REGISTRY:
            for v in (getattr(ig, "token_file", None),
                      getattr(ig, "flag_file", None)):
                if v:
                    in_use.add(str(v))
        for spec in _shipped_sign_ins():
            in_use |= {str(spec[k]) for k in ("token_file", "flag_file") if spec.get(k)}
    except Exception:  # noqa: BLE001
        if strict:
            raise
        log.warning("org_apps: could not read the registry for credential "
                    "cleanup", exc_info=True)
    return in_use


def _credential_names_in_use(*, besides: str | None = None, strict: bool = False) -> set[str]:
    """Credential filenames a SURVIVING record or a shipped registry row names.

    Belt to the slug-prefix brace. A runtime app registered under a slug the
    static registry already ships (``clickup``) would otherwise "own" that
    row's token by prefix alone, and removing the app would take the shipped
    integration's credential with it. Likewise a second record that borrows
    this app's file keeps the bytes alive: a live borrower's credential must
    not be destroyed by someone else's delete.

    ``besides`` leaves out one record: the app being deleted or saved.

    Best-effort for cleanup, which must not depend on either source being
    readable. ``strict``, for a save: raise instead of a shorter list.
    """
    in_use = _neos_credential_names(strict=strict)
    try:
        for spec in _every_record():
            if besides is not None and spec.get("slug") == besides:
                continue
            for v in (spec.get("token_file"), spec.get("flag_file"), *spec.get("damaged", ())):
                if v:
                    in_use.add(str(v))
            if _reads_bare_name(spec) and not _CREDENTIAL_STEM_RE.fullmatch(spec["slug"]):
                in_use.add(f"{spec['slug']}.json")      # where its key is, if any
    except Exception:  # noqa: BLE001
        if strict:
            raise
        log.warning("org_apps: could not read records for credential cleanup",
                    exc_info=True)
    return in_use


def _own_credential_names(spec: dict) -> set[str]:
    """The credential filenames in this app's own name space."""
    slug = str(spec["slug"]).strip()
    names = {*_slug_credential_names(slug), f"{slug}_oauth_client.json"}
    # A record may also name its own file explicitly — an older row carrying
    # the former default, or a deliberate rename. Honour that only while it
    # stays inside the app's own name space; anything else is borrowed and
    # stays on disk.
    # Of ``kept_files`` only the names Neo itself gives: another one it had may
    # be a longer-named app's by now.
    kept = spec.get("kept_files")
    kept = {str(n) for n in kept} if isinstance(kept, list) else set()      # a damaged one: none
    names |= kept & {f"{slug}_app-token.json"}
    for v in (spec.get("token_file"), spec.get("flag_file"), *(spec.get("damaged") or ())):
        if not v or "/" in str(v) or str(v).startswith("."):
            continue
        if str(v).startswith(f"{slug}_") or (
                v == f"{slug}.json" and not _CREDENTIAL_STEM_RE.fullmatch(slug)):
            names.add(str(v))
    if ((_reads_bare_name(spec) or f"{slug}.json" in (spec["token_file"], *kept))
            and not _CREDENTIAL_STEM_RE.fullmatch(slug)):
        names.add(f"{slug}.json")   # where a record without a name keeps its key
    return names


def _stamp_mark(slug: str, conn: sqlite3.Connection | None = None) -> str:
    """``record_stamp`` for a place people can read: it names nobody."""
    return _mark_of(slug, record_stamp(slug, conn))


def _mark_of(slug: str, stamp: tuple | None) -> str:
    return hashlib.sha256(repr((slug, stamp)).encode()).hexdigest()[:32]


def apps_using_credential(name: str, org: str = "default", *,
                          fresh: bool = False) -> list[list[str]]:
    """Whose credential file ``name`` is now, as ``[slug, mark]`` pairs to keep
    with a request for it. Empty for a file that is no app's, or Neo's own."""
    if not name or name in _neos_credential_names() | _shipped_client_files():
        return []
    return [[s["slug"], _stamp_mark(s["slug"])]
            for s in (_list_specs_uncached if fresh else list_specs)(org)
            if name in _own_credential_names(s) or name in (s.get("token_file"), s.get("flag_file"))]


@contextlib.contextmanager
def still_using_credential(apps: list[list[str]], name: str = ""):
    """For a credential typed in for ``apps`` (see apps_using_credential): one of
    them stays registered for the block. DeletedMeanwhile when none is left.
    Without ``apps`` file ``name`` was no app's: TakenMeanwhile when it is now."""
    if not apps:
        apps_using_credential(name, fresh=True)     # the first look-up may write
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not apps:
            if apps_using_credential(name, fresh=True):
                raise TakenMeanwhile("another app uses that name now")
        elif not any(_stamp_mark(slug, conn) == mark for slug, mark in apps):
            raise DeletedMeanwhile("the app this was for was deleted meanwhile")
        yield
    finally:
        conn.close()


def removal_deletes_sign_ins(slug: str) -> bool:
    """Does removing ``slug`` delete the sign-ins or keys people saved for it?
    Not for one whose token file is also Neo's own (``_delete_credential_files``)."""
    spec = get_spec(slug)
    if not spec:
        return False
    names = _own_credential_names(spec) - _credential_names_in_use(besides=slug)
    return str(spec.get("token_file") or f"{slug}_token.json") in names


def _delete_credential_files(spec: dict | None) -> None:
    """Scrub a removed app's OWN token/flag bytes — never one it BORROWS.

    Why scrub at all: the slug is derived from the display name, so re-adding
    "Acme Expense" after deleting it lands on the SAME filenames. Dropping
    only the DB row left the token/flag on disk, and the moment anyone
    re-created that slug ``status_for`` read the old file and reported it
    "connected" before a human ever supplied a new credential (
    marketplace delete/re-add audit). Covers both the flat org-mode path and
    every per-user namespace (personal/split identity_mode) — once the record
    is gone we can no longer ask the registry which mode applied, so sweep
    both.

    Why OWNERSHIP: the first version unlinked whatever the
    record's ``token_file``/``flag_file`` NAMED. That is right for a file the
    app owns and destructive for one it borrows. ``sample_app`` points at
    the shared ``clickup_token.json`` precisely so it can reuse the key the
    vault has held since May; removing that app would have deleted the ClickUp
    credential out from under every other caller of it. What gets deleted is
    now decided by the creds-dir name space, not by what the record points at,
    so a record can only ever delete inside its own name.
    """
    if not spec:
        return
    slug = str(spec.get("slug") or "").strip()
    if not slug:
        return
    names = _own_credential_names(spec)
    names -= _credential_names_in_use(besides=slug) | _shipped_client_files()
    if not names:
        return
    try:
        from neo.core.integrations_registry import creds_dir  # noqa: WPS433
    except Exception:  # noqa: BLE001
        return
    base = creds_dir()
    for name in names:
        (base / name).unlink(missing_ok=True)
    users_dir = base / "users"
    try:
        user_dirs = [p for p in users_dir.iterdir() if p.is_dir()] if users_dir.is_dir() else []
        # A person's second account keeps its key one level down (connections.account_dir).
        user_dirs += [p for d in user_dirs for p in d.glob("accounts/*") if p.is_dir()]
    except OSError:
        user_dirs = []
    for user_dir in user_dirs:
        (user_dir / "accounts" / f"{slug}.default").unlink(missing_ok=True)
        for name in names:
            (user_dir / name).unlink(missing_ok=True)


class FilesNotDeleted(OSError):
    """A credential file of the app could not be deleted, so the app was not."""


def remove_app(slug: str, *, actor: str | None = None) -> bool:
    """Delete an app for good. With ``actor``, gated on can_manage (owner,
    co-owner, or super admin — Avery); actor=None is reserved for
    trusted internal cleanup paths that did their own gating.

    Raises ``app_service.ServiceStillRunning``, with nothing deleted, when the
    app has a service that cannot be stopped, and ``FilesNotDeleted``, with the
    record kept, when one of its credential files cannot be deleted."""
    stamp = record_stamp(slug)      # before the question it answers
    if actor is not None and not can_manage(slug, actor):
        raise PermissionError("owner_only")
    from neo.domain import app_leftovers  # noqa: WPS433 — it imports this module
    spec = get_spec(slug)
    # Before anything is deleted, because it may refuse.
    had_service = bool(spec) and app_leftovers.retire_service(slug, spec)
    conn = _conn()
    try:
        try:
            _hold_registration(conn, slug, stamp)
        except DeletedMeanwhile:        # someone else was faster; the name may be another app now
            return False
        app_leftovers.leave_data(conn, slug)
        # Before the record is gone, and allowed to fail: afterwards the name is
        # free, and its next owner would get these credentials.
        try:
            if spec or _owner_of(slug) is not None:   # an unreadable record too
                app_leftovers.delete_install_files(slug)
                _delete_credential_files(spec or {"slug": slug})
        except OSError as e:
            raise FilesNotDeleted(f"One of its key files could not be deleted "
                                  f"({type(e).__name__}). Try again, or ask an admin "
                                  "to check the credentials folder.") from e
        n = conn.execute("DELETE FROM org_apps WHERE slug = ?", (slug,)).rowcount
        # Grants die with the record. A slug can be re-registered by anyone,
        # and an orphaned "yes" that a new app inherits is exactly the
        # privilege a fresh app must not start with.
        conn.execute("DELETE FROM org_app_permissions WHERE slug = ?", (slug,))
        conn.execute("DELETE FROM org_app_shares WHERE slug = ?", (slug,))
        conn.execute("DELETE FROM org_app_owners WHERE slug = ?", (slug,))
        conn.execute("DELETE FROM org_app_group_shares WHERE slug = ?", (slug,))
        conn.execute("DELETE FROM org_app_private_net_approvals WHERE slug = ?",
                     (slug,))
        conn.execute("DELETE FROM org_app_borrowed_key_approvals WHERE slug = ?",
                     (slug,))
        # So do the script, its versions and runs, store releases, customer
        # installs and connection grants. Same transaction as the record.
        # Only with a record: a shipped app's script can exist without one.
        if n:
            app_leftovers.purge(conn, slug)
            app_leftovers.close_connection(conn, slug)
        conn.commit()
    finally:
        conn.close()
    _bump_registry_cache()
    if n:
        # The app's pages, their history and its stored data die with it, for
        # the same reason the grants do: a slug is re-registrable by anyone,
        # and a fresh app must not inherit the last one's UI or its data.
        # Imported here, not at module scope — app_ui imports THIS module.
        if had_service:
            try:
                from neo.domain import app_service, app_service_keys  # noqa: WPS433
                app_service.drop_credential_copy(slug)
                app_service_keys.forget(slug)
                app_service.drop_files(slug, everything=True)
            except Exception:  # noqa: BLE001
                log.warning("org_apps: release cleanup failed for %s", slug,
                            exc_info=True)
        try:
            from neo.domain import app_ui  # noqa: WPS433
            app_ui.remove_ui(slug)
        except Exception:  # noqa: BLE001
            pass
        try:
            # The app's SOURCE history dies with it for the same reason: a
            # slug is re-registrable by anyone, and a fresh app must not
            # inherit the last one's code. Export it first if it mattered
            # (app_git.bundle) — removal is not recoverable.
            from neo.domain import app_git  # noqa: WPS433
            app_git.remove(slug)
        except Exception:  # noqa: BLE001
            log.warning("org_apps: git tree cleanup failed for %s", slug,
                        exc_info=True)
    return bool(n)


def service_unit_name(slug: str) -> str:
    """The systemd unit for a service app, or ValueError.

    The name goes to ``sudo systemctl`` and ``sudo tee``. No install ships a
    sudo rule for them; one an administrator adds may be broad, since sudo
    matches with fnmatch and ``*`` there spans ``/``. So the safety has to
    come from the NAME, not from the rule:

    * ``_SLUG_RE`` admits no ``/`` or ``.``, so no traversal out of
      /etc/systemd/system and no ``foo.service.service``;
    * no ``@``, so a slug cannot become a systemd template instance;
    * no ``-``, and the ``neo-app-`` prefix is its own namespace: there are
      zero ``neo-app*`` units today, so a slug cannot name an existing Neo
      unit and have us restart THAT.

    The regex below is re-checked here rather than assumed from the caller,
    because this string is handed to sudo.
    """
    unit = f"neo-app-{slug}.service"
    if not _SLUG_RE.fullmatch(slug or "") or not _UNIT_RE.fullmatch(unit):
        raise ValueError(f"unsafe service unit name for slug {slug!r}")
    return unit


def service_port(slug: str, org: str = "default") -> int | None:
    spec = get_spec(slug, org)
    port = (spec or {}).get("port")
    return int(port) if port else None


def _ports(conn: sqlite3.Connection) -> dict[str, int]:
    """Every port a record holds, read here and not from the registry cache,
    which another process's write reaches a moment later."""
    out = {}
    # As bytes: one record that is not text must not cost the others their port.
    for slug, text in conn.execute("SELECT CAST(slug AS BLOB), CAST(spec_json AS BLOB) FROM org_apps"):
        try:
            port = json.loads(text).get("port")
            if port:
                out[slug.decode()] = int(port)
        except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
            continue
    return out


def assign_service_port(slug: str, org: str = "default") -> int:
    """Give this service app a loopback port, once. Idempotent.

    Not settable through ``update_app``: a record that could choose its own
    port could choose one already in use, and the only symptom would be the
    second service failing to bind long after anyone was watching.
    """
    spec = get_spec(slug, org)
    if spec is None:
        raise ValueError(f"no app '{slug}'")
    if spec.get("kind") != "service":
        raise ValueError(f"'{slug}' is not a service app")
    if spec.get("port"):
        return int(spec["port"])
    # And what is really in use, by the port or by its egress twin: a service
    # whose app was deleted without stopping it holds a port no record shows.
    from neo.domain import app_ports, app_service  # noqa: WPS433
    busy = app_ports.in_use()
    busy |= {p - app_service.EGRESS_PORT_OFFSET for p in busy}
    lo, hi = SERVICE_PORT_RANGE
    conn = _conn()
    try:
        # Chosen and written under one write lock: two installs at the same
        # moment were given the same port.
        conn.execute("BEGIN IMMEDIATE")
        ports = _ports(conn)
        if slug in ports:
            return ports[slug]
        taken = busy | set(ports.values())
        free = next((p for p in range(lo, hi + 1) if p not in taken), None)
        if free is None:
            raise ValueError(f"no free service port in {lo}-{hi}")
        row = conn.execute("SELECT CAST(spec_json AS BLOB) AS spec_json FROM org_apps WHERE slug = ? AND org = ?",
                           (slug, org)).fetchone()
        if row is None:
            raise ValueError(f"no app '{slug}'")
        spec = {**_loads(row["spec_json"]), "port": free}
        conn.execute("UPDATE org_apps SET spec_json = ? WHERE slug = ? AND org = ?",
                     (json.dumps(spec), slug, org))
        conn.commit()
    finally:
        conn.close()
    _bump_platform_cache()
    log.info("org_apps: service %s assigned port %d", slug, free)
    return free


def release_service_port(slug: str, org: str = "default") -> int | None:
    """Hand the port back when a service app is removed.

    Without this a removed app keeps its number forever and the range (100
    of them) only ever shrinks. Returns the port that was freed, or None if
    it had none.
    """
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT CAST(spec_json AS BLOB) AS spec_json FROM org_apps WHERE slug = ? AND org = ?",
                           (slug, org)).fetchone()
        spec = _loads(row["spec_json"]) if row else {}
        if not spec.get("port"):
            return None
        freed = int(spec.pop("port"))
        conn.execute("UPDATE org_apps SET spec_json = ? WHERE slug = ? AND org = ?",
                     (json.dumps(spec), slug, org))
        conn.commit()
    finally:
        conn.close()
    _bump_platform_cache()
    log.info("org_apps: service %s released port %d", slug, freed)
    return freed


def list_specs(org: str = "default", *, viewer: str | None = None,
               stamped: bool = False) -> list[dict[str, Any]]:
    """App rows, filtered to what ``viewer`` may see. ``stamped`` adds each row's
    ``record_stamp`` as ``_stamp``, for code that saves something for the app
    later. It names who made the app, so no other caller gets it.

    viewer=None means the primary-user/legacy surfaces (single-tenant
    semantics): everything. Every row carries owner/visibility/shares so the
    UI can render the sharing controls the way tasks and devices do.

    Served from the registry cache below (per org+viewer, 60s TTL, every
    same-process write and the cross-process sentinel invalidate it, one
    thread refills while the rest wait). The uncached read is 1 + 3N sqlite
    opens — 290 connections and 2,900 statements for 72 apps, half a second
    idle and 1–36s on the afternoon — and the Apps page, Home
    tiles, every icon and every credential resolution all go through it.
    The cache machinery had been written for exactly this and nothing read
    from it. Callers get their own copy: the Apps page annotates rows.
    """
    # Keyed by the database file too: tests (and staging) point the module
    # at a different file through NEO_STATE_DB mid-process.
    key = (str(_db_path()), org, (viewer or "").strip().lower() or None)
    now = time.monotonic()
    version = _registry_version()
    with _registry_cache_lock:
        hit = _registry_cache.get(key)
        gen = _registry_cache_gen
    if hit and hit[1] == gen and hit[3] == version:
        if hit[0] > now:
            return _own_copy(hit[2], stamped)
        # Expired by TTL ONLY: no write in this process (gen) or another
        # (version sentinel) since it was built, so it is very probably still
        # the right answer. Serve it now and let ONE background thread
        # refresh, instead of every caller queueing behind a rebuild
        # (Home and the Apps page waited 4-8s on exactly this).
        # Bounded, so an entry nobody asked for in a while is rebuilt in line.
        if now - hit[0] < _REGISTRY_STALE_MAX_S:
            _refresh_in_background(key, org, viewer)
            return _own_copy(hit[2], stamped)
    with _fill_lock_for(key):  # single-flight PER KEY: one rebuild, the rest wait
        with _registry_cache_lock:
            hit = _registry_cache.get(key)
            gen = _registry_cache_gen
        if hit and hit[0] > now and hit[1] == gen and hit[3] == version:
            return _own_copy(hit[2], stamped)
        rows = _fill_list_specs(key, org, viewer, gen, version)
        return _own_copy(rows, stamped)


def _own_copy(rows: list[dict[str, Any]], stamped: bool) -> list[dict[str, Any]]:
    """The caller's own copy of the cached rows, without the stamp unless asked."""
    rows = copy.deepcopy(rows)
    if not stamped:
        for row in rows:
            row.pop("_stamp", None)
    return rows


def _fill_list_specs(key, org: str, viewer: str | None, gen: int,
                     version: int) -> list[dict[str, Any]]:
    """Rebuild one list_specs cache entry and publish it unless a write
    landed mid-rebuild. Caller holds that key's fill lock."""
    rows = _list_specs_uncached(org, viewer=viewer, stamped=True)
    with _registry_cache_lock:
        if _registry_cache_gen == gen:  # a write mid-rebuild wins
            _registry_cache[key] = (
                time.monotonic() + _REGISTRY_CACHE_TTL_S, gen, rows, version)
    return rows


def _refresh_in_background(key, org: str, viewer: str | None) -> None:
    """Start at most one refresh thread per cache key."""
    with _registry_cache_lock:
        if key in _registry_refreshing:
            return
        _registry_refreshing.add(key)

    def _run() -> None:
        try:
            with _fill_lock_for(key):
                with _registry_cache_lock:
                    hit = _registry_cache.get(key)
                    gen = _registry_cache_gen
                version = _registry_version()
                if hit and hit[0] > time.monotonic() and hit[1] == gen \
                        and hit[3] == version:
                    return  # someone refreshed it while we waited
                _fill_list_specs(key, org, viewer, gen, version)
        except Exception:  # noqa: BLE001 — the next caller rebuilds in line
            log.exception("org_apps: background list_specs refresh failed")
        finally:
            with _registry_cache_lock:
                _registry_refreshing.discard(key)

    try:
        threading.Thread(target=_run, name="org-apps-refresh",
                         daemon=True).start()
    except Exception:  # noqa: BLE001 — can't spawn: the TTL path still works
        with _registry_cache_lock:
            _registry_refreshing.discard(key)


def _fill_lock_for(key) -> threading.RLock:
    """The fill lock for ONE cache key. Previously, a single global
    RLock covered every key (and custom_integrations), so one viewer's
    rebuild queued every other viewer's request and the Home tiles behind
    it. Re-entrant for the same reason the global one was."""
    with _registry_cache_lock:
        lk = _registry_fill_locks.get(key)
        if lk is None:
            lk = _registry_fill_locks[key] = threading.RLock()
        return lk


def _slug_map(conn: sqlite3.Connection, sql: str, col: str, cast=_text
              ) -> dict[str, list]:
    """slug -> [col, ...] for a whole sidecar table in ONE statement, the
    per-slug ORDER BY preserved (the query orders by slug, then col)."""
    out: dict[str, list] = {}
    for r in conn.execute(sql):
        try:
            out.setdefault(r["slug"], []).append(cast(r[col]))
        except (TypeError, ValueError, OverflowError):
            log.warning("org_apps: damaged %s for %r, skipped", col, r["slug"])
    return out


def _list_specs_uncached(org: str = "default", *, viewer: str | None = None,
                         stamped: bool = False) -> list[dict[str, Any]]:
    # ONE connection and four statements, not 1 + 5N: previously, every
    # row called list_owners twice, list_shares, list_group_shares and
    # _role_of, each opening its own connection (521 opens and ~1s for 104
    # apps). The per-slug helpers stay for single-app callers; this reads
    # the same tables with the same per-slug ordering.
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT slug, CAST(spec_json AS BLOB) AS spec_json, enabled, created_by,"
            " CAST(created_at AS INTEGER) AS created_at, owner_email, visibility, archived_at, reg_id"
            " FROM org_apps WHERE org = ?"
            " ORDER BY slug",
            (org,),
        ).fetchall()
        owners_by = _slug_map(
            conn, "SELECT slug, email FROM org_app_owners ORDER BY slug, email",
            "email")
        shares_by = _slug_map(
            conn, "SELECT slug, email FROM org_app_shares ORDER BY slug, email",
            "email")
        groups_by = _slug_map(
            conn, "SELECT slug, group_id FROM org_app_group_shares"
            " ORDER BY slug, group_id", "group_id", int)
    finally:
        conn.close()
    # The viewer's group memberships, once — not once per row.
    viewer_gids: set[int] = set()
    if viewer:
        try:
            from neo.core import org_groups  # noqa: WPS433
            viewer_gids = org_groups.group_ids_of(viewer.strip().lower())
        except Exception:  # noqa: BLE001 — groups must never kill the list
            pass
    # The viewer's role, once (looked up lazily: most viewers never need it
    # past the first row that isn't theirs).
    role_memo: list = []
    out = []
    for r in rows:
        try:
            spec = _loads(r["spec_json"])
            if not isinstance(spec["slug"], str) or not isinstance(r["slug"], str):
                raise ValueError("its slug is no text")
            spec = _tidy(spec)
        except Exception:  # noqa: BLE001 — a corrupt row must not kill the list
            log.warning("org_apps: corrupt spec for %r — skipped", r["slug"])
            continue
        owner = _text(r["owner_email"] or r["created_by"]).strip().lower() or None
        visibility = _text(r["visibility"]) or "private"
        slug = spec["slug"] = r["slug"]     # what every other table knows it by
        shares = list(shares_by.get(slug, ()))
        group_shares = list(groups_by.get(slug, ()))
        co_owners = list(owners_by.get(slug, ()))
        if viewer is not None and not role_memo \
                and owner != SYSTEM_OWNER:
            role_memo.append(_role_of(viewer.strip().lower()))
        if not visible_to(viewer, owner=owner, visibility=visibility,
                          shares=shares,
                          in_shared_group=bool(viewer_gids
                                               & set(group_shares)),
                          co_owners=co_owners,
                          **({"role": role_memo[0]} if role_memo else {})):
            continue
        spec["_enabled"] = bool(r["enabled"])
        spec["_owner"] = owner
        spec["_visibility"] = visibility
        spec["_shared_with"] = shares
        spec["_owners"] = list(co_owners)
        spec["_group_shares"] = group_shares
        spec["_archived"] = bool(r["archived_at"])
        if stamped:
            spec["_stamp"] = _row_stamp(r)
        out.append(spec)
    return out


def _bump_platform_cache() -> None:
    """Tell social_browser its merged PLATFORMS view is stale.

    Without this a freshly-registered browser app is undrivable for up to the
    cache TTL — which reads as "it didn't work" to whoever just signed in.
    """
    _bump_registry_cache()
    try:
        from neo.domain import social_browser  # noqa: WPS433

        social_browser.bump_runtime_platforms()
    except Exception:  # noqa: BLE001 — best effort; the TTL still expires
        pass


# --- custom_integrations cache ---------------------------------------------
# custom_integrations() is the fan-out point every registry lookup funnels
# through: integrations_registry.get_integration() scans all_integrations(),
# and connections.token_path()/flag_path() each call get_integration() up to
# four times PER ROW of a status listing. Uncached, one GET /api/integrations
# re-read the org_apps tables hundreds of times (~43 sqlite connections per
# custom_integrations call), and by 21 records the endpoint took
# 9-14s — served from an async handler, that BLOCKED the event loop, so every
# page of the app read as "not loading" (Avery's outage report).
#
# Same-process writes invalidate instantly via _bump_registry_cache(); the
# short TTL bounds staleness from OTHER processes (an echo worker registering
# an app writes the same DB file) — well under how fast a human can switch
# from "task said done" to the dashboard.
# 3s was the whole story of a second outage. Every credential
# resolution funnels through here too (identity_mode -> get_integration ->
# all_integrations -> custom_integrations), the sweeps resolve a credential
# per Metabase query from 8+12 threads at once, and a 3s TTL with no
# single-flight meant a HERD of list_specs (1 + 3N SQLite opens each) every
# three seconds — 570k context switches/s and a stalled event loop. The
# cache now lives 60s; cross-process staleness is bounded not by time but by
# a SENTINEL FILE next to the DB that every writer touches (_bump_registry_
# cache), so another process registering an app still shows up on the very
# next read. A miss refills single-flight: one thread rebuilds, the rest
# wait for its result instead of each rebuilding.
_REGISTRY_CACHE_TTL_S = float(os.environ.get("ORG_APPS_CACHE_TTL", "60"))
_registry_cache_lock = threading.Lock()
# Re-entrant: the uncached read goes through visible_to/_role_of, and a
# helper on that path may legitimately ask for the list again. A plain Lock
# there is a deadlock on the second call from the same thread.
_registry_fill_lock = threading.RLock()  # legacy name; no longer taken
# Per-cache-key fill locks and the keys a background refresh is
# already running for. Keys are (db, org, viewer) for list_specs and
# ("ci", org, viewer) for custom_integrations — a handful per process.
_registry_fill_locks: dict = {}
_registry_refreshing: set = set()
# How long past its TTL an entry may still be served while ONE thread
# refreshes it in the background. Only TTL expiry qualifies: any write
# (this process: gen; another: the version sentinel) forces a rebuild.
_REGISTRY_STALE_MAX_S = float(os.environ.get("ORG_APPS_STALE_MAX", "600"))
_registry_cache_gen = 0
_registry_cache: dict[tuple[str, str, str | None], tuple[float, int, list, int]] = {}


def _registry_version_path() -> Path:
    return _db_path().with_name(_db_path().name + ".org_apps.version")


def _registry_version() -> int:
    """mtime_ns of the sentinel, or 0 when it does not exist yet (nobody has
    written since the sentinel was introduced: nothing to be stale about)."""
    try:
        return _registry_version_path().stat().st_mtime_ns
    except OSError:
        return 0


def _bump_registry_cache() -> None:
    global _registry_cache_gen
    with _registry_cache_lock:
        _registry_cache_gen += 1
        _registry_cache.clear()
    try:  # tell OTHER processes; best effort, the TTL still bounds it
        p = _registry_version_path()
        p.touch(exist_ok=True)
        os.utime(p, None)
    except OSError:
        pass


def browser_platforms(org: str = "default") -> list[dict]:
    """browser_session records, shaped for social_browser.PLATFORMS.

    NOT viewer-filtered, deliberately: the platform table is machinery, and
    the *credential* is what's per-person (social_browser resolves the cookies
    file through connections.token_path(user, slug)). Filtering here would
    make a shared app undrivable for the very people it was shared with.
    Visibility is enforced where it belongs — on what a person can SEE and
    connect.

    Filenames follow the slug so a rename never has to move a file on disk:
      flag     <slug>_enabled.flag          (matches add_app's default)
      cookies  <slug>_browser_cookies.json  (what capture actually writes)
      session  <slug>_browser_session.json  (local storage-state capture)

    NB the built-in `linkedin_browser` row gets this wrong — its token_file
    names the SESSION file while capture writes the COOKIES file, so a
    cookie-only capture can read as Disconnected. Records don't inherit that.
    """
    out: list[dict] = []
    for spec in list_specs(org):
        if spec.get("kind") != "browser_session":
            continue
        if not spec.get("_enabled", True):
            continue
        login = spec.get("login_url")
        if not login:
            continue  # nothing to open; not drivable
        slug = spec["slug"]
        out.append({
            "slug": slug,
            "flag": spec.get("flag_file") or f"{slug}_enabled.flag",
            "cookies": f"{slug}_browser_cookies.json",
            "session": f"{slug}_browser_session.json",
            "login_url": login,
            "warm_url": spec.get("warm_url") or login,
            "label": spec.get("display_name") or slug,
            # Does the SERVER-launched browser for this site need to look like
            # one a person uses? Carried through so the streamed-sign-in path
            # can read it off PLATFORMS without a second DB round-trip.
            "stealth": bool(spec.get("stealth")),
            # The record's declared egress hosts widen the capture-all cookie
            # filter: a federated sign-in (portal.azure.com hands auth to
            # login.microsoftonline.com) sets its session cookies on a host
            # the login_url's domain never matches, and dropping them makes
            # every replay bounce back to the sign-in page.
            "egress_domains": [d for d in hosts if isinstance(d, str)]
            if isinstance(hosts := spec.get("egress_domains"), (list, tuple)) else [],
        })
    return out


def custom_integrations(org: str = "default", *, viewer: str | None = None) -> list:
    """DB rows as Integration objects, for merging with the static REGISTRY.

    Viewer-filtered: a private app never renders on someone else's dashboard.
    Best-effort by design: a bad row is skipped with a log line rather than
    taking down every consumer of the registry.
    """
    import dataclasses  # noqa: WPS433

    from neo.core.integrations_registry import Integration  # noqa: WPS433

    cache_key = (org, (viewer or "").strip().lower() or None)

    def _fresh_hit():
        now = time.monotonic()
        hit = _registry_cache.get(cache_key)
        if hit and hit[1] == _registry_cache_gen \
                and now - hit[0] < _REGISTRY_CACHE_TTL_S \
                and hit[3] == _registry_version():
            # Copy the list so a caller's append/sort can't poison the cache;
            # the Integration rows themselves are treated as immutable
            # everywhere (same contract as the static REGISTRY tuple entries).
            return list(hit[2])
        return None

    with _registry_cache_lock:
        got = _fresh_hit()
    if got is not None:
        return got
    # Single-flight refill: whoever gets the fill lock second finds the
    # first one's result waiting and never touches the database.
    # Per key: one viewer's refill no longer queues every other
    # viewer, nor the list_specs callers (they take their own key's lock, and
    # the order is always this lock -> list_specs' lock, never the reverse).
    with _fill_lock_for(("ci",) + cache_key):
        with _registry_cache_lock:
            got = _fresh_hit()
            gen = _registry_cache_gen
        if got is not None:
            return got
        return _custom_integrations_uncached(org, viewer, cache_key, gen)


def spec_to_integration(spec: dict):
    """One stored record -> an Integration row (raises on a bad record).

    Shared by the merged registry list and by app_seed's built-in fallback,
    so a seeded record and its stored copy can never derive differently."""
    import dataclasses  # noqa: WPS433
    from neo.core.integrations_registry import Integration  # noqa: WPS433

    # A record carries fields the DASHBOARD has no concept of: `permissions`
    # and `egress_domains` are sandbox vocabulary, read by app_run/app_harness,
    # and Integration has no such attributes. Passing them through would raise
    # TypeError and drop the WHOLE ROW with only a log line — which is exactly
    # what happened: declaring `permissions` on bill_spend (the documented way
    # to ask for device_browser) silently un-rendered the app from
    # /integrations and made AppClient report AppNotFound.
    # Filter against the dataclass rather than a hardcoded deny-list, so the
    # NEXT runtime-only field costs nobody a row.
    fields = {f.name for f in dataclasses.fields(Integration)}
    oauth_block = spec.get("oauth") if spec.get("kind") == "oauth" else None
    stamp = spec.get("_stamp")
    spec = {k: v for k, v in spec.items() if k in fields}
    spec["registration"] = tuple(stamp) if stamp else None
    # A record saved before validate_spec checked the types. What names the app
    # or its key drops the row (the caller logs it); the rest is left out.
    for f in ("slug", "kind", "identity_mode", "token_file", "flag_file"):
        if spec.get(f) is not None and not isinstance(spec[f], str):
            raise ValueError(f"its {f} is no text")
    spec = _tidy(spec)
    for f in ("category", "icon"):
        if spec.get(f, "") is None:
            del spec[f]
    for f in ("actions", "provides"):
        if f in spec:
            spec[f] = tuple(spec[f] or ())
    # DERIVE the connect route from (kind, slug). Deliberately not a stored
    # field: start_route is rendered as an href and persisted into
    # connect-card meta, so a record-supplied value could phish a Connect
    # button inside authenticated Neo. The slug is pinned by _SLUG_RE, so the
    # derived string is uninjectable by construction.
    #
    # api_key gets NO connect route: both UIs prioritise "connect" over
    # "rotate_key", so adding one would REPLACE the working Add-key form with
    # a dead link.
    if spec.get("kind") == "browser_session" and spec.get("login_url"):
        spec["start_route"] = f"/browser-session/{spec['slug']}"
        acts = tuple(spec.get("actions") or ())
        if "connect" not in acts:
            spec["actions"] = ("connect",) + acts
    if isinstance(oauth_block, dict):
        # Same rule for the generic OAuth engine: the route, the client file
        # and the wizard's credential file are functions of the slug, never
        # record values (neo/domain/app_auth.py).
        from neo.domain import app_auth as _auth  # noqa: WPS433
        spec["start_route"] = _auth.start_route(spec["slug"])
        spec["oauth_client_file"] = _auth.client_file_name(spec["slug"])
        spec["setup"] = _auth.setup_recipe(spec["slug"], oauth_block)
        spec["revoke"] = oauth_block.get("revoke")
        # A past-expiry stamp is normal for a token Neo refreshes on read,
        # so the dashboard reads it as connected (a refused refresh stamps
        # last_refresh_error, which still shows "expired").
        spec["auto_refresh"] = _auth.refresh_enabled(oauth_block)
        acts = tuple(spec.get("actions") or ())
        if "connect" not in acts:
            spec["actions"] = ("connect",) + acts
    return Integration(**spec)


def _custom_integrations_uncached(org: str, viewer: str | None, cache_key, gen) -> list:
    import dataclasses  # noqa: WPS433

    version = _registry_version()   # before reading: a change elsewhere since then counts
    try:        # once, not once per app: all the records are read for each key check
        records = _every_record()
    except Exception:  # noqa: BLE001 (each check below reads them itself, or says it cannot)
        records = None
    out = []
    for spec in list_specs(org, viewer=viewer, stamped=True):
        if not spec.pop("_enabled", True):
            continue
        # A user-generated app is not a connection: it holds no credential, so
        # it has nothing to say on a credentials dashboard. It renders on the
        # apps surfaces (gallery, launcher, start-page picker) instead.
        if spec.get("kind") == "app":
            continue
        for meta in ("_owner", "_visibility", "_shared_with"):
            spec.pop(meta, None)
        try:
            row = spec_to_integration(spec)
            try:
                why = borrowed_key_refusal(spec["slug"], records=records, gen=gen)
            except Exception:  # noqa: BLE001 (cannot be told: treat it as not approved)
                log.warning("org_apps: %s: key check failed", spec["slug"], exc_info=True)
                why = "Neo could not check whether this app may use its key."
            if why:
                # Second wall behind connections.credentials_for: nothing that
                # reads the row finds the key, or offers to replace it.
                row = dataclasses.replace(
                    row, token_file=f"{spec['slug']}.awaiting-approval", flag_file=None,
                    start_route=None, actions=(), note=why)
            out.append(row)
        except Exception as e:  # noqa: BLE001
            log.warning("org_apps: row %s not loadable: %s", spec.get("slug"), e)
    with _registry_cache_lock:
        # Only publish if no write landed while we were reading — a stale
        # snapshot must never outlive the bump that should have killed it.
        if gen == _registry_cache_gen:
            _registry_cache[cache_key] = (time.monotonic(), gen, out, version)
    return list(out)
