"""The old source-checkout layout, for the ONE-TIME cutover import.

Neo used to run straight out of a git checkout: code AND live data under one
repo root, split across three per-service folders (the Slack bot's, the web
app's and the phone agent's), each with its own ``.env``, plus app records and
background-job folders in the service user's home and ``echo*`` systemd unit
drop-ins. A packaged install keeps code in ``NEO_HOME``, data in ``NEO_DATA``
and one env file, ``neo.env`` (see neo/install/install.sh).

An old box moves by a FRESH install plus ``neo-setup restore`` (an archive of
the old box) or ``neo_restore.py --from-legacy <old repo root>`` (the old
checkout on the same disk). Both read the old layout through THIS module only:
it is the one place in the tree that spells the old folder names, so nothing
else has to. Every old path here is RELATIVE (to the old repo root or the old
service home): where a box keeps them is read off that box or its archive, or
given (--old-root, --old-home), never assumed here. Once every box has been imported this file, and the
importer half of neo_restore.py, can be deleted.
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------- old folders
SLACK_DIR = "slackbot"           # the Slack bot's folder: state.db, workspaces, .env
WEB_DIR = "vulcan"               # the web app's folder: storage.db, data/, static/
VOICE_DIR = "voice-pipecat"      # the phone agent's folder: its db, recordings
JOBS_DIR = ".echo-jobs"          # detached jobs (in the repo root or the service home)
APPS_DIR = "echo-apps"           # app records/service trees, in the service home

# A directory is an old checkout when it holds this folder.
CHECKOUT_MARKER = SLACK_DIR
# The old service home is the directory holding one of these.
HOME_MARKERS = (APPS_DIR, JOBS_DIR)

# ---------------------------------------------------------------- databases
# (name in NEO_DATA, old path relative to the repo root), most preferred
# first: the first source found for a name wins.
DB_SOURCES = (
    ("state.db", f"{SLACK_DIR}/state.db"),
    ("storage.db", f"{WEB_DIR}/storage.db"),
    ("storage.db", f"{SLACK_DIR}/storage.db"),
    ("imessage.db", f"{SLACK_DIR}/imessage.db"),
    ("voice/state.db", f"{VOICE_DIR}/state.db"),
)

# ---------------------------------------------------------------- folders
# (old dir relative to the repo root, new dir relative to NEO_DATA, filter).
# ``filter`` None copies the whole tree; a tuple of globs copies only the
# top-level files matching one of them (the rest of that folder was code).
DESKTOP_ARTIFACTS = ("*.tgz", "*.zip", "*.exe", "*.dmg", "*.pkg", "*.msi",
                     "manifest.json", "manifest.json.sig", "desktop-build.json")
REPO_DIRS = (
    (f"{SLACK_DIR}/workspaces", "workspaces", None),
    (f"{WEB_DIR}/data", "web-data", None),
    (JOBS_DIR, "jobs", None),
    (f"{VOICE_DIR}/recordings", "voice/recordings", None),
    (f"{VOICE_DIR}/canned_audio", "voice/canned_audio", None),
    (f"{WEB_DIR}/static/desktop", "static/desktop", DESKTOP_ARTIFACTS),
    (f"{WEB_DIR}/static/echo-landing/shots", "static/echo-landing/shots", None),
)
# Untracked site previews: every <old static>/site-*/ -> <data>/static/site-*/
STATIC_DIR = f"{WEB_DIR}/static"
STATIC_PREVIEW_GLOB = "site-*"
STATIC_DEST = "static"
# (old dir relative to the old service home, new dir key): "apps" means the
# install's apps root (paths.apps_root), anything else is NEO_DATA-relative.
HOME_DIRS = (
    (APPS_DIR, "apps"),
    (JOBS_DIR, "jobs"),
)
# Left behind, named in the plan so nothing disappears silently.
NOT_RESTORED = (
    f"{WEB_DIR}/attachments",
    f"{VOICE_DIR}/workspaces",
    f"{SLACK_DIR}/echo.db",
    f"{SLACK_DIR}/oauth_state.db",   # a login-state cache; rebuilt on demand
)

# ---------------------------------------------------------------- path values
# Absolute paths stored in DB rows, symlinks, env values and workspace files
# are rewritten old prefix -> new. Directory entries end in "/".
# Old repo-relative -> NEO_DATA-relative:
REPO_TO_DATA = (
    (f"{SLACK_DIR}/workspaces/", "workspaces/"),
    (f"{SLACK_DIR}/state.db", "state.db"),
    (f"{SLACK_DIR}/storage.db", "storage.db"),
    (f"{SLACK_DIR}/imessage.db", "imessage.db"),
    (f"{WEB_DIR}/storage.db", "storage.db"),
    (f"{WEB_DIR}/data/", "web-data/"),
    (f"{VOICE_DIR}/state.db", "voice/state.db"),
    (f"{VOICE_DIR}/recordings/", "voice/recordings/"),
    (f"{VOICE_DIR}/canned_audio/", "voice/canned_audio/"),
    (f"{JOBS_DIR}/", "jobs/"),
)
# Old repo-relative -> NEO_HOME-relative (code that moved):
REPO_TO_CODE = (
    (f"{SLACK_DIR}/hooks/", "neo/core/hooks/"),
    (f"{SLACK_DIR}/.venv/", ".venv/"),
    (f"{WEB_DIR}/.venv/", ".venv/"),
    (f"{VOICE_DIR}/.venv/", "neo/channels/voice/.venv/"),
    (f"{WEB_DIR}/static/", "neo/web/static/"),
)

# ---------------------------------------------------------------- workspaces
# Files inside a workspace that carry the old root as text (hook commands,
# the session prompt file): rewritten through the same prefix map on import.
WORKSPACE_TEXT_FILES = ("CLAUDE.md", ".claude/settings.json", ".claude/settings.local.json")

# ---------------------------------------------------------------- env
# Read in this order and merged into one neo.env; the FIRST file to set a key
# wins and every later, different value is reported as a conflict.
ENV_FILES = (".env", f"{SLACK_DIR}/.env", f"{WEB_DIR}/.env", f"{VOICE_DIR}/.env")
# Unit drop-ins whose Environment= lines are read after the env files.
DROPIN_UNIT_PREFIXES = ("echo", "salesbot")
DROPIN_RE = re.compile(r"etc/systemd/system/(?:echo|salesbot|neo)[^/]*\.service\.d/[^/]+\.conf$")
ENV_RENAMES = {
    "SALESBOT_STATE_DB": "NEO_STATE_DB",
    "SALESBOT_USER_ID": "NEO_SLACK_BOT_USER_ID",
    "SALESBOT_VPS_URL": "NEO_VPS_URL",
    "NEO_DATA_DIR": "NEO_DATA",
    "ECHO_REPO_DIR": "NEO_HOME",
    "NEO_REPO_DIR": "NEO_HOME",
    "NEO_SERVICE_USER": "NEO_USER",
    "ECHO_SERVICE_USER": "NEO_USER",
    "VULCAN_INTEGRATIONS_CREDS_DIR": "NEO_CREDS_DIR",
}
_PREFIX_RENAMES = (("SALESBOT_", "NEO_"), (f"{SLACK_DIR.upper()}_", "NEO_SLACK_"))


def rename_env_key(key: str) -> str:
    """The packaged name of an old env key (unchanged when it was not renamed)."""
    if key in ENV_RENAMES:
        return ENV_RENAMES[key]
    for old, new in _PREFIX_RENAMES:
        if key.startswith(old):
            return new + key[len(old):]
    return key


# Values that name old things. The promotion gate's CI status contexts were
# echo-gate/<old folder>; the workflow now publishes neo-gate/<leg>. Carrying
# the old list over verbatim would leave the gate waiting on statuses nothing
# publishes, and every promotion would be refused as "still pending".
GATE_CONTEXT_RENAMES = {
    f"echo-gate/{WEB_DIR}": "neo-gate/web",
    f"echo-gate/{SLACK_DIR}": "neo-gate/core",
    f"echo-gate/{VOICE_DIR}": "neo-gate/voice",
    "echo-gate/spa": "neo-gate/spa",
}


def rename_env_value(key: str, value: str) -> str:
    """The packaged value of an (already renamed) env key."""
    if key.endswith("PROMOTE_GITHUB_CONTEXTS"):
        return ",".join(GATE_CONTEXT_RENAMES.get(c.strip(), c.strip())
                        for c in value.split(",") if c.strip())
    return value
