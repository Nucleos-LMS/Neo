#!/usr/bin/env python3
"""neo-setup restore: import an old source-checkout box into a PACKAGED install.

    sudo neo-setup restore <backup.tar.gz>             # plan only (the default)
    sudo neo-setup restore <backup.tar.gz> --apply     # do it
    sudo neo-setup restore --from-legacy <old root>    # the old checkout on this disk
    sudo neo-setup restore --from-legacy <old root> --apply

The ONE-TIME cutover. The old box ran out of a git checkout, with code AND
data under its repo root; its layout is spelled in exactly one place,
``legacy_map.py`` next to this file (old relative path -> NEO_DATA-relative
path, env key renames, which .env files exist). Its credentials sat in a
folder of their own (discovered from the old env / org settings), app records
and jobs in the old service user's home, settings in three .env files and in
unit drop-ins. A packaged install (neo/install/install.sh) keeps code in
NEO_HOME (root-owned), data in NEO_DATA, config in one neo.env, runs as the
NEO_USER service user with neo-* units.

The source is either a backup ARCHIVE of the old box (members are its absolute
paths without the leading "/"; the old repo root and service home are
DISCOVERED from the member names, --old-root / --old-home pin them) or, with
``--from-legacy``, the old checkout itself on this disk (stop the old services
first). Either way nothing in the source is moved or changed: it is COPIED.

  * files     each old folder -> its NEO_DATA home (legacy_map.REPO_DIRS /
              HOME_DIRS); a file already there with the same bytes is skipped,
              a different one is moved aside to ``<name>.pre-restore`` (then
              ``.pre-restore.2``, ...), never deleted. Workspace CLAUDE.md / .claude/settings*.json get
              the old root rewritten to the new layout.
  * DBs       state.db / storage.db / ... are copied with the sqlite backup
              API, then every TEXT value holding an old absolute path (the old
              repo root, the old service home, the old credentials folder) is
              rewritten. The columns are DISCOVERED (every table, every
              column, text values only), counted, and reported. The DB being
              replaced and the raw copy are kept in <data>/snapshots/restore-<sha>/.
              A backup made with ``sqlite3 .backup`` carries its DBs as
              ``<dir>/db/<path with / as _>.snapshot``; those are preferred
              over a raw copy in the checkout (a hot-copied DB can miss its
              -wal). Any DB file in the archive that is NOT restored is named
              in the plan, and --apply refuses when no state.db is found at all
              (--files-only to go on).
  * env       KEY=VALUE from the old .env files (earlier file wins; a later,
              different value is reported as a CONFLICT) and old unit drop-ins,
              keys renamed per legacy_map.ENV_RENAMES, are merged into neo.env:
              absent keys are appended, an install placeholder (empty /
              example.invalid) is filled in, every other existing key is KEPT,
              and layout keys are never imported. Only settings Neo knows
              (ENV_ALLOWED) are taken over; others are named and left out. Values are never printed,
              only key names. The old file is copied to neo.env.pre-restore first.
  * owners    restored data is written as the service user, so it is that user's
              from the start. Nothing changes hands afterwards.
  * then      the release's manifest migrations + the Store schema upgrade.

Refuses while any neo-* unit is active. Idempotent: a marker
(<data>/restore-applied.json) records the source sha and each DB's
post-restore sha; a second --apply finds nothing to do. A DB that changed
since the restore is never overwritten (that would lose live data).
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
import fnmatch
import hashlib
import json
import lzma
import os
import pwd
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

# neo-setup runs this file with ``python -I`` (only this directory on
# sys.path), so this directory and the release root are added explicitly.
_HERE = str(Path(__file__).resolve().parent)
_RELEASE = str(Path(__file__).resolve().parents[2])
for _p in (_HERE, _RELEASE):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import legacy_map as LM  # noqa: E402
from cron_port import _acting_as  # noqa: E402

# The old box's credentials folder is deployment data, not a constant: env
# NEO_CREDS_DIR / VULCAN_INTEGRATIONS_CREDS_DIR, else org setting
# paths_creds_dir in its state.db. ``discover_src_creds`` reads those.
CREDS_ENV_KEYS = ("NEO_CREDS_DIR", "VULCAN_INTEGRATIONS_CREDS_DIR")

# Keys install.sh owns for the packaged LAYOUT (names AFTER the legacy
# renames): an old value must never win over these, placeholder or not.
LAYOUT_KEYS = {
    "NEO_HOME", "NEO_DATA", "NEO_USER", "NEO_ENV_FILE", "NEO_PYTHON",
    "NEO_CREDS_DIR", "VULCAN_INTEGRATIONS_CREDS_DIR", "NEO_STATE_DB",
    "NEO_STORAGE_DB", "WORKSPACE_BASE", "NEO_SETUP_TOKEN_FILE", "NEO_WEB_ROOT",
    "NEO_SERVICE_HOME", "NEO_APPS_ROOT", "NEO_APP_SERVICE_ROOT",
    "ECHO_APP_SERVICE_ROOT", "NEO_JOBS_DIR", "NEO_TURN_USER_PREFIX",
    "NEO_TURN_GROUP",
}
# neo.env is also what root's updater and neo-setup start with, and the old box's
# files belonged to its service user: never take over a name that picks what code runs.
RUN_KEYS = re.compile(
    r"^(PATH|IFS|ENV|HOME|SHELL|TMPDIR|CDPATH|SHELLOPTS|GCONV_PATH|(PYTHON|PERL|RUBY|RUST).*"
    r"|CC|CXX|(C|CXX|CPP|LD|MAKE)FLAGS|TAR_OPTIONS|GLIBC_TUNABLES|(XDG|CARGO|SSL_CERT)_.*"
    r"|.*_PROXY|(REQUESTS|CURL)_CA_BUNDLE"
    r"|(LD|BASH|NODE|NPM|GIT|PIP|UV|DEBIAN|APT|DPKG|OPENSSL|PLAYWRIGHT|SYSTEMD|REAPER)_.*"
    r"|NEO_(ROOT|PREFIX|ETC|SETUP_BIN|SYSTEMD_DIR|VENV_PYTHON|OS_LANE_REQUEST|FEED_URL|SPA_URL"
    r"|(HEALTH|UPDATE|LOCAL_LOCK|PROGRESS|SMOKE|OS_SECURITY|REBOOT)_.*))$", re.I)
# What is taken over is on this list; any other name in a backup is left out and named.
# RUN_KEYS and LAYOUT_KEYS above still win over it. Names are those after the renames.
# Left out on purpose: what picks a program, a place or an account of the old server, and
# what only switches a protection of Neo's off.
ENV_ALLOWED = re.compile(
    r"^(?!.*_(BIN|CMD|COMMAND|EXEC|PYTHON|SHELL_PREFIX|ALLOW_ALL|FAILOPEN)$|VOICE_(DEV|TEST)_MODE$"
    # where a model's key and every prompt go: this server may keep a key of its own
    r"|(ANTHROPIC|OPENAI|CODEX|OPENROUTER|GEMINI|GROQ)_[A-Z0-9_]*(URL|BASE|HOST|ENDPOINT|HEADERS)$)"
    # the services Neo talks to
    r"((SLACK|TWILIO|DEEPGRAM|ELEVENLABS|VAPID|VOICE|PIPECAT|PSTN|SMS|IMESSAGE|TEAMS|TEXT|DM|EMAIL|SUPPORT"
    r"|TRIAGE|SPENDMON|RECALL|READAI|GOOGLE|GMAIL|MICROSOFT|MS_GRAPH|M365|GITHUB|NOTION|CLICKUP"
    r"|HUBSPOT|SALESFORCE|METABASE|STRIPE|ANTHROPIC|OPENAI|CODEX|OPENROUTER|GEMINI|GROQ"
    r"|APP_MENTION|REACTION|ORG_APPS|TOPIC_ROUTER|BROWSER_PANE|DB_LOCK_LOG|DIY|ICON_REF)_[A-Z0-9_]+"
    r"|CLAUDE_CODE_(OAUTH_TOKEN|AUTO_COMPACT_WINDOW|DISABLE_NONESSENTIAL_TRAFFIC|MAX_OUTPUT_TOKENS|FALLBACK)"
    # a key or an account of any other service
    r"|[A-Z][A-Z0-9_]*_(API_KEY|ACCESS_KEY|SECRET_KEY|PRIVATE_KEY|PUBLIC_KEY|KEY_ID|TOKEN|SECRET|PASSWORD"
    r"|PASSPHRASE|CLIENT_ID|ACCOUNT_ID|ACCOUNT_SID|TENANT_ID|WEBHOOK_URL|MODEL|EMAIL|EMAILS)"
    r"|ALLOWED_USER_IDS|ALLOWED_SLACK_USER_IDS|BRIDGE_DEFAULT_DRAFT|CLAUDE_TIMEOUT|FAST_BRAIN_MODEL|PORT|HOST"
    r"|PERSONAL_TOKENS|PHONE_VERIFY_CHANNEL|PRIMARY_USER|RUNNER_BACKEND|TEST_(ALERT|SLACK)_CHANNEL|TRUSTED_PROXY"
    r"|WS_SHARED_SECRET|TZ|LANG|LOG_LEVEL|APPROVAL_TIMEOUT_SEC"
    # Neo's own
    r"|VULCAN_(ALLOWED_(DOMAINS|EMAILS)|DISABLE_INBOX_POLL|ENV|HOME_SNAPSHOT_TIMEOUT|HOST|LOOP_SAMPLE_SECS"
    r"|MULTI_USER|OPS_ALERT_(BUSY_PCT|SLOW_N)|PORT|PUBLIC_URL(_ALIASES)?|SLOW_REQUEST_MS|THREAD_POOL"
    r"|WATCHDOG_STALL_SECS)"
    r"|(NEO|ECHO)_(ACCESS_RUN_GRANT_SECS|ADMIN_USER|AGENT_(CHECKIN_MAX_SILENT_SECS|PINGPONG_CAP|WAKE_[A-Z]+(_SECS)?|URL)"
    r"|APP(ROVAL_TTL_SEC|_DNS_PROBE|_HIDDEN_MEMO_SECS|_SERVICE_HEALTH_TIMEOUT|_UI_TOKEN_MAX_AGE)|BASE_URL"
    r"|BOOT_REFUSAL_(LIMIT|WINDOW_SECS)|BOTS_CLASSIFIER_LLM|CDP_PROBE_FAIL_SECS|CODE_ENGINES|ENGINE_TIMEOUT"
    r"|EXTERNAL_(MAX_STEPS|STREAM|TOOLS)|FAST_LANE_MAX_THREAD_MSGS|MAX_(TURNS|UPLOAD_BYTES)"
    r"|(MESSAGES_)?SEAT_COOLDOWN_SECS|MID_TURN_RESPONDER(_COOLDOWN_S|_TIMEOUT_S)?|MODEL_ROUTES(_TTL)?"
    r"|NOTIF_RECONCILE_TTL_SECS|OS_PATCH_(WATCH|PENDING_HOURS|REBOOT_HOURS|STALE_RUN_HOURS)|OWA_DEEPLINK_BASE"
    r"|PANE_PILOT_CHECK_TIMEOUT|RESTART_RECOVERY_[A-Z_]+|SDK_MAX_BUFFER_MB"
    r"|SESSION_(IDLE_TTL|MAX|MB|MEM_FLOOR_MB|RESUME_MAX_AGE|RESUME_MAX_ATTEMPTS|WORKER)|STEER_TAIL_SECS"
    r"|TTS_STREAM|UPLOAD_MIN_FREE_(GB|PCT)|WRAPUP_GRACE_SECS"
    r"|STORAGE_(BUDGET|START_PCT|TARGET_PCT|CLEAN_(OVER_BUDGET|JOBS|IDLE|FOR_UPLOADS)|UNUSED_DAYS(_BLIND)?"
    r"|RETRY_MINUTES|JOB_DELAY_MINUTES|IDLE_DAYS|KEEP_FREE|UPLOAD_WAIT_SECONDS|WARN_PCT)"
    r"|VM_[A-Z_]+_(SECS|CHECK|MAX_BYTES|WINDOWS|LIMIT|HOURS)|ALLOWED_ORIGINS|ANTHROPIC_NATIVE"
    r"|APPS_(BASE_DOMAIN|HOST_TEMPLATE)|APP_RUN_TIMEOUT|ASSISTANT_NAME|AUTORECORD|AUTO_COMPACT_WINDOW"
    r"|BOOT_WARM_CACHES|BOUNDED_READS|CDP_(OUT_HARD|OUT_SOFT|TRANSPORT)|CHECKPOINT|COMPACT_AT_PCT|CONTEXT_COMPACT"
    r"|DEPLOY_BRANCH(ES)?|DISK_LOW_(GB|PCT)|DM_CHANNEL|EGRESS_DOMAINS|EMAIL_(ADDRESSES|AUTH_REQUIRE_DMARC)"
    r"|EXTERNAL_CTX_CHARS|FEED_(HOST|INVITE_TTL_SECS|SHARING_WINDOW_SECS|TRUSTED_PROXIES)|GITHUB_REPO"
    r"|HEADER_BUDGET_BYTES|HOME_SNAPSHOT_MAX_AGE|KEPT_TAB_TTL_SECS|LEGACY_HOSTS|MAILBOX|MAX_UPLOAD_MB"
    r"|MODEL_PRICES_JSON|OAUTH_CLIENT_NAME|OWNER_USER_IDS?|PANE_(DOWNLOAD_MAX_MB|INTERNAL_HOSTS)"
    r"|PICKUP_PAUSE_AFTER|PINNED_DEVICE_WAIT_SECS|PNET_(APP_CAPS|ENDPOINTS|HOSTS|SCRATCH_MB)|POINTER_TTL_DAYS"
    r"|PORT|PRIMARY_USER|PRINCIPAL_(FAILOPEN|TELEMETRY)"
    r"|PROMOTE_([A-Z0-9_]+_(MAX|POLL|WAIT|TIMEOUT|TTL|DELAY|GRACE|RENEWALS|CAP)|GITHUB_CONTEXTS|CPUQUOTA|E2E|MU_E2E"
    r"|PARALLEL_SUITES|SUITES_ON|XDIST)"
    r"|PROTECTED_(DM_CHANNELS|EXTRA)|PUBLIC_(BASE|BASE_URL|ORIGIN)|QA_CHANNEL|QUICK_REACT|REQUESTER_DOMAINS"
    r"|RESOLVE_ASK_TTL_SECS|SCHEDULED_JOBS|SEAT_(ONLY|VALIDATE)|SESSION_DRAIN_SECS|SLACK_[A-Z0-9_]+|SMS_HOST"
    r"|SMTP_(FROM|URL)|STAGING_(SLACK_CHANNELS|URL)|STREAM_(CANARY_SECS|PREVIEW)|TOUR_TILE_CACHE_MB|TURN_ROUTING"
    r"|VAULT_(AUTO_TOTP|SAVE_PROMPT)|VPS_(URL|HTTP_URL|WS_URL)|WEB_(GRACEFUL_SECS|URL)"
    r"|WORK_STATE_MAX_PER_SECTION))$")
PLACEHOLDER = re.compile(r"(^$|example\.invalid)")
KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ENV_VALUE_LINES = 400      # a quoted value longer than this was never closed
MARKER = "restore-applied.json"
MAX_MEMBERS = 3_000_000     # a big old box has about a million files
MAX_HEADER = 1 << 20        # one name in an archive; tarfile reads it into memory
KEEP_FREE = 256 << 20       # what stays free on a disk this writes to, as for an update


class RestoreError(RuntimeError):
    pass



# ---------------------------------------------------------------- env files
def _quoted(first: str, rest: list[str]) -> Optional[tuple[str, int]]:
    """(value, further lines used) of a value that opens with a quote, read as
    systemd reads it; None when the quote is not closed or more text follows it."""
    q, body = first[0], "\n".join([first[1:], *rest])
    m = re.match(r"((?:[^\"\\]|\\.)*)\"" if q == '"' else r"([^']*)'", body, re.S)
    if not m:
        return None
    after = body[m.end():].split("\n", 1)[0].strip()
    if after and not after.startswith("#"):
        return None
    v = m.group(1)
    return (re.sub(r'\\(["\\$`])', r"\1", v) if q == '"' else v), v.count("\n")


# The last line of a key or token that was put there over several lines without
# quotes. Its "=" makes it look like a setting, and its name would be the secret.
KEY_TAIL = re.compile(r"[A-Za-z0-9+/]+==|(?=\S*[a-z])(?=\S*[A-Z])[A-Za-z0-9+/]{16,}=")


def _pem_lines(first: str, rest: list[str]) -> int:
    """How many further lines belong to a key block that `first` opens."""
    if "-----BEGIN" not in first or "-----END" in first:
        return 0
    return next((i for i, ln in enumerate(rest, 1) if "-----END" in ln), 0)


def parse_env(text: str, unclear: Optional[set] = None) -> dict[str, str]:
    """KEY=VALUE lines (``export`` allowed, quotes stripped), last wins, as for
    systemd and python-dotenv. A value in quotes may run over several lines.
    `unclear` gets the keys whose value the programs that read such a file do not
    agree on, or that goes on in a line that is no setting; they are not in the
    result, and no part of such a value is taken for a setting."""
    out: dict[str, str] = {}
    bad: set = set() if unclear is None else unclear
    lines, skip = text.split("\n"), 0       # as systemd and a shell: no other character ends a line
    last = ""                               # the setting on the line before
    plain = ""                              # and its value as written there
    for n, line in enumerate(lines):
        if skip:
            skip -= 1
            continue
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        if not line or line.startswith("#"):
            last = ""
            continue
        rest = lines[n + 1:n + 1 + ENV_VALUE_LINES]
        k, eq, v = line.partition("=")
        k = k.strip()
        # a short last line of a key reads "Zm9=": nothing after "=", and no name a setting has
        # (three letters, or a plain word as long as such a line, can be either: left out too)
        tail = (last and not v and re.fullmatch(r"[A-Za-z0-9+/_-]{16,}", plain)
                and (len(k) == 3 or not (
                    re.fullmatch(r"[A-Z][A-Z0-9]*(_[A-Z0-9]*)*|[a-z]+(_[a-z0-9]+)+", k)
                    or (len(k) % 4 != 3 and re.fullmatch(r"[a-z]+", k)))))
        if not eq or not KEY_RE.match(k) or tail or KEY_TAIL.fullmatch(line):
            skip = _pem_lines(line, rest)
            if last:
                out.pop(last, None)
                bad.add(last)
            continue
        v, last = v.strip(), k
        plain = v
        if v[:1] in ("'", '"'):
            got = _quoted(v, rest)
            v, skip = got or (None, _pem_lines(v, rest))
            last = k if got is None else ""
        elif "\\" in v or ("-----BEGIN" in v and "-----END" not in v):
            skip = _pem_lines(v, rest)
            v = None
        if v is None or re.search(r"\$\{[^}]*\}", v):    # python-dotenv puts another setting there
            out.pop(k, None)
            bad.add(k)
        else:
            bad.discard(k)
            out[k] = v
    return out


def env_text(v: str) -> Optional[str]:
    """`v` as neo.env can hold it so that systemd, the updater, neo-setup, the cron
    jobs and a shell all read the same; None when there is no such form."""
    if re.fullmatch(r"[A-Za-z0-9_./:@%+=,^-]*", v):
        return v
    if not v.replace("\t", " ").isprintable() or v != v.strip() or "\ufffd" in v:   # that one: was no UTF-8
        return None
    if v.endswith("\\") or re.search(r"\$\{[^}]*\}", v):     # python-dotenv reads those otherwise
        return None
    if "'" not in v and "\\\\" not in v:
        return f"'{v}'"
    if not re.search(r'["$`\\]', v) and v[0] != "'" != v[-1]:
        return f'"{v}"'
    return None


def parse_dropin(text: str, unclear: Optional[set] = None) -> dict[str, str]:
    """``Environment=K=V ["K2=V2"]`` lines from a systemd drop-in. `unclear` gets the
    keys whose value systemd would build from backslashes, inner quotes or a lone %."""
    out: dict[str, str] = {}
    bad: set = set() if unclear is None else unclear
    for line in text.replace("\\\n", " ").split("\n"):
        line = line.strip()
        if not line.startswith("Environment="):
            continue
        body = line[len("Environment="):]
        for m in re.finditer(r"""("[^"]*"|'[^']*')(?!\S)|\S+""", body):
            tok = m[0]
            if m[1]:
                tok = tok[1:-1]
            k, sep, v = tok.lstrip("\"'").partition("=")
            if not sep or not KEY_RE.match(k) or k in out or k in bad:
                continue
            if re.search(r"[\"'\\]", tok) or "%" in v.replace("%%", ""):
                bad.add(k)
            else:
                out[k] = v.replace("%%", "%")
    return out




# ---------------------------------------------------------------- layout
def _read_kv(p: Path) -> dict[str, str]:
    try:
        return parse_env(p.read_text(errors="replace"))
    except OSError:
        return {}


@dataclass
class Target:
    data: Path
    etc: Path
    code: Path
    creds: Path
    apps: Path
    svc_home: Path
    service_user: str
    state_db: Optional[Path] = None
    src_root: str = ""                 # the old repo root (discovered / given)
    src_home: Optional[str] = None     # the old service home, when found
    src_creds: Optional[str] = None    # the old credentials folder, once discovered

    def db_dest(self, name: str) -> Path:
        if name == "state.db" and self.state_db:
            return self.state_db
        return self.data / name

    def data_dest(self, key: str) -> Path:
        """A legacy_map destination key: "apps" is the apps root, the rest
        are NEO_DATA-relative."""
        return self.apps if key == "apps" else self.data / key

    @classmethod
    def resolve(cls, data=None, etc=None, code=None, creds=None, apps=None,
                service_user=None) -> "Target":
        """Read the packaged layout the way install.sh wrote it: the release's
        .neo-layout and neo.env (NEO_* keys). Nothing is guessed: a layout it
        cannot read is an error naming the flag to pass."""
        rec = _read_kv(Path(_RELEASE) / ".neo-layout")
        envf = os.environ.get("NEO_ENV_FILE") or rec.get("NEO_ENV_FILE")
        etc = etc or os.environ.get("NEO_ETC") or (str(Path(envf).parent) if envf else None)
        if not etc:
            raise RestoreError("cannot tell where neo.env lives: install Neo first, or pass --etc (install.sh's NEO_ETC)")
        etc = Path(os.path.abspath(etc))
        env = _read_kv(etc / "neo.env")
        data = data or env.get("NEO_DATA") or os.environ.get("NEO_DATA") or rec.get("NEO_DATA")
        if not data:
            raise RestoreError("cannot tell the data dir: pass --data (install.sh's NEO_DATA)")
        # full paths: they are written into the database, where no folder is "this" one
        data = Path(os.path.abspath(data))
        code = Path(os.path.abspath(code or env.get("NEO_HOME") or rec.get("NEO_HOME") or _RELEASE))
        creds = Path(os.path.abspath(creds or env.get("NEO_CREDS_DIR")
                                     or env.get("VULCAN_INTEGRATIONS_CREDS_DIR") or data / "credentials"))
        user = service_user or env.get("NEO_USER") or rec.get("NEO_USER") or "neo"
        home = env.get("NEO_SERVICE_HOME")
        if not home:
            try:
                home = pwd.getpwnam(user).pw_dir
            except KeyError:
                home = str(data / "home")      # install.sh: the service user's home
        apps = Path(os.path.abspath(apps or env.get("NEO_APPS_ROOT") or env.get("NEO_APP_SERVICE_ROOT")
                                    or data / "apps"))   # neo.core.paths.apps_root()
        return cls(data=data, etc=etc, code=code, creds=creds, apps=apps,
                   svc_home=Path(home), service_user=user,
                   state_db=Path(env.get("NEO_STATE_DB") or data / "state.db"))

    def prefix_map(self) -> list[tuple[str, str]]:
        """Old absolute prefix -> new, MOST SPECIFIC FIRST. Directory
        prefixes carry a trailing '/', so the old root never matches
        <old root>-selfmod and the old home never matches <old home>-apps."""
        d, r, c = str(self.data), self.src_root.rstrip("/"), str(self.code)
        m = [(f"{r}/{old}", f"{d}/{new}") for old, new in LM.REPO_TO_DATA]
        m += [(f"{r}/{old}", f"{c}/{new}") for old, new in LM.REPO_TO_CODE]
        generic = [(f"{r}/", f"{c}/")]
        if self.src_home:
            h = self.src_home.rstrip("/")
            m += [(f"{h}/{old}/", f"{self.data_dest(key)}/") for old, key in LM.HOME_DIRS]
            generic.append((f"{h}/", f"{self.svc_home}/"))
        # the old root and the old home: whichever nests in the other goes first
        m += sorted(generic, key=lambda p: -len(p[0]))
        if self.src_creds:  # most specific of the absolute prefixes it may sit under
            cr = self.src_creds.rstrip("/")
            m.insert(next((i for i, (o, _) in enumerate(m) if (cr + "/").startswith(o)), len(m)),
                     (f"{cr}/", f"{self.creds}/"))
        m = [(o, n) for o, n in m if o != n]   # same place on both boxes: nothing to do
        for old, new in m:
            for o2, _ in m:
                if o2 in new:
                    raise RestoreError(
                        f"target path {new} contains the source prefix {o2}; a second run "
                        "would rewrite it again. Pick a different layout.")
        return m

    def remap(self, value: str) -> str:
        for old, new in self.prefix_map():
            value = value.replace(old, new)
            if value == old.rstrip("/"):
                return new.rstrip("/")
        return value


@dataclass
class Source:
    """Where the old layout can be read, and what its paths were called.
    ``fs`` is the filesystem root the old absolute paths live under: the
    unpacked archive, or "/" for --from-legacy."""
    kind: str                  # "archive" | "legacy"
    origin: Path               # the archive file, or the old repo root
    fs: Path
    root: str                  # the old repo root, absolute, as the old box spelled it
    home: Optional[str] = None
    sha: str = ""

    def at(self, abs_path: str) -> Path:
        return self.fs / abs_path.lstrip("/")

    def real(self, p: Path) -> Optional[Path]:
        """Where p is if it is a file of the old box, else None. A link may lead to a file
        of THIS server, which root would read and hand to the service user. The old checkout
        on this disk may keep a folder elsewhere through a link, but only one of the link
        owner's own. How to reach the checkout and the home is the admin's word."""
        if self.kind == "archive":
            return p if _inside(p, self.fs) else None
        try:
            owners, real = self.way(p)
            return real if not owners or owners == {os.lstat(real).st_uid} else None
        except (OSError, RuntimeError):
            return None

    def way(self, p: Path) -> tuple[set[int], Path]:
        tops = [self.at(t) for t in (self.root, self.home) if t]
        top = max((t for t in tops if t == p or t in p.parents), key=lambda t: len(t.parts), default=None)
        return _follow(top.resolve() if top else Path("/"), p.relative_to(top or "/"))

    def holds(self, p: Path) -> bool:
        return self.real(p) is not None

    def opened(self, p: Path):
        """p, which real() gave, open under a name that stays this file. On a live disk no
        link is followed on the way: one there now was not there when the plan was made."""
        return _opened(p, links=self.kind == "archive")

    @property
    def repo(self) -> Path:
        return self.at(self.root)

    @property
    def home_dir(self) -> Optional[Path]:
        return self.at(self.home) if self.home else None

    @property
    def sysd(self) -> Path:
        return self.fs / "etc" / "systemd" / "system"

    def show(self, p: Path) -> str:
        """An archive member name, or the absolute path on this disk."""
        return str(Path(p).relative_to(self.fs)) if self.kind == "archive" else str(p)

    def show_abs(self, p: Path) -> str:
        return "/" + self.show(p) if self.kind == "archive" else str(p)


# ---------------------------------------------------------------- archive
def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb", opener=lambda n, fl: os.open(n, fl | os.O_NONBLOCK)) as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):   # a pipe would wait for ever
            raise OSError(f"{p} is not a plain file")
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# A consistent ``sqlite3 .backup`` copy the backup made of a DB, named by the
# DB's absolute path with every "/" as "_": <any dir>/db/_x_y_state.db.snapshot
SNAPSHOT_RE = re.compile(r"^(?:[^/]+/)*db/[^/]+\.snapshot$")
DB_FILE_RE = re.compile(r"\.(db|sqlite3?)(\.snapshot)?$")
SKIP_IN_CHECKOUT = re.compile(r"/(\.venv|node_modules|\.git)(/|$)")


def snapshot_name(db_path: str) -> str:
    """The member basename a backup gives the snapshot of ``db_path``."""
    return db_path.replace("/", "_") + ".snapshot"


class _Member(tarfile.TarInfo):
    """A name or header record in a crafted archive can claim to be gigabytes long,
    and tarfile reads it into memory whole."""

    def _capped(self, read, tar):
        if self.size > MAX_HEADER:
            raise RestoreError("the archive holds a name that is far too long; it is damaged or crafted")
        return read(tar)

    def _proc_gnulong(self, tar):
        return self._capped(super()._proc_gnulong, tar)

    def _proc_pax(self, tar):
        return self._capped(super()._proc_pax, tar)


@contextlib.contextmanager
def _open_archive(archive: Path):
    with tarfile.open(archive, "r:*", tarinfo=_Member) as t:
        for n, _ in enumerate(t, 1):
            if n > MAX_MEMBERS:
                raise RestoreError(f"the archive holds more than {MAX_MEMBERS} files; unpack it yourself "
                                   "and use --from-legacy if that is right")
        yield t


def _need_room(folder: Path, size: int, files: int = 0) -> None:
    """Refuse before the disk with `folder` is full: Neo and the server need some of it."""
    v = os.statvfs(folder)
    free = v.f_bavail * v.f_frsize
    if size + KEEP_FREE > free:
        raise RestoreError(f"not enough room on the disk of {folder}: this needs {(size + KEEP_FREE) >> 20} MB "
                           f"and {free >> 20} MB are free")
    if files and v.f_files and files > v.f_favail:
        raise RestoreError(f"not enough room on the disk of {folder}: this makes {files} files and {v.f_favail} more fit")


def _nearest(p: Path) -> Path:
    while not p.exists():
        p = p.parent
    return p


def _need_rooms(needs) -> None:
    """The same for (folder, bytes) of many files: a folder can be on a disk of its own."""
    disk, by = {}, {}
    for folder, size in needs:
        if folder not in disk:
            p = _nearest(folder)
            disk[folder] = by.setdefault(os.stat(p).st_dev, [p, 0, 0])
        disk[folder][1] += size
        disk[folder][2] += 1
    for p, size, files in by.values():
        _need_room(p, size, files)


def _member_name(m: tarfile.TarInfo) -> str:
    parts = [x for x in m.name.split("/") if x not in ("", ".")]
    if ".." in parts:
        raise RestoreError(f"archive member escapes the tree: {m.name}")
    return "/".join(parts)   # one spelling for one place: a//b and a/./b are a/b


def _pick(cands: dict[str, int], hint: Optional[str], what: str, flag: str) -> Optional[str]:
    """One discovered prefix: the hint, else the only candidate. Several and
    no way to choose is an error."""
    if hint:
        return hint.strip("/")
    if not cands:
        return None
    if len(cands) == 1:
        return next(iter(cands))
    raise RestoreError(f"the archive holds more than one {what}: "
                       + ", ".join("/" + c for c in sorted(cands)) + f"; pick one with {flag}")


def discover(names: list[str], root_hint: Optional[str] = None,
             home_hint: Optional[str] = None) -> tuple[str, Optional[str]]:
    """(old repo root, old service home) as absolute paths, read off the
    archive's member names: the root is the directory holding the old Slack
    bot folder, the home the one holding app records or jobs."""
    roots: dict[str, int] = {}
    marker = f"/{LM.CHECKOUT_MARKER}/"
    for n in names:
        i = ("/" + n).find(marker)
        if i > 0:
            roots[n[:i - 1]] = roots.get(n[:i - 1], 0) + 1
    root = _pick(roots, root_hint, "old checkout", "--old-root")
    if root is None:
        raise RestoreError(
            f"no old checkout in the archive (no <dir>/{LM.CHECKOUT_MARKER}/): this is not "
            "a source-checkout backup (a backup of an installed Neo cannot be put back with this tool)")
    homes: dict[str, int] = {}
    for n in names:
        for mk in LM.HOME_MARKERS:
            i = ("/" + n).find(f"/{mk}/")
            if i > 0 and n[:i - 1] != root and not n.startswith(root + "/"):
                homes[n[:i - 1]] = homes.get(n[:i - 1], 0) + 1
    # No app records or jobs in the archive: nothing says where the old home was
    # (main() says so, since database rows may still name it).
    home = _pick(homes, home_hint, "old service home", "--old-home")
    return "/" + root, "/" + home if home else None


def archive_names(archive: Path) -> list[str]:
    with _open_archive(archive) as t:
        return [_member_name(m) for m in t.getmembers()]


def wanted_for(root: str, home: Optional[str]) -> tuple[str, ...]:
    w = [root.lstrip("/") + "/", "etc/systemd/system/"]
    if home:
        w += [f"{home.lstrip('/')}/{d}/" for d, _ in LM.HOME_DIRS]
    return tuple(w)


def _follow(top: Path, rel: Path) -> tuple[set[int], Path]:
    """(who put the links there on the way from top, which has none, to top/rel; where that
    is), each link followed one step at a time. A link of root's counts as the owner's of
    the folder holding it, who can move it; it counts for nobody where all is root's. Who
    could move top itself does not count: the admin named it."""
    cur, owners, todo, steps = top, set(), list(rel.parts), 0
    while todo:
        part = todo.pop(0)
        if part == "/":
            cur = Path("/")
        elif part == "..":
            cur = cur.parent
        else:
            st = os.lstat(cur / part)
            if not stat.S_ISLNK(st.st_mode):
                cur = cur / part
                continue
            steps += 1
            if steps > 40:
                raise OSError(f"too many links on the way to {cur / part}")
            if st.st_uid:
                owners.add(st.st_uid)
            else:
                for d in (cur, *cur.parents):
                    held = os.lstat(d)
                    if held.st_uid:
                        owners.add(held.st_uid)
                    elif held.st_mode & (0o022 if held.st_gid else 0o002) \
                            and not held.st_mode & stat.S_ISVTX:
                        owners.add(-1)   # anyone's: no file has this owner
                    if d == top:
                        break
            todo = [*Path(os.readlink(cur / part)).parts, *todo]
    return owners, cur


@contextlib.contextmanager
def _opened(p: Path, links: bool = True):
    """A name for the plain file p that stays this very file, whatever is moved meanwhile."""
    d = None
    try:
        if links:
            fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
        else:
            d = os.open("/", os.O_PATH | os.O_DIRECTORY)
            for part in p.parts[1:-1]:
                up, d = d, os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=d)
                os.close(up)
            fd = os.open(p.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=d)
    except OSError as e:
        raise OSError(e.errno, e.strerror, str(p)) from None
    finally:
        if d is not None:
            os.close(d)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{p} is not a plain file")
        yield Path(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)


def _inside(p: Path, top: Path) -> bool:
    try:
        p, top = p.resolve(), top.resolve()
    except (OSError, RuntimeError):   # links that lead to each other
        return False
    if p != top and top not in p.parents:
        return False
    # resolve() gives up without a word on a loop or a very long path; a link it left
    # in its answer could still lead anywhere.
    while p != top:
        try:
            if stat.S_ISLNK(os.lstat(p).st_mode):
                return False
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            return False
        p = p.parent
    return True


def check_whole(archive: Path) -> None:
    """Refuse an archive that ends too early. tarfile takes a header it cannot read for the
    end, so all that follows would be left out without a word."""
    n = 0
    try:
        with tarfile.open(archive, "r:*") as t:
            for n, _ in enumerate(t, 1):
                pass
            t.fileobj.seek(t.offset)
            good = t.fileobj.read(tarfile.BLOCKSIZE) == bytes(tarfile.BLOCKSIZE)   # tar's end mark
            while good and (chunk := t.fileobj.read(1 << 20)):   # to the end: gzip's checksum is there
                good = not chunk.strip(b"\0")
        why = "" if good else "what follows cannot be read"
    except (tarfile.TarError, EOFError, OSError, zlib.error, lzma.LZMAError) as e:
        why = str(e) or type(e).__name__
    if why:
        raise RestoreError(f"the archive is damaged or was cut off after {n} file(s): {why}. "
                           "Nothing was changed; use another backup")


def extract(archive: Path, dest: Path, wanted: tuple, *, root: Optional[str] = None,
            snapshots: bool = True, skipped_dbs: Optional[list] = None) -> None:
    """Extract only the members a restore needs, refusing anything that
    escapes ``dest`` (absolute, .., device files, links leaving the tree).
    DB snapshots (SNAPSHOT_RE) are kept when ``snapshots``; every other
    DB-looking file left behind is appended to ``skipped_dbs`` so the plan can
    name it."""
    tree = root.lstrip("/") + "/" if root else None
    with _open_archive(archive) as t:
        keep = []
        for m in t.getmembers():
            # Every entry, kept or not: a second name is looked up by its target's name.
            m.name = name = _member_name(m)
            if m.islnk():
                m.linkname = m.linkname.lstrip("/")
            snap = snapshots and m.isfile() and bool(SNAPSHOT_RE.match(name))
            if not snap and not (name + "/").startswith(wanted) and not name.startswith(wanted):
                if skipped_dbs is not None and m.isfile() and DB_FILE_RE.search(name):
                    skipped_dbs.append(name)
                continue
            if name.startswith("etc/systemd/system/") and not LM.DROPIN_RE.match(name):
                continue
            # venvs/node_modules/.git inside the checkout: code comes from the release
            # (not those of a workspace or an app: they are the owner's)
            if tree and name.startswith(tree) and SKIP_IN_CHECKOUT.search(name) \
                    and not name.startswith(tuple(f"{tree}{old}/" for old, _, _ in LM.REPO_DIRS)):
                continue
            if m.isdev() or m.isfifo():
                continue
            keep.append(m)
        kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        # symlinks with absolute targets are legitimate here (they point into
        # the old root); the 'data' filter refuses them, so those are
        # recreated by hand and remapped later.
        links = [m for m in keep if m.issym()]
        files = [m for m in keep if not m.issym() and not m.islnk()]
        # The credentials are unpacked second, into a tree that has its links already.
        for d in {(dest / m.name).parent for m in files}:
            if not _inside(d, dest):
                raise RestoreError(f"the backup has a file inside a linked folder: {d.relative_to(dest)}")
        for m in files:
            if (dest / m.name).is_symlink() and not _inside(dest / m.name, dest):
                raise RestoreError(f"the backup has both a file and a link for {m.name}")
        sizes = {m.name: m.size for m in t.getmembers() if m.isfile()}
        _need_room(dest, sum(-(-(m.size if m.isfile() else sizes.get(os.path.normpath(m.linkname), 0))
                               // 4096) * 4096 for m in keep), len(keep))

        def with_room(members):     # others write to this disk too
            for m in members:
                _need_room(dest, m.size)
                yield m
        t.extractall(dest, members=with_room(files), **kw)
        # A second name for a file (git and uv make them): its own copy of what
        # the archive holds. Before the links, so no folder here leads away.
        # tarfile's own lookup would follow a link too, and copy what that
        # points at (a key, say) into a plain file: a second name of a link is
        # that link again. As tar writes them, the first name comes first.
        first: dict[str, tarfile.TarInfo] = {}
        copies = []
        kept = {id(m) for m in keep}
        for m in t.getmembers():
            name = _member_name(m)
            end = first.get(os.path.normpath(m.linkname).lstrip("/")) if m.islnk() else m
            if end is None:
                first.pop(name, None)
            else:
                first[name] = end
            if not m.islnk() or id(m) not in kept:
                continue
            if end is not None and end.issym():
                again = copy.copy(m)
                again.type, again.linkname = tarfile.SYMTYPE, end.linkname
                links.append(again)
            elif end is not None and end.isfile():
                copies.append((end, m))
            else:
                print(f"NOTE: {_shown(m.name)} is a second name for a file the backup does not hold; "
                      "left out", file=sys.stderr)
        # In the order of the originals, so a big archive is read through once.
        for end, m in sorted(copies, key=lambda c: c[0].offset):
            p = dest / m.name
            if not _inside(p, dest):
                raise RestoreError(f"the backup has a file outside its own tree: {m.name}")
            _need_room(dest, end.size)
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                with t.extractfile(end) as body, open(p, "wb") as f:
                    shutil.copyfileobj(body, f)
                os.chmod(p, (m.mode | 0o600) & 0o755)
                os.utime(p, (m.mtime, m.mtime))
            except OSError as e:
                raise RestoreError(f"could not unpack {m.name}: {e.strerror or e}") from e
        # tarfile's 'data' filter drops what a folder's own rights were, and a folder
        # can be all that keeps the files in it private: _make_folders reads them here.
        for m in keep:
            p = dest / m.name
            if m.isdir() and p.is_dir() and not p.is_symlink() and _inside(p, dest):
                os.chmod(p, (m.mode & 0o755) | 0o700)
        for m in links:
            p = dest / m.name
            if not _inside(p.parent, dest):
                raise RestoreError(f"the backup has a link inside a linked folder: {m.name}")
            p.parent.mkdir(parents=True, exist_ok=True)
            if not p.exists() and not p.is_symlink():
                os.symlink(m.linkname, p)


# ---------------------------------------------------------------- plan
@dataclass
class Plan:
    source: Source
    target: Target
    file_moves: list = field(default_factory=list)      # (src_dir, dst_dir, new, same, differ)
    file_ops: list = field(default_factory=list)        # (action, src, dst)
    rewrites: set = field(default_factory=set)          # dst paths whose text is remapped
    symlinks: list = field(default_factory=list)        # (path, old_target, new_target)
    link_from: dict = field(default_factory=dict)       # path -> the link in the source
    dbs: list = field(default_factory=list)             # dict per DB
    env_add: list = field(default_factory=list)         # key names
    env_fill: list = field(default_factory=list)
    env_kept: list = field(default_factory=list)
    env_conflicts: list = field(default_factory=list)
    env_renamed: list = field(default_factory=list)     # "OLD->NEW"
    env_secret_values: set = field(default_factory=set)  # for the redaction self-check only
    blocked: list = field(default_factory=list)         # why --apply cannot start
    notes: list = field(default_factory=list)
    already: bool = False
    started: bool = False       # something on this server was changed
    state_db_found: bool = True

    @property
    def archive(self) -> Path:
        return self.source.origin

    @property
    def archive_sha(self) -> str:
        return self.source.sha

    def changes(self) -> int:
        return (sum(1 for a, _, _ in self.file_ops if a != "same") + len(self.symlinks)
                + sum(1 for d in self.dbs if d["action"] != "skip")
                + len(self.env_add) + len(self.env_fill))


def find_checkout(src: Source) -> Path:
    p = src.repo
    if not (p / LM.CHECKOUT_MARKER).is_dir():
        raise RestoreError(
            f"no {src.root}/{LM.CHECKOUT_MARKER}: this is not an old source checkout "
            "(a backup of an installed Neo cannot be put back with this tool)")
    return p


# ---------------------------------------------------------------- databases
def text_columns(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Every (table, column) that could hold text. Virtual tables (FTS) are
    skipped: their content follows the base table through its triggers, and
    writing an FTS shadow table directly corrupts the index."""
    out = []
    virtual = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND sql LIKE 'CREATE VIRTUAL TABLE%'")}
    shadow_sfx = ("_content", "_segments", "_segdir", "_docsize", "_stat", "_data",
                  "_idx", "_config")
    for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                             "AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        if t in virtual or any(t == v + s for v in virtual for s in shadow_sfx):
            continue
        for row in conn.execute(f'PRAGMA table_info("{t}")'):
            col, typ = row[1], (row[2] or "").upper()
            if any(x in typ for x in ("INT", "REAL", "FLOA", "DOUB", "BLOB")) and "CHAR" not in typ:
                continue  # numeric/blob affinity: a path can't live there as text
            out.append((t, col))
    return out


def _rewrite_sql(t: str, c: str, pm: list[tuple[str, str]]):
    expr, params = f'"{c}"', []
    for old, new in pm:
        expr = f"replace({expr}, ?, ?)"
        params += [old, new]
    exact = [(o.rstrip("/"), n.rstrip("/")) for o, n in pm if o.endswith("/")]
    case = " ".join("WHEN ? THEN ?" for _ in exact)
    cparams = [x for pair in exact for x in pair]
    where = " OR ".join(f'instr("{c}", ?) > 0' for _ in pm) + " OR " + \
        " OR ".join(f'"{c}" = ?' for _ in exact)
    wparams = [o for o, _ in pm] + [o for o, _ in exact]
    sql = (f'UPDATE "{t}" SET "{c}" = CASE "{c}" {case} ELSE {expr} END '
           f"WHERE typeof(\"{c}\") = 'text' AND ({where})")
    return sql, cparams + params + wparams, where, wparams


def _side_files(db: Path) -> bool:
    """Whether the database has any. One that is not a file (a pipe) would make SQLite,
    and root with it, wait for ever."""
    real, found = os.path.realpath(db), False
    for sfx in ("-wal", "-shm", "-journal"):
        try:
            mode = os.lstat(real + sfx).st_mode
        except OSError:
            continue
        if not stat.S_ISREG(mode):
            raise RestoreError(f"{real}{sfx} is not a file; move it away and run this again")
        found = True
    return found


def _ask_db(db: Path, ask: Callable):
    """ask(connection), read-only. Neo may have this database open right now, so no side
    file is deleted (rows can be only in the -wal), and none is made where there is none:
    then all rows are in the file itself."""
    real = os.path.realpath(db)
    ways = ["mode=ro"]
    if not _side_files(db):
        ways.insert(0, "immutable=1")   # reads without locks: a write meanwhile can confuse it
    while True:
        conn = sqlite3.connect(f"file:{quote(real)}?{ways[0]}", uri=True)
        try:
            return ask(conn)
        except sqlite3.DatabaseError as e:
            if len(ways) == 1:
                _refuse_read_only(db, e)
                raise
            ways.pop(0)
        finally:
            conn.close()


def _refuse_read_only(db: Path, e: Exception) -> None:
    """Say what to do where SQLite only says "unable to open database file"."""
    if isinstance(e, sqlite3.OperationalError) and _side_files(db) and os.statvfs(db).f_flag & os.ST_RDONLY:
        raise RestoreError(f"{db} cannot be opened: it has side files and its disk is read-only. "
                           "Copy its folder to a disk that can be written and use that copy") from e


def _check_pages(conn: sqlite3.Connection, name: str) -> None:
    """Refuse a damaged database: a copy keeps the damage, and Neo would run on it. A row
    that breaks a rule of its own table (added later, say) is no damage."""
    try:
        found = [said for (said,) in conn.execute("PRAGMA integrity_check(100000)")]
    except sqlite3.OperationalError:    # in use, no space: not damage
        raise
    except sqlite3.DatabaseError as e:  # too damaged for the check to finish
        found = [str(e)]
    for said in found:
        if said != "ok" and not re.match(r"[A-Z]+ value in |CHECK constraint failed", said):
            raise sqlite3.DatabaseError(f"{name} is damaged: {said.splitlines()[-1][:200]}. Use another "
                                        "backup, or repair it with sqlite3's .recover")


def db_path_counts(db: Path, pm) -> dict[str, int]:
    """{table.column: rows holding an old path}. Read-only."""
    def ask(conn):
        _check_pages(conn, db.name)
        out = {}
        for t, c in text_columns(conn):
            _, _, where, wp = _rewrite_sql(t, c, pm)
            n = conn.execute(f"SELECT COUNT(*) FROM \"{t}\" WHERE typeof(\"{c}\") = 'text' "
                             f"AND ({where})", wp).fetchone()[0]
            if n:
                out[f"{t}.{c}"] = n
        return out
    return _ask_db(db, ask)


def db_rewrite(db: Path, pm) -> dict[str, int]:
    conn = sqlite3.connect(str(db))
    try:
        # A trigger in a crafted database runs here and could fill the disk.
        pages, size = (conn.execute(f"PRAGMA {p}").fetchone()[0] for p in ("page_count", "page_size"))
        conn.execute(f"PRAGMA max_page_count={pages * 4 + (64 << 20) // size}")
        out = {}
        with conn:
            for t, c in text_columns(conn):
                sql, params, _, _ = _rewrite_sql(t, c, pm)
                n = conn.execute(sql, params).rowcount
                if n:
                    out[f"{t}.{c}"] = n
        return out
    finally:
        conn.close()


def _sqlite_copy(src: Path, dst: Path, held: Optional[Path] = None) -> None:
    """Consistent copy (folds a -wal next to src) via the backup API. SQLite can only be
    given a name; `held` is the file that name must lead to, open. Side files SQLite makes
    beside src stay: it gives them src's owner, and a Neo may use them already."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    tmp.unlink(missing_ok=True)   # a dangling link too: sqlite would create its target
    # On a disk that cannot be written SQLite cannot make the side files it wants, and
    # nobody can write the database meanwhile either.
    fixed = not _side_files(src) and os.statvfs(src).f_flag & os.ST_RDONLY
    s = sqlite3.connect(f"file:{quote(str(src))}?{'immutable=1' if fixed else 'mode=ro'}", uri=True)
    d = sqlite3.connect(str(tmp))
    try:
        try:
            s.execute("PRAGMA schema_version").fetchone()
        except sqlite3.OperationalError as e:
            _refuse_read_only(src, e)
            raise
        if held and not _open_twice(held):
            raise RestoreError(f"{src} was replaced while it was read; nothing was taken from it")
        s.backup(d)
    finally:
        d.close()
        s.close()
    os.replace(tmp, dst)


def _open_twice(held: Path) -> bool:
    """Whether this process has the file open by another descriptor too."""
    want, n = held.stat(), 0
    for fd in os.listdir("/proc/self/fd"):
        try:
            n += os.path.samestat(os.fstat(int(fd)), want)
        except OSError:
            pass   # the listing's own
    return n > 1


def _walk_files(src: Path):
    for dp, dns, fns in os.walk(src, followlinks=False):
        for n in dns:
            p = Path(dp) / n
            if p.is_symlink():
                yield p
        for n in fns:
            yield Path(dp) / n


def _walk_all(src: Path):
    """src, every folder under it, and what _walk_files gives (links not followed)."""
    for dp, _, _ in os.walk(src, followlinks=False):
        yield Path(dp)
    yield from _walk_files(src)


def _same(a: Path, b: Path) -> bool:
    if a.is_symlink() or b.is_symlink():
        return a.is_symlink() and b.is_symlink() and os.readlink(a) == os.readlink(b)
    if a.is_dir() or b.is_dir():
        return a.is_dir() and b.is_dir()
    try:
        sa, sb = a.stat(), b.stat()
    except OSError:
        return False
    if not stat.S_ISREG(sb.st_mode):   # reading a pipe would wait for ever
        return False
    if sa.st_size != sb.st_size:
        return False
    # rsync's quick check: same size AND same mtime is the same file. Every
    # copy this tool (copy2) or a pre-seed (rsync -a) makes keeps the mtime, so
    # re-syncing a large workspace tree no longer reads both sides in full
    # (282G of sha256 is slower than just copying it).
    if sa.st_mtime_ns == sb.st_mtime_ns:
        return True
    return sha256_file(a) == sha256_file(b)


def _plain(p: Path) -> bool:
    """A file, not a link to one."""
    try:
        return stat.S_ISREG(os.lstat(p).st_mode)
    except OSError:
        return False


def _db_sha(db: Path) -> str:
    """What a database holds now, its unfolded -wal included: rows of a Neo that was
    killed can be only there. SQLite keeps the -wal beside the real file."""
    wal = Path(os.path.realpath(db) + "-wal")
    return sha256_file(db) + (":" + sha256_file(wal) if _plain(wal) and wal.stat().st_size else "")


def _db_now(db: Path, user: str) -> Optional[str]:
    """What a database of Neo's holds now, read as that user: anybody can read the record
    it goes into, and a link there may lead to a file of root's. None if it cannot be read."""
    with _acting_as(user), contextlib.suppress(OSError):
        return _db_sha(db)
    return None


def _uid(p: Path) -> Optional[int]:
    try:
        return os.lstat(p).st_uid
    except OSError:
        return None


def _owner_uid(user: str) -> Optional[tuple[int, int]]:
    try:
        pw = pwd.getpwnam(user)
        return pw.pw_uid, pw.pw_gid
    except KeyError:
        return None


def _snapshots(src: Source) -> list[Path]:
    if src.kind != "archive":
        return []
    tree = src.root.lstrip("/") + "/"   # a file in the checkout is just a file
    return sorted(p for p in src.fs.rglob("*.snapshot")
                  if p.is_file() and src.holds(p) and SNAPSHOT_RE.match(str(p.relative_to(src.fs)))
                  and not str(p.relative_to(src.fs)).startswith(tree))


def _db_sources(src: Source) -> dict[str, Path]:
    """{name in NEO_DATA: file to restore it from}. A backup's own
    ``db/*.snapshot`` of the checkout's DB wins over the raw file in the tree
    (the snapshot is a consistent sqlite backup; a tarred live DB may not be)."""
    snaps = {p.name: p for p in _snapshots(src)}
    co = src.repo
    out: dict[str, Path] = {}
    for name, rel in LM.DB_SOURCES:
        snap = snaps.get(snapshot_name(f"{src.root}/{rel}"))
        if snap is not None and snap.stat().st_size:
            out.setdefault(name, snap)
    for name, rel in LM.DB_SOURCES:
        cand = co / rel
        if cand.is_file() and src.holds(cand) and cand.stat().st_size:
            out.setdefault(name, cand)
    return out


def _env_files(src: Source) -> list[Path]:
    files = [find_checkout(src) / rel for rel in LM.ENV_FILES]
    if src.sysd.is_dir():
        try:
            files += sorted(p for p in src.sysd.glob("*.service.d/*.conf")
                            if LM.DROPIN_RE.match(str(p.relative_to(src.fs))))
        except OSError:
            pass
    return files


def backup_env(src: Source, origin: Optional[dict] = None,
               unclear: Optional[set] = None) -> tuple[dict, list, list]:
    """(env, conflicts, renamed): KEY=VALUE from the old .env files, then its
    unit drop-ins, keys renamed per legacy_map. The FIRST file to set a key
    wins; a later, different value is a conflict (key + both files, never
    values). `origin` gets the file each key is from, `unclear` the keys parse_env could
    not read for certain. Values are secrets: never printed."""
    env: dict[str, str] = {}
    origin = {} if origin is None else origin
    unclear = set() if unclear is None else unclear
    conflicts, renamed = [], []
    for p in _env_files(src):
        try:
            real = src.real(p) if p.is_file() else None
            if real is None:
                continue
            with src.opened(real) as f:
                text = f.read_text(errors="replace")
        except OSError:
            continue
        bad: set = set()
        kv = parse_dropin(text, bad) if p.suffix == ".conf" else parse_env(text, bad)
        unclear |= {nk for nk in map(LM.rename_env_key, bad) if nk not in env}
        for k, v in kv.items():
            nk = LM.rename_env_key(k)
            if nk in unclear:
                continue
            v = LM.rename_env_value(nk, v)
            if nk != k and f"{k}->{nk}" not in renamed:
                renamed.append(f"{k}->{nk}")
            if nk not in env:
                env[nk], origin[nk] = v, p
            elif env[nk] != v:
                conflicts.append((nk, src.show_abs(origin[nk]), src.show_abs(p)))
    return env, conflicts, renamed


def discover_src_creds(src: Source, explicit: Optional[str] = None) -> Optional[str]:
    """The old box's credentials folder: --source-creds, else what
    creds_dir_source() would have said there (env, then org_kv)."""
    origin: dict = {}
    env = backup_env(src, origin)[0]
    key = next((k for k in CREDS_ENV_KEYS if env.get(k)), None)
    db = _db_sources(src).get("state.db")
    v = explicit or env.get(key or "")
    if not v and db is not None:
        try:
            row = _ask_db(db, lambda c: c.execute(
                "SELECT value FROM org_kv WHERE key='paths_creds_dir'").fetchone())
        except sqlite3.Error:
            row = None
        if row and row[0]:
            try:
                v = json.loads(row[0])
            except ValueError:
                v = row[0]
    if not v:
        return None
    v = os.path.normpath(str(v).strip())
    if not v.startswith("/") or v == "/" or ".." in Path(v).parts:
        raise RestoreError(f"the old credentials folder {v!r} is not a usable absolute path")
    if src.kind != "archive" and src.at(v).is_dir():
        # The old service user can have written the name, and put a link where the admin
        # named a folder: neither may send root to a folder of another's.
        by, real = src.way(src.at(v))
        uid = os.lstat(real).st_uid
        wrote = os.stat(origin[key] if key else db).st_uid if not explicit else 0
        if by - {uid} or (wrote and uid not in {wrote, db.stat().st_uid if db else wrote}):
            raise RestoreError(
                f"the old credentials folder {v} " + (f"leads to {real}, which" if str(real) != v else "")
                + f" belongs to another user ({_user_name(uid)}), so a plan to copy it needs your word. "
                f"Look at it first; if it is right, add --source-creds {real}")
    return v


def _user_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _is_workspace_text(rel: Path) -> bool:
    """<workspace>/CLAUDE.md, <workspace>/.claude/settings.json, ..."""
    return len(rel.parts) >= 2 and "/".join(rel.parts[1:]) in LM.WORKSPACE_TEXT_FILES


def _held(source: Source, src_dir: Path) -> Path:
    real = source.real(src_dir)
    if real is None:
        raise RestoreError(f"{source.show_abs(src_dir)} is a link "
                           + ("in the backup that leads out of it"
                              if source.kind == "archive" else "to a folder its owner does not own")
                           + "; nothing on this server may be copied through it")
    return real


def check_legacy(root: str, home: Optional[str], creds: Optional[str],
                 data: str, prefix: str, user: str) -> None:
    """What a restore from this old checkout would refuse, as far as it can be told now.
    The cutover asks before it stops the old services. Changes nothing."""
    src = Source(kind="legacy", origin=Path(root), fs=Path("/"), root=os.path.abspath(root),
                 home=home and os.path.abspath(home),
                 sha=hashlib.sha256(f"legacy:{os.path.abspath(root)}".encode()).hexdigest())   # as main has it
    d = Path(data)
    t = Target(data=d, etc=Path("/etc/neo"), code=Path(prefix) / "current", creds=d / "credentials",  # install-path-ok: install.sh's layout
               apps=d / "apps", svc_home=d / "home", service_user=user, state_db=d / "state.db",
               src_root=src.root, src_home=src.home)
    find_checkout(src)
    t.src_creds = discover_src_creds(src, creds)
    plan = Plan(source=src, target=t)
    _plan_files(plan)
    if "state.db" not in _db_sources(src):
        raise RestoreError(f"{src.root} has no state.db that may be read: "
                           "it is not there, it is empty, or it is a link to a file of another user")
    pm = t.prefix_map()
    for db in _db_sources(src).values():
        try:
            db_path_counts(db, pm)
        except sqlite3.Error as e:
            if not re.search("locked|busy", str(e)):   # the old Neo is writing: it can be read later
                raise RestoreError(f"{src.show_abs(db)} cannot be read: {e}")
    if (d / MARKER).is_symlink():
        raise RestoreError(f"{d / MARKER} is a link: remove it first")
    if (d / "voice").is_symlink() and "voice/state.db" in (_read_marker(t) or {}).get("dbs", {}):
        raise RestoreError(f"{d / 'voice'} is a link: remove it first")
    for name in _db_sources(src):
        db = t.db_dest(name)
        if db.exists() and not db.is_file():
            raise RestoreError(f"{db} is not a file; move it away and run this again")
        _side_files(db)
    refuse_links(plan, d / "snapshots" / f"restore-{src.sha[:12]}")   # also before that account exists
    if d.is_dir() and _owner_uid(user):
        _check_owners(plan)
        # the data folder itself: install.sh gives it to that user before the restore
        blocked = [b for b in plan.blocked if f" cannot write in {d}: " not in b]
        if blocked:
            raise RestoreError("; ".join(blocked[:5]))


def _plan_tree(plan: Plan, src_dir: Path, dst: Path, globs=None, text_rewrite=False) -> None:
    t, source = plan.target, plan.source
    if not src_dir.is_dir():
        if src_dir.is_symlink():
            plan.notes.append(f"{source.show_abs(src_dir)} is a link to {os.readlink(src_dir)}, which "
                              "is not in the backup: nothing under it was restored; copy it by hand")
        return
    import neo_update  # noqa: E402  (same directory as this file)
    ids = _owner_uid(t.service_user)

    def is_own(p: Path) -> bool:    # what is another's is copied again, never handed over
        return p.is_symlink() or not ids or _uid(p) == ids[0]
    named, src_dir = src_dir, _held(source, src_dir)   # from here on where it is, not how it was reached
    new = same = differ = 0
    if globs is None:
        files = []
        for f in _walk_files(src_dir):
            if f.is_symlink() or f.is_file():
                files.append(f)
            else:
                plan.notes.append(f"not restored: {source.show_abs(f)} (a socket or pipe, not a file)")
        # An empty folder can matter: git does not know a repository without its refs/.
        files += [Path(dp) for dp, dns, fns in os.walk(src_dir) if not dns and not fns and Path(dp) != src_dir]
    else:
        files = sorted(p for p in src_dir.iterdir()
                       if (p.is_file() or p.is_symlink()) and any(fnmatch.fnmatch(p.name, g) for g in globs))
    # Two old folders can have one new place (the jobs of the checkout and of the home):
    # each file is planned once, or every restore would swap the two and keep one more copy.
    before: dict = {}
    if any(m[1] == str(dst) for m in plan.file_moves):
        before = {str(d): Path(s) for _, s, d in plan.file_ops if dst in Path(d).parents}
        before.update((p, plan.link_from[p]) for p, _, _ in plan.symlinks if dst in Path(p).parents)
    folders = {str(q) for e in before for q in Path(e).parents}
    left_out = []
    for f in files:
        rel = f.relative_to(src_dir)
        d = dst / rel
        first = before.get(str(d))
        above = [before[q] for q in map(str, d.parents) if q in before]
        if any(q.is_symlink() for q in above) or (str(d) in folders and f.is_symlink()):
            raise RestoreError(f"the backup has both a link and a folder for {d} or a folder it is in; "
                               "nothing was restored")
        if first is not None or str(d) in folders or any(not q.is_dir() for q in above):
            both_folders = str(d) in folders and f.is_dir()
            if not both_folders and (first is None or not _same(f, first)):
                left_out.append(rel)
            continue
        if f.is_symlink():
            lt = os.readlink(f)
            nt = t.remap(lt)
            if nt != lt:
                if d.is_symlink() and os.readlink(d) == nt:
                    same += 1
                    plan.file_ops.append(("same", f, d))
                else:
                    plan.symlinks.append((str(d), lt, nt))
                    plan.link_from[str(d)] = f
                    if (d.exists() or d.is_symlink()) and not _same(f, d):
                        differ += 1
                    else:
                        new += 1
                continue
        if text_rewrite and _is_workspace_text(rel) and f.is_file() and not f.is_symlink():
            plan.rewrites.add(str(d))
            with source.opened(f) as o:
                body = t.remap(o.read_text(errors="replace"))
            try:
                cur = neo_update.read_plain(d)
            except OSError:
                cur = None
            if cur is None and not (d.exists() or d.is_symlink()):
                plan.file_ops.append(("new", f, d)); new += 1
            elif cur == body and is_own(d):
                plan.file_ops.append(("same", f, d)); same += 1
            else:
                plan.file_ops.append(("replace", f, d)); differ += 1
            continue
        if not (d.exists() or d.is_symlink()):
            plan.file_ops.append(("new", f, d)); new += 1
        elif _same(f, d) and is_own(d):
            plan.file_ops.append(("same", f, d)); same += 1
        else:
            plan.file_ops.append(("replace", f, d)); differ += 1
    if left_out:
        plan.notes.append(f"not restored: {len(left_out)} file(s) of {source.show_abs(named)}, such as "
                          f"{left_out[0]}: another old folder has them too, and its files are in {dst}; "
                          "copy them by hand if you need them")
    plan.file_moves.append((source.show_abs(named), str(dst), new, same, differ))


def _data_dirs(t: Target) -> list[Path]:
    dirs = {key for _, key, _ in LM.REPO_DIRS} | {key for _, key in LM.HOME_DIRS} | {LM.STATIC_DEST}
    tops = sorted({k.split("/")[0] for k in dirs if k != "apps"})
    return [t.data / k for k in tops] + [t.creds, t.apps]


def _unheld(source: Source) -> str:
    return ("is a link that leads " + ("out of the backup" if source.kind == "archive"
                                       else "to a file its owner does not own")
            + "; put the file itself there if you need it")


def _plan_files(plan: Plan) -> None:
    """The old folders: copied, never moved."""
    source, target = plan.source, plan.target
    co = find_checkout(source)
    for old, new, globs in LM.REPO_DIRS:
        _plan_tree(plan, co / old, target.data / new, globs,
                   text_rewrite=(new == "workspaces"))
    static = co / LM.STATIC_DIR
    if static.is_dir():
        for p in sorted(static.glob(LM.STATIC_PREVIEW_GLOB)):
            if p.is_dir() and not p.is_symlink():
                _plan_tree(plan, p, target.data / LM.STATIC_DEST / p.name)
    if target.src_creds:
        _plan_tree(plan, source.at(target.src_creds), target.creds)
    if source.home_dir is not None:
        for old, key in LM.HOME_DIRS:
            _plan_tree(plan, source.home_dir / old, target.data_dest(key))
    for rel in LM.NOT_RESTORED:
        if (co / rel).exists():
            plan.notes.append(f"not restored: {source.root}/{rel} (no packaged equivalent; "
                              "copy by hand if needed)")


def build_plan(source: Source, target: Target, skipped_dbs: Optional[list] = None) -> Plan:
    plan = Plan(source=source, target=target)
    pm = target.prefix_map()
    marker = _read_marker(target)
    co = find_checkout(source)

    if not target.src_creds:
        plan.notes.append("no credentials folder named in the old env (NEO_CREDS_DIR / "
                          "VULCAN_INTEGRATIONS_CREDS_DIR) or org setting paths_creds_dir: "
                          "credentials NOT restored; pass --source-creds <old path> if they are there")
    _plan_files(plan)

    # DBs
    snapdir = target.data / "snapshots" / f"restore-{source.sha[:12]}"
    sources = _db_sources(source)
    used = {str(p) for p in sources.values()}
    for p in _snapshots(source):
        if str(p) not in used:
            plan.notes.append(f"DB NOT restored: {source.show_abs(p)} (not a DB of "
                              f"{source.root}; restore it by hand if you need it)")
    for name, rel in LM.DB_SOURCES:
        p = co / rel
        if p.is_file() and not source.holds(p):
            plan.notes.append(f"DB NOT restored: {source.show_abs(p)} {_unheld(source)}")
        elif p.is_file() and str(p) not in used and name in sources:
            plan.notes.append(f"DB NOT restored: {source.show_abs(p)} (the backup's "
                              f"snapshot {source.show_abs(sources[name])} is used instead)")
    for p in _env_files(source):
        if p.is_file() and not source.holds(p):
            plan.notes.append(f"settings NOT read: {source.show_abs(p)} {_unheld(source)}")
    for n in skipped_dbs or ():
        plan.notes.append(f"DB NOT restored: /{n} (outside {source.root}; restore it by hand "
                          "if you need it)")
    state_rel = dict((n, r) for n, r in reversed(LM.DB_SOURCES))["state.db"]
    if "state.db" not in sources:
        plan.notes.append(f"NO state.db IN THIS {source.kind.upper()}: looked for "
                          f"{source.root}/{state_rel}"
                          + (f" and a db/{snapshot_name(source.root + '/' + state_rel)}"
                             if source.kind == "archive" else "")
                          + ". Users, tasks and settings will NOT be restored; --apply "
                          "refuses unless you pass --files-only")
    plan.state_db_found = "state.db" in sources
    for name, src in sources.items():
        dst = target.db_dest(name)
        rec = (marker or {}).get("dbs", {}).get(name)
        if dst.exists() and not dst.is_file():
            raise RestoreError(f"{dst} is not a file; move it away and run this again")
        _side_files(dst)
        info = {"name": name, "src": source.show(src), "path": str(src), "dst": str(dst),
                "snapshot": str(snapdir), "counts": db_path_counts(src, pm)}
        # A restore that stopped part-way left what it was about to put here. It is put
        # there again, so the migrations start from what the source holds.
        stopped = (marker or {}).get("unfinished", {})
        now = _db_now(dst, target.service_user) if dst.is_file() and (rec or stopped) else None
        info["ours"] = bool(now) and now == stopped.get(name)
        untouched = info["ours"] or (rec and now == rec)
        came_from = (marker or {}).get("db_sources", {}).get(name)
        if untouched and not stopped and (came_from == _db_sha(src) if came_from
                          else marker.get("archive_sha256") == source.sha):
            info["action"] = "skip"
            info["why"] = "already restored (sha matches the marker)"
            info["counts"] = {}     # nothing left to rewrite; Neo's database is not opened as root
        elif rec and dst.is_file() and not untouched and marker.get("migrating") == source.sha:
            info["action"] = "replace"
            info["why"] = ("changed, but a restore was stopped while it brought this database up to date; "
                           "what is there now is kept as a copy")
        elif rec and dst.is_file() and not untouched:
            info["action"] = "refuse"
            info["why"] = ("changed since the last restore (live data); not overwriting. "
                           "Move it aside by hand if you really mean to restore again.")
        else:
            info["action"] = "replace" if dst.exists() else "new"
        plan.dbs.append(info)

    # env
    unclear: set = set()
    src_env, plan.env_conflicts, plan.env_renamed = backup_env(source, unclear=unclear)
    cur, own = {}, set()
    try:
        cur = parse_env((target.etc / "neo.env").read_text(errors="replace"), own)
    except OSError:
        plan.notes.append(f"{target.etc}/neo.env does not exist; run install.sh first")
    unknown = []

    homes = [str(p).rstrip("/") + "/" for p in (target.data, target.creds, target.apps)]

    def elsewhere(k: str) -> bool:      # a file or folder that is not in one of Neo's own
        v = src_env.get(k)
        return bool(v and re.search(r"_(PATH|DIR|FILE)$", k)
                    and not os.path.normpath(target.remap(v)).startswith(tuple(homes)))

    def refused(k: str) -> bool:
        if RUN_KEYS.match(k):
            plan.notes.append(f"{k} was not taken over: it can change what runs as root; "
                              f"set it in {target.etc}/neo.env by hand if you need it")
        elif not ENV_ALLOWED.match(k) or elsewhere(k):
            unknown.append(k)
        else:
            return False
        return True
    by_name = {k for k in sorted(unclear - LAYOUT_KEYS) if refused(k)}
    by_hand = {k for k in unclear if k not in LAYOUT_KEYS and k not in by_name
               and PLACEHOLDER.search(cur.get(k, ""))}
    for k in sorted(src_env):
        v = src_env[k]
        if len(v) >= 6 and k not in LAYOUT_KEYS and not v.startswith("/"):
            plan.env_secret_values.add(v)  # any value may be a secret; paths are not
        if k in LAYOUT_KEYS:
            if k not in cur:
                plan.env_kept.append(k)  # never imported: layout comes from install.sh
            continue
        if cur.get(k) == v and (RUN_KEYS.match(k) or not ENV_ALLOWED.match(k) or elsewhere(k)):
            continue
        if refused(k):
            continue
        if k in own:
            plan.env_kept.append(k)
        elif env_text(target.remap(v)) is None and PLACEHOLDER.search(cur.get(k, "")):
            by_hand.add(k)
        elif k not in cur:
            plan.env_add.append(k)
        elif PLACEHOLDER.search(cur[k]) and target.remap(v) != cur[k] and v:
            plan.env_fill.append(k)
        elif target.remap(v) != cur[k]:
            plan.env_kept.append(k)
    if unknown:
        plan.notes.append(f"{len(unknown)} setting(s) were not taken over, Neo does not know them or they name "
                          f"programs or places of the old server: {', '.join(sorted(unknown)[:RENDER_LIST_MAX])}"
                          f"{' ...' if len(unknown) > RENDER_LIST_MAX else ''}; set in {target.etc}/neo.env "
                          "by hand what you need")
    for k in sorted(by_hand - own):
        plan.notes.append(f"{k} was not taken over: its value has line breaks, backslashes or quotes that "
                          f"do not survive in {target.etc}/neo.env; set it there by hand")
    plan._env_src = src_env  # type: ignore[attr-defined]

    _check_owners(plan)
    plan.already = plan.changes() == 0 and not any(d["action"] == "refuse" for d in plan.dbs)
    if plan.already and _unfinished(plan.target):       # cut off in what follows the files
        plan.already = False
    return plan


def _check_owners(plan: Plan) -> None:
    """What is not the service user's stays with its owner: that user can put
    one of root's files under any name in here. Say so, or refuse if it is in the way."""
    t = plan.target
    ids = _owner_uid(t.service_user)
    if ids is None:
        plan.notes.append(f"service user {t.service_user!r} does not exist: --apply as root "
                          "refuses until it does")
        if os.geteuid() == 0:
            plan.blocked.append(f"service user {t.service_user!r} does not exist; run install.sh first")
        return
    if _uid(t.data / MARKER) not in (os.geteuid(), None) and _read_marker(t) is None:
        # Without it a database Neo has changed since would pass for one never restored.
        plan.blocked.append(f"{t.data / MARKER} was not written by this command, so it cannot tell whether Neo's "
                            "databases changed since a restore; look at it, move it away and run this again (they are "
                            "then replaced, and a copy of each is kept in snapshots)")
    for d in _data_dirs(t):
        theirs = [p for p in _walk_all(d) if _uid(p) not in (ids[0], None)]
        if theirs:
            plan.notes.append(f"{len(theirs)} thing(s) in {d} do not belong to {t.service_user} and stay "
                              f"as they are unless replaced above (the first: {str(theirs[0])!a})")
    if os.geteuid() != 0:
        return
    todo = {Path(d).parent for a, _s, d in plan.file_ops if a != "same"}
    todo |= {Path(p).parent for p, _o, _n in plan.symlinks}
    seen: set = set()
    with _acting_as(t.service_user):
        for d in sorted(todo):
            while d not in seen:
                seen.add(d)
                if os.path.isdir(d):    # anything else there is set aside: its own folder counts
                    if not os.access(d, os.W_OK | os.X_OK, effective_ids=True):
                        plan.blocked.append(f"{t.service_user} cannot write in {d}: move it away (or make "
                                            "it that user's own, if you know what is in it) and run this again")
                    break
                d = d.parent


def _read_marker(target: Target) -> Optional[dict]:
    """What the last restore wrote down. The service user owns the folder it is in, so
    it is read as a plain file, and only the databases Neo has count."""
    import neo_update  # noqa: E402  (same directory as this file)
    got = None
    for d in (_code_dir(target), target.data):      # root's own folder first
        # Only one that root wrote: Neo's account could put in what makes a restore
        # say "already restored" or refuse. It cannot make a file that is root's.
        if d is None or _uid(d / MARKER) != os.geteuid():
            continue
        with contextlib.suppress(OSError, ValueError, RecursionError):
            got = json.loads(neo_update.read_plain(d / MARKER))
        if isinstance(got, dict) and got.get("data", str(target.data)) == str(target.data):
            break
        got = None
    if got is None:
        return None
    known = {name for name, _ in LM.DB_SOURCES}
    for key in ("dbs", "db_sources", "unfinished"):
        part = got.get(key)
        got[key] = {k: v for k, v in part.items() if k in known} if isinstance(part, dict) else {}
    return got


def neo_units_active() -> list[str]:
    try:
        r = subprocess.run(["systemctl", "list-units", "neo-*", "--state=active,activating,reloading,deactivating",
                            "--no-legend", "--plain"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RestoreError(f"cannot ask systemd which neo-* units are active ({e}); refusing")
    return [ln.split()[0] for ln in r.stdout.splitlines() if ln.strip()]


def left_running(uid: int, proc: Path = Path("/proc")) -> list[str]:
    """Processes of `uid`, except the ones this command was started from. While one
    runs it could swap a folder for a link in the middle of root's copying."""
    found, parent = {}, {}
    for d in proc.iterdir():
        if d.name.isdigit():
            try:
                st = dict(ln.split(":", 1) for ln in (d / "status").read_text().splitlines() if ":" in ln)
            except OSError:
                continue
            pid = int(d.name)
            parent[pid] = int(st["PPid"])
            if str(uid) in st["Uid"].split() and not st["State"].strip().startswith("Z"):
                found[pid] = f"{pid} ({st['Name'].strip()})"
    pid = os.getpid()
    while pid:
        found.pop(pid, None)
        pid = parent.get(pid, 0)
    return [found[k] for k in sorted(found)]


def _pinned(folder: Path) -> Path:
    """A path to this very folder, which must be root's own and private. Its parent
    belongs to the service user, who can move it and put another in its place.
    The folder stays open until this command ends."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    st = os.fstat(fd)
    if st.st_uid != os.geteuid() or st.st_mode & 0o077:
        os.close(fd)
        raise RestoreError(f"{folder} was not made by this command; move it away and run this again")
    return Path(f"/proc/{os.getpid()}/fd/{fd}")


def _aside(p: Path) -> None:
    """Move p to p.pre-restore, or .pre-restore.2 and so on: nothing is deleted."""
    bak = p.with_name(p.name + ".pre-restore")
    n = 2
    while bak.exists() or bak.is_symlink():
        bak = p.with_name(f"{p.name}.pre-restore.{n}")
        n += 1
    os.replace(p, bak)


# One file as it is, on stdout; nothing when it is not there.
_READ_FILE = """
import os, shutil, sys
try:
    fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except FileNotFoundError:
    sys.exit(0)
with open(fd, "rb") as f:
    shutil.copyfileobj(f, sys.stdout.buffer)
sys.stdout.buffer.flush()
"""

# Neo's database as it is now, on stdout: a copy made beside it, so its -wal is in it.
_READ_DB = """
import os, shutil, sqlite3, sys, tempfile
from urllib.parse import quote
os.umask(0o077)
src, data = sys.argv[1:3]
with tempfile.TemporaryDirectory(prefix=".neo-copy-", dir=data) as tmp:
    a = sqlite3.connect(f"file:{quote(src)}?mode=ro", uri=True, timeout=30)
    b = sqlite3.connect(tmp + "/db")
    good = tmp + "/db"
    try:
        a.backup(b)
    except sqlite3.OperationalError:
        raise                   # busy, a full disk: not what is in it
    except sqlite3.DatabaseError:
        good = src              # damaged: kept as it is, byte for byte
        print("damaged", file=sys.stderr)
    b.close()
    a.close()
    with open(good, "rb") as f:
        shutil.copyfileobj(f, sys.stdout.buffer)
    sys.stdout.buffer.flush()
"""


def _keep_db(data: Path, db: Path, bak: Path) -> None:
    """A copy of db at bak, or bak.2 and so on: an earlier copy is never written over,
    and the same contents are kept once. A damaged one is no reason not to restore: its
    files are kept as they are, its latest changes (-wal) too. Read as the data folder's
    owner, never as root."""
    kept, p, n = set(), bak, 2
    wal = p.with_name(p.name + "-wal")
    while p.exists() or wal.exists():
        if p.exists():
            kept.add(sha256_file(p))
        p, n = bak.with_name(f"{bak.name}.{n}"), n + 1
        wal = p.with_name(p.name + "-wal")
    own, who = os.stat(data), {}
    if os.geteuid() == 0 and own.st_uid != 0:
        who = {"user": own.st_uid, "group": own.st_gid, "extra_groups": []}

    def read(to: Path, *args: str) -> subprocess.CompletedProcess:
        with open(os.open(to, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            return subprocess.run([sys.executable, "-I", "-c", *args], stdout=f,
                                  stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, cwd="/", env={},
                                  start_new_session=True, timeout=3600, **who)

    try:
        r = read(p, _READ_DB, str(db), str(data))
        if not r.returncode and r.stderr.decode(errors="replace").split() == ["damaged"]:
            r = read(wal, _READ_FILE, f"{db}-wal")
            if not r.returncode and not wal.stat().st_size:
                wal.unlink()
        if r.returncode:
            why = (r.stderr.decode(errors="replace").strip().splitlines() or [f"exit {r.returncode}"])[-1][-300:]
            raise RestoreError(f"no copy could be made of {db}, so it was not replaced: {why}")
    except subprocess.TimeoutExpired:
        p.unlink()
        wal.unlink(missing_ok=True)
        raise RestoreError(f"no copy could be made of {db} within an hour, so it was not replaced") from None
    except BaseException:
        p.unlink(missing_ok=True)
        wal.unlink(missing_ok=True)
        raise
    if sha256_file(p) in kept and not wal.exists():
        p.unlink()


def _make_folders(src: Path, dst: Path, user: str) -> None:
    """Make dst's missing folders as USER, none open to more people than src's were."""
    missing = []
    s, d = src.parent, dst.parent
    while not d.is_dir():
        missing.append((s.stat().st_mode, d))
        s, d = s.parent, d.parent
    with _acting_as(user):
        for mode, d in reversed(missing):
            if d.exists() or d.is_symlink():
                _aside(d)
            d.mkdir(mode=(mode & 0o777) | 0o700, exist_ok=True)


def _make_room(dst: Path, same: bool) -> None:
    if same:
        dst.unlink()    # already a copy of the source (a pre-seed): nothing to keep
    elif dst.exists() or dst.is_symlink():
        _aside(dst)


def _copy(source: Source, src: Path, dst: Path, user: str,
          text: Optional[Callable[[str], str]] = None) -> None:
    """Read SRC as root, write DST as USER: the copy is that user's from the start."""
    _make_folders(src, dst, user)
    same = not dst.is_symlink() and dst.is_file() and _same(src, dst)
    if src.is_symlink() and not text:
        to = os.readlink(src)
        with _acting_as(user):
            _make_room(dst, same)
            os.symlink(to, dst)
        return
    if src.is_dir():
        mode = src.stat().st_mode
        with _acting_as(user):
            _make_room(dst, same)
            dst.mkdir(mode=(mode & 0o777) | 0o700)
        return
    with source.opened(src) as p, open(os.open(p, os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise RestoreError(f"{src} is not an ordinary file; move it away and run this again")
        with _acting_as(user):
            _need_room(dst.parent, st.st_size)
            _make_room(dst, same)
            with open(os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                os.fchmod(out.fileno(), st.st_mode & 0o777)     # first: a next run looks at size and contents
                if text:
                    out.write(text(f.read().decode(errors="replace")).encode())
                else:
                    shutil.copyfileobj(f, out, 1 << 20)
                out.flush()
                if not text:    # _same goes by the time first
                    os.utime(out.fileno(), ns=(st.st_atime_ns, st.st_mtime_ns))


# ---------------------------------------------------------------- report
RENDER_LIST_MAX = 200


def render(plan: Plan, applied: bool = False) -> str:
    L = []
    t, s = plan.target, plan.source
    L.append(f"neo-setup restore {'APPLY' if applied else 'PLAN (dry run, nothing changed)'}")
    L.append(f"  source   {s.kind} {s.origin} sha256 {s.sha[:16]}... (old root {s.root}"
             + (f", old home {s.home})" if s.home else ")"))
    L.append(f"  target   data={t.data} code={t.code} etc={t.etc}")
    L.append(f"           creds={t.creds} apps={t.apps} user={t.service_user}")
    if plan.already:
        L.append(f"  NOTHING TO DO: this {s.kind} is already restored here.")
    L.append("FILES (copied; the source is never changed)")
    for src, dst, new, same, differ in plan.file_moves:
        L.append(f"  {src} -> {dst}: {new} new, {differ} replaced "
                 f"(old kept as .pre-restore), {same} already identical")
    # A real box has ~1M workspace files. Listing each one made a 1M-line
    # report, which the secret redaction below then rescanned once per env
    # value: minutes of downtime for a log nobody reads. The per-tree counts
    # above carry the totals; list the first RENDER_LIST_MAX of each kind.
    changed = [(a, d) for a, _s, d in plan.file_ops if a != "same"]
    for a, d in changed[:RENDER_LIST_MAX]:
        L.append(f"    {a:8s} {d}" + ("  (old root rewritten)" if str(d) in plan.rewrites else ""))
    if len(changed) > RENDER_LIST_MAX:
        L.append(f"    ... and {len(changed) - RENDER_LIST_MAX} more file(s)")
    for p, old, new in plan.symlinks[:RENDER_LIST_MAX]:
        L.append(f"    symlink  {p}: {old} -> {new}")
    if len(plan.symlinks) > RENDER_LIST_MAX:
        L.append(f"    ... and {len(plan.symlinks) - RENDER_LIST_MAX} more symlink(s)")
    L.append("DATABASES")
    if not plan.dbs:
        L.append(f"  none found in the {s.kind}: NOTHING will be restored here (see NOTE)")
    for d in plan.dbs:
        L.append(f"  {d['src']} -> {d['dst']}: {d['action']}"
                 + (f" ({d['why']})" if d.get("why") else ""))
        if d["action"] in ("new", "replace"):
            L.append(f"    pre-restore copies -> {d['snapshot']}/")
        tot = sum(d["counts"].values())
        L.append(f"    path rewrites: {tot} value(s) in {len(d['counts'])} column(s)")
        for col, n in sorted(d["counts"].items()):
            L.append(f"      {col}: {n}")
    L.append("PREFIX MAP")
    for old, new in t.prefix_map():
        L.append(f"  {old} -> {new}")
    L.append(f"ENV {t.etc}/neo.env (values never shown)")
    L.append(f"  append: {', '.join(plan.env_add) or '-'}")
    L.append(f"  fill placeholder: {', '.join(plan.env_fill) or '-'}")
    L.append(f"  kept as is (differs from the old box, or layout): {', '.join(plan.env_kept) or '-'}")
    L.append(f"  renamed: {', '.join(plan.env_renamed) or '-'}")
    if plan.env_conflicts:
        L.append("  CONFLICTS (the first file's value is used):")
        for k, kept, other in plan.env_conflicts:
            L.append(f"    {k}: {kept} wins over {other}")
    L.append("OWNERS")
    L.append(f"  what is restored is written as {t.service_user}")
    for n in plan.blocked:
        L.append(f"IN THE WAY {n}")
    for n in plan.notes:
        L.append(f"NOTE {n}")
    L.append("STILL A HUMAN STEP: Slack event URL, Twilio webhook / voice tunnel, "
             "desktop + home-VM re-pair, DNS/certs if the host or IP changed.")
    # Belt and braces: no env value ever leaves. The header (source + target
    # paths) is exempt: an ordinary word like "staging" can be an env value,
    # and redacting it turned the archive name into neo-backup-<redacted>-...
    L = [_shown(x) for x in L]
    head, body = L[:4], "\n".join(L[4:])
    for secret in plan.env_secret_values:
        if secret in body:
            body = body.replace(secret, "<redacted>")
    return "\n".join(head + [body])


# ---------------------------------------------------------------- apply
def _merge_env(plan: Plan) -> None:
    if not (plan.env_add or plan.env_fill):
        return
    t = plan.target
    envf = t.etc / "neo.env"
    src = plan._env_src  # type: ignore[attr-defined]
    bak = envf.with_name("neo.env.pre-restore")
    st = envf.stat()

    def private(p: Path, body: bytes) -> None:    # secrets: nobody else's for a moment
        p.unlink(missing_ok=True)
        with open(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(body)
            f.flush()
            with contextlib.suppress(PermissionError):
                os.fchown(f.fileno(), st.st_uid, st.st_gid)
            os.fchmod(f.fileno(), st.st_mode & 0o777)
    if not (bak.exists() or bak.is_symlink()):
        private(bak, envf.read_bytes())
    lines = envf.read_text(errors="surrogateescape").split("\n")   # as systemd: a form feed inside a value ends no line
    if not lines[-1]:
        lines.pop()
    fill = set(plan.env_fill)
    out = []
    for ln in lines:
        k = ln.split("=", 1)[0].strip() if "=" in ln and not ln.lstrip().startswith("#") else None
        if k in fill:
            out.append(f"{k}={env_text(t.remap(src[k]))}")
        else:
            out.append(ln)
    if plan.env_add:
        out.append(f"# --- restored from the old box ({plan.source.kind} "
                   f"{plan.source.origin.name!r}) by neo-setup restore")
        for k in plan.env_add:
            out.append(f"{k}={env_text(t.remap(src[k]))}")
    tmp = envf.with_name(".neo.env.restore.tmp")
    private(tmp, ("\n".join(out) + "\n").encode(errors="surrogateescape"))
    os.replace(tmp, envf)


def refuse_links(plan: Plan, snapdir: Path) -> None:
    """The service user owns the data folder, so a link there must not lead to a place
    that is not its own. Below the folders an admin may keep on another disk no link is
    followed at all: an earlier backup can have left it."""
    t = plan.target
    ids = _owner_uid(t.service_user)
    dirs = {snapdir, *_data_dirs(t)}
    dirs |= {Path(d).parent for a, _s, d in plan.file_ops if a != "same"}
    dirs |= {Path(p).parent for p, _o, _n in plan.symlinks}
    dirs |= {Path(d["dst"]).parent for d in plan.dbs}
    # Nor may one this restore is about to make: what is then written below it follows it.
    links = {Path(d) for a, s, d in plan.file_ops if a != "same" and Path(s).is_symlink()}
    links |= {Path(p) for p, _o, _n in plan.symlinks}
    for d in dirs:
        for p in (d, *d.parents):
            if p in links:
                raise RestoreError(f"the backup has both a link and a folder for {p}; "
                                   "nothing was restored")
    tops = {snapdir.parent, *_data_dirs(t), *(t.db_dest(n).parent for n, _ in LM.DB_SOURCES)}
    seen: set = {t.data}
    for d in dirs:
        while d not in seen:
            seen.add(d)
            if d.is_symlink() and not (ids and d.exists() and d.stat().st_uid == ids[0]):
                raise RestoreError(f"{d} is a link to a place {t.service_user} does not own; "
                                   "remove the link and run this again")
            if d.is_symlink() and any(q in d.parents for q in tops - {t.data}):
                raise RestoreError(f"{d} is a link, and nothing is written through it; "
                                   "remove the link and run this again")
            if t.data not in d.parents:
                break
            d = d.parent
    if snapdir.exists() and snapdir.stat().st_uid != os.geteuid():
        raise RestoreError(f"{snapdir} was not made by this command; move it away and run this again")


def run_migrations(target: Target) -> list[str]:
    """The release's own manifest migrations (neo_update.SystemOps) and the
    Store schema upgrade, as the service user with the instance env."""
    import neo_update  # noqa: E402  (same directory as this file)
    layout = neo_update.Layout(root=str(target.code.parent), data=str(target.data), etc=str(target.etc))
    rel = layout.current_release() or target.code
    manifest = neo_update.read_manifest(rel) or {}
    ran = neo_update.SystemOps(layout, service_user=target.service_user).run_migrations(rel, manifest)
    # Not the admin's own session: what runs here is Neo's account.
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ") if k in os.environ}
    env.update(neo_update.read_env_file(layout.env_file))
    env.pop("NEO_TURN_TOKEN", None); env.pop("ECHO_TURN_TOKEN", None)
    py = rel / ".venv" / "bin" / "python"   # the release's one app venv
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; "
            "from neo.core.storage import Store; "
            "Store(Path(sys.argv[2]), _system_context=True); print('schema ok')")
    cmd = [str(py if py.exists() else sys.executable), "-c", code, str(rel), str(target.db_dest("state.db"))]
    if os.geteuid() == 0:
        cmd = ["runuser", "-u", target.service_user, "--"] + cmd
    # A session of its own: it cannot type into root's terminal.
    r = subprocess.run(cmd, cwd=str(rel), env=env, capture_output=True, text=True, timeout=1800,
                       stdin=subprocess.DEVNULL, start_new_session=True)
    if r.returncode != 0:
        raise RestoreError(f"schema upgrade failed: {(r.stderr or r.stdout)[-300:]}")
    return ran + ["store-schema"]


def apply(plan: Plan, *, migrate: Callable[[Target], list] = run_migrations, command: str = "") -> list[str]:
    t = plan.target
    log = []
    bad = [d for d in plan.dbs if d["action"] == "refuse"]
    if bad:
        raise RestoreError(f"{bad[0]['dst']} {bad[0]['why']}")
    if plan.already:
        return ["nothing to do: already restored"]
    pm = t.prefix_map()
    marker = _read_marker(t) or {}
    marker.setdefault("dbs", {})
    marker.setdefault("db_sources", {})
    marker.setdefault("unfinished", {})
    snapdir = t.data / "snapshots" / f"restore-{plan.source.sha[:12]}"

    refuse_links(plan, snapdir)
    if plan.blocked:
        raise RestoreError("; ".join(plan.blocked[:5]))
    # Before anything changes. A database is there up to three times, the old one up to twice more.
    needs = [(Path(dst).parent, -(-os.lstat(src).st_size // 4096) * 4096)
             for a, src, dst in plan.file_ops if a != "same"]
    for d in plan.dbs:
        if d["action"] != "skip":
            new, old = os.stat(d["path"]).st_size, os.stat(d["dst"]).st_size if os.path.exists(d["dst"]) else 0
            raw = snapdir / f"{d['name'].replace('/', '_')}.from-backup"    # there already on a second try
            # The copies are in snapshots, which can be on a disk of its own; so can the database.
            needs.append((snapdir, (1 if raw.exists() else 2) * new + old))
            there = _nearest(Path(d["dst"]).parent)
            if os.stat(there).st_dev == os.stat(_nearest(t.data)).st_dev:
                needs.append((t.data, max(new, old)))       # one after the other
            else:
                needs += [(there, new), (t.data, old)]
    _need_rooms(needs)

    import neo_update  # noqa: E402  (same directory as this file)

    def write_marker() -> None:
        text = json.dumps({**marker, "data": str(t.data)}, indent=1, sort_keys=True)
        # First in root's own folder, where Neo's account cannot take it away. The one with
        # the data stays, for a server whose code was installed anew.
        if _code_dir(t):
            _write_own(_code_dir(t) / MARKER, text)
        neo_update.write_in_data(t.data / MARKER, text)

    if any(d["action"] != "skip" for d in plan.dbs):
        snapdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        snapdir = _pinned(snapdir)

    was_cut = bool(_unfinished(t))

    def begin() -> None:
        """From here on Neo's data is neither the old nor the new one, until the end of apply()."""
        if _code_dir(t) and not _unfinished(t):
            _write_own(neo_update.restore_note(_code_dir(t)), json.dumps(
                {"what": neo_update.RESTORE_CUT_OFF, "command": command, "source": plan.source.sha,
                 "data": str(t.data), "since": neo_update.now_iso()}, indent=1))
        plan.started = True

    # 1. databases first, and every one of them made ready before the first is put in place:
    # one that cannot be read must not leave Neo with half of them, and shut down.
    ready = []
    for d in plan.dbs:
        if d["action"] == "skip":
            continue
        src, dst = Path(d["path"]), Path(d["dst"])
        snap = d["name"].replace("/", "_")
        raw = snapdir / f"{snap}.from-backup"
        src = plan.source.real(src)
        if src is None:
            raise RestoreError(f"{d['src']} {_unheld(plan.source)}")
        work = snapdir / f"{snap}.restore-tmp"
        with plan.source.opened(src) as f:
            if not raw.exists():
                _sqlite_copy(src, raw, f)
            # Worked on in root's own folder, then put in place by the data folder's owner.
            _sqlite_copy(src, work, f)
        if dst.exists() and not d["ours"]:
            _keep_db(t.data, dst, snapdir / f"{snap}.pre-restore")
        counts = db_rewrite(work, pm)
        left = db_path_counts(work, pm)
        if left:
            raise RestoreError(f"{d['name']}: {sum(left.values())} old path(s) survived the rewrite: {left}")
        ready.append((d, src, dst, work, counts))
    for d, src, dst, work, counts in ready:
        mode = dst.stat().st_mode if dst.exists() else 0o640
        # Written down before and after: wherever this stops, the next run knows its own copy.
        marker["unfinished"][d["name"]] = sha256_file(work)
        begin()
        write_marker()
        try:
            with open(work, "rb") as f:
                neo_update.put_db(t.data, f, dst, mode)
        except neo_update.UpdateError as e:
            raise RestoreError(str(e)) from None
        marker["dbs"][d["name"]] = marker["unfinished"][d["name"]]
        marker["db_sources"][d["name"]] = _db_sha(src)
        write_marker()
        for sfx in ("", "-wal", "-shm"):
            work.with_name(work.name + sfx).unlink(missing_ok=True)
        log.append(f"db {d['name']}: restored, {sum(counts.values())} path value(s) rewritten")
    if plan.dbs and any(d["action"] != "skip" for d in plan.dbs):
        # every manifest migration must run on the RESTORED data, not just
        # the empty DB the install made
        mf = t.data / "migrations-applied.json"
        try:
            old = neo_update.read_plain(mf)
        except OSError:
            old = None
        if old is not None:
            (snapdir / "migrations-applied.json.pre-restore").write_text(old)
        if mf.is_dir() and not mf.is_symlink():
            _aside(mf)
        else:
            mf.unlink(missing_ok=True)

    # 2. files + symlinks (copies: the source is never changed)
    begin()
    nfiles = nrw = 0
    for a, src, dst in plan.file_ops:
        if a == "same":
            continue
        rw = str(dst) in plan.rewrites
        _copy(plan.source, Path(src), Path(dst), t.service_user, t.remap if rw else None)
        nrw += rw
        nfiles += 1
    for p, old, new in plan.symlinks:
        p = Path(p)
        _make_folders(plan.link_from[str(p)], p, t.service_user)
        with _acting_as(t.service_user):
            _make_room(p, p.is_symlink() and os.readlink(p) == old)
            os.symlink(new, p)
    log.append(f"files: {nfiles} copied ({nrw} workspace file(s) rewritten to the new layout), "
               f"{len(plan.symlinks)} symlink(s) retargeted")
    with _acting_as(t.service_user), contextlib.suppress(OSError):
        os.chmod(t.creds, 0o700)
        for n in ("vault_master.key", "vault_store.enc", "neo_system_secrets.json"):
            if (t.creds / n).exists() and not (t.creds / n).is_symlink():
                os.chmod(t.creds / n, 0o600)

    # 3. env
    _merge_env(plan)
    log.append(f"env: {len(plan.env_add)} key(s) appended, {len(plan.env_fill)} placeholder(s) filled"
               + (f", {len(plan.env_conflicts)} conflict(s) reported" if plan.env_conflicts else ""))

    # 4. migrations, then record. Killed in the middle, they leave a changed database
    # that is still this restore's.
    marker["migrating"] = plan.source.sha
    write_marker()
    try:
        ran = migrate(t)
    finally:   # they may have changed a database, also when they stopped: record what is there now
        for name in [d["name"] for d in plan.dbs if d["name"] in marker["dbs"]]:
            now = _db_now(t.db_dest(name), t.service_user)
            if now:
                marker["dbs"][name] = now
                if name in marker["unfinished"]:
                    marker["unfinished"][name] = marker["dbs"][name]
        del marker["migrating"]
        write_marker()
    log.append(f"migrations: {', '.join(ran) or 'none'}")
    del marker["unfinished"]
    marker["archive_sha256"] = plan.source.sha
    marker["archive"] = str(plan.source.origin)
    marker["source_kind"] = plan.source.kind
    write_marker()
    if not _finished(plan):
        log.append("NOTE an earlier restore from another source was cut off and this one brought no state.db, so "
                   "Neo still does not start: run that other restore again until it finishes")
    elif was_cut:
        log.append("NOTE service apps that tried to start meanwhile stay down. "
                   "Restart the server to bring them back")
    return log


def _code_dir(t: Target) -> Optional[Path]:
    """<prefix>, the folder of the releases: root's own, where the updater has its lock too."""
    d = t.code.parent
    return d if d.is_dir() else None


def _write_own(path: Path, text: str) -> None:
    """Replace PATH in a folder of root's own, and have it on disk before going on."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _sync_dir(path.parent)


def _sync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _unfinished(t: Target) -> Optional[dict]:
    """The note of a restore that was cut off: Neo neither starts nor updates while it is there."""
    import neo_update  # noqa: E402  (same directory as this file)
    note = neo_update.restore_note(_code_dir(t)) if _code_dir(t) else None
    if note is None or not os.path.lexists(note):
        return None
    try:
        got = json.loads(neo_update.read_plain(note))
    except (OSError, ValueError, RecursionError):
        got = None
    return got if isinstance(got, dict) and got else {"source": "?"}


def _finished(plan: Plan) -> bool:
    """Take the note away. Not when it is of another source and this restore had no
    database: then the half-restored one is still there."""
    import neo_update  # noqa: E402  (same directory as this file)
    note = _unfinished(plan.target)
    if note is None:
        return True
    if note.get("source") != plan.source.sha and not plan.state_db_found:
        return False
    os.sync()   # what was restored is on disk before the note goes
    neo_update.restore_note(_code_dir(plan.target)).unlink(missing_ok=True)
    _sync_dir(_code_dir(plan.target))
    return True


# ---------------------------------------------------------------- cli
def _legacy_home(root: str, hint: Optional[str]) -> Optional[str]:
    if hint:
        return os.path.abspath(hint)
    homes = sorted({p.pw_dir.rstrip("/") for p in pwd.getpwall()
                    if any(os.path.isdir(os.path.join(p.pw_dir, m)) for m in LM.HOME_MARKERS)} - {"", root.rstrip("/")})
    if len(homes) > 1:
        raise RestoreError("more than one account's home holds old app records or jobs: "
                           + ", ".join(homes) + "; pick one with --old-home")
    return homes[0] if homes else None


def main(argv: Optional[list[str]] = None, *, units_active: Callable[[], list] = neo_units_active,
         migrate: Callable[[Target], list] = run_migrations, out=None) -> int:
    out = out or sys.stdout
    if hasattr(out, "reconfigure"):
        out.reconfigure(errors="backslashreplace")   # a file name this terminal's language cannot show
    ap = argparse.ArgumentParser(prog="neo-setup restore", description=__doc__.split("\n\n")[0])
    ap.add_argument("archive", type=Path, nargs="?", help="a backup archive of the old box")
    ap.add_argument("--from-legacy", metavar="OLD_ROOT",
                    help="import the old source checkout on THIS disk (copied, never moved)")
    ap.add_argument("--old-root", help="the old repo root inside the archive, when it holds several")
    ap.add_argument("--old-home", help="the old service user's home (app records, jobs)")
    ap.add_argument("--apply", action="store_true", help="make the changes (default: plan only)")
    ap.add_argument("--dry-run", action="store_true", help="plan only (the default)")
    ap.add_argument("--data"); ap.add_argument("--etc"); ap.add_argument("--code")
    ap.add_argument("--creds-dir"); ap.add_argument("--apps-dir"); ap.add_argument("--service-user")
    ap.add_argument("--source-creds", help="the OLD box's credentials folder, when its "
                    "env / org settings do not name it")
    ap.add_argument("--files-only", action="store_true",
                    help="go on with --apply even when there is no state.db")
    ap.add_argument("--stage-dir", help="where to unpack the archive (default: the data dir on "
                    "--apply, the system temp dir on a dry run); removed afterwards")
    a = ap.parse_args(argv)
    a.given = sys.argv[1:] if argv is None else argv
    if a.apply and a.dry_run:
        ap.error("--apply and --dry-run are exclusive")
    if (a.archive is None) == (a.from_legacy is None):
        ap.error("give exactly one of: an archive, or --from-legacy <old root>")
    if a.archive is not None and not a.archive.is_file():
        why = "this is a folder, not an archive (for a copy made by hand: neo-setup restore-backup)" if a.archive.is_dir() else "no such archive"
        print(f"neo-setup restore: {why}: {a.archive}", file=sys.stderr)
        return 2
    if a.from_legacy is not None and not Path(a.from_legacy).is_dir():
        print(f"neo-setup restore: no such directory: {a.from_legacy}", file=sys.stderr)
        return 2
    import neo_update  # noqa: E402  (same directory as this file)
    lock = target = None
    try:
        target = Target.resolve(a.data, a.etc, a.code, a.creds_dir, a.apps_dir, a.service_user)
        if a.apply:
            if os.geteuid() != 0 and not os.environ.get("NEO_RESTORE_ALLOW_NONROOT"):
                raise RestoreError("--apply must run as root (sudo neo-setup restore ... --apply)")
            _refuse_running(units_active())
            ids = _owner_uid(target.service_user) if os.geteuid() == 0 else None
            if os.geteuid() == 0 and ids is None:
                raise RestoreError(f"there is no user {target.service_user!r} on this server, so what is "
                                   "restored would stay root's and Neo could not use it; nothing was changed"
                                   "\n  install Neo first (it makes that user), or name the right one "
                                   "with --service-user")
            left = left_running(ids[0]) if ids and ids[0] else []
            if left:
                raise RestoreError(f"{target.service_user} still has processes: {', '.join(left[:10])}"
                                   f"\n  end them first:  sudo pkill -u {target.service_user}"
                                   "\n  then re-run")
            lock = _no_update_meanwhile(target)
            _refuse_running(units_active())     # once more: an update starts Neo when it ends
        cut = _unfinished(target)
        if cut:
            print(f"NOTE {neo_update.RESTORE_CUT_OFF}\n     that restore was: {_shown(str(cut.get('command') or '?'))}",
                  file=out)
        for p in _left_stages(target.data, a.stage_dir or tempfile.gettempdir()):
            print(f"NOTE an earlier restore was killed and left its unpacked backup, credentials included: {p}"
                  f"\n     if no other restore is running, remove it:  sudo rm -rf {shlex.quote(str(p))}", file=out)
        if a.from_legacy is not None:
            root = os.path.abspath(a.from_legacy)
            source = Source(kind="legacy", origin=Path(root), fs=Path("/"), root=root,
                            home=_legacy_home(root, a.old_home),
                            sha=hashlib.sha256(f"legacy:{root}".encode()).hexdigest())
            _run(source, target, a, [], out, migrate)
            return 0
        stage_parent = a.stage_dir or (target.data if (a.apply and target.data.is_dir()) else None)
        check_whole(a.archive)
        names = archive_names(a.archive)
        root, home = discover(names, a.old_root, a.old_home)
        if home is None:
            print("NOTE the archive holds no app records or jobs, so nothing says where the old service user's home "
                  "was: paths into it stay as they are. If you know it, run this again with --old-home", file=out)
        with tempfile.TemporaryDirectory(prefix=".restore-stage-", dir=stage_parent) as td:
            source = Source(kind="archive", origin=a.archive, fs=_pinned(Path(td)), root=root, home=home,
                            sha=sha256_file(a.archive))
            skipped: list = []
            extract(a.archive, source.fs, wanted_for(root, home), root=root, skipped_dbs=skipped)
            _run(source, target, a, skipped, out, migrate, archive=a.archive)
    except (RestoreError, tarfile.TarError, sqlite3.Error, EOFError, zlib.error, lzma.LZMAError) as e:
        print(f"neo-setup restore: REFUSED: {_indented(e)}" + _still_down(target), file=sys.stderr)
        return 3
    except (OSError, RecursionError) as e:
        print(f"neo-setup restore: STOPPED part-way: {_indented(e)}. Put that right and run the same command again"
              + _still_down(target), file=sys.stderr)
        return 3
    finally:
        if lock is not None:
            os.close(lock)
    return 0


def _still_down(target: Optional[Target]) -> str:
    if target is None or not _unfinished(target):
        return ""
    return ("\n  Neo does not start or update until a restore has finished. If none can finish, see "
            "\"A restore that cannot finish\" in docs/SELF-HOST.md")


def _refuse_running(active: list) -> None:
    if active:
        # The restart hint names exactly what was running, .path and
        # .timer units included (they are what wake the mail relays).
        raise RestoreError("these units are running: " + " ".join(active)
                           + "\n  stop them first:  sudo systemctl stop 'neo-*'"
                           + "\n  then re-run, and afterwards:  sudo systemctl start "
                           + " ".join(active))


def _shown(text: str) -> str:
    """One line for the screen: a file name can hold a line break or what moves the
    cursor, and would then pass for a line of this program's own."""
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in text)


def _indented(e: BaseException) -> str:
    return "\n  ".join(map(_shown, str(e).split("\n")))


def _no_update_meanwhile(target: Target) -> Optional[int]:
    """The updater's own lock, held until the restore is over."""
    import neo_update  # noqa: E402  (same directory as this file)
    path = neo_update.Layout(root=str(target.code.parent), data=str(target.data), etc=str(target.etc)).lock_file
    if not path.parent.is_dir():
        return None
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as e:
        raise RestoreError(f"{path} cannot be used ({e.strerror}); move it away and run this again") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise RestoreError("an update of Neo is running; wait until it is over, stop Neo again and re-run") from None
    journal, stage = path.with_name("update-journal.json"), None
    if os.path.lexists(journal):
        with contextlib.suppress(OSError, ValueError, AttributeError, RecursionError):
            stage = json.loads(neo_update.read_plain(journal)).get("stage")
        if stage not in ("done", "requested"):
            # Finishing that later would put its own backup over what is restored now.
            os.close(fd)
            raise RestoreError(f"an update of Neo was interrupted and is not finished; run  sudo python3 "
                               f"{path.parent}/bin/neo_update.py --recover  first, stop Neo again and re-run"
                               f"\n  (if that cannot work and this restore is to replace everything, delete {journal})")
    return fd


def _left_stages(*parents) -> list[Path]:
    found = set()
    for parent in parents:
        with contextlib.suppress(OSError):
            found |= {p.absolute() for p in Path(parent).iterdir()
                      if re.fullmatch(r"\.restore-stage-\w{8}", p.name, re.A) and not p.is_symlink() and p.is_dir()
                      and _uid(p) == os.geteuid()}     # one of Neo's account is not ours to talk about
    return sorted(found)


def _run(source: Source, target: Target, a, skipped: list, out, migrate,
         archive: Optional[Path] = None) -> None:
    find_checkout(source)
    target.src_root, target.src_home = source.root, source.home
    target.src_creds = discover_src_creds(source, a.source_creds)
    if target.src_creds and archive is not None:
        extract(archive, source.fs, (target.src_creds.strip("/") + "/",), snapshots=False)
    target.prefix_map()  # refuse an unsafe layout before planning anything
    plan = build_plan(source, target, skipped_dbs=skipped)
    print(render(plan, applied=a.apply), file=out)
    if a.apply and not plan.state_db_found and not a.files_only:
        raise RestoreError("there is no state.db (see NOTE above); nothing was "
                           "changed. Pass --files-only to restore files without it.")
    if a.apply:
        import neo_update  # noqa: E402  (same directory as this file)
        try:
            done = apply(plan, migrate=migrate, command=shlex.join(["sudo", "neo-setup", "restore", *a.given]))
        except (RestoreError, neo_update.UpdateError, subprocess.SubprocessError, sqlite3.Error) as e:
            if plan.started:    # "refused" would say that nothing was changed
                raise OSError(str(e)) from e
            raise
        for line in done:
            print("DONE " + _shown(line), file=out)


if __name__ == "__main__":
    import neo_update
    neo_update.plain_output()
    sys.exit(main())
