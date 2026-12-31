"""Super-admin gate for Neo self-modification — the HARD layer.

Without this, a member's web task could rebuild the shared homepage and
self-deploy it to the live /app. The prompt says self-modification is
super-admin-only (shared_prompts SECURITY_POLICY), but prompts bend; this
module doesn't. At turn spawn, a turn whose REQUESTER is not a super admin
gets deny rules + a PreToolUse guard hook written into its workspace's
``.claude/settings.json`` — the Claude runtime then hard-blocks Edit/Write/
Bash mutations against Neo's code, the deployed SPA, and system config.

KEYED ON THE TURN'S REQUESTER, not the task owner: a guest
posting in a super-admin-owned shared thread must be guarded; the task
owner's role says nothing about who asked for THIS turn. Requester = the
author of the newest human message (real emails since the author fix);
legacy author label rows resolve to the primary user's real email. A turn with NO
identity is guarded like an unknown user: running it unrestricted would be
something a userless Slack event could reach.

THE TASK'S OWN WORKSPACE IS EXEMPT: workspaces
live INSIDE the protected state dir (they once lived inside the code dir), so
a blanket deny also blocked NOTES.md and every working file of the guarded
task itself. Enforcement for the code and state dirs therefore lives in the
hook (which knows the workspace path and exempts it); the static
permissions.deny list covers only trees that can never contain a workspace.

Fail-open on infrastructure errors (a broken guard must not kill turns) but
fail-CLOSED on unknown users: a requester the users table doesn't know is
restricted.
"""
from __future__ import annotations

import os
from neo.core.config import setting
import json
import logging
from pathlib import Path

from neo.core import safe_files

log = logging.getLogger("workspace_guard")

def _deny_layout():
    """(code-dir spellings, state-dir spellings, service-home spellings,
    published-SPA roots, env files), from neo.core.paths. A layout that
    cannot be read leaves the generic globs below standing."""
    try:
        from neo.core import paths
        data = str(paths.data())
        return (list(paths.repo_spellings()),
                list(dict.fromkeys([data, os.path.realpath(data)])),
                list(paths.home_spellings()), [str(paths.web_root())],
                [str(paths.env_file())])
    except Exception:  # noqa: BLE001 - a guard must never fail to build
        return [], [], [], [], []


def _glob(path: str, tail: str = "/**") -> str:
    """A Claude permission glob for an absolute path (``//abs/...``)."""
    return "/" + path.rstrip("/") + tail


def _root_claude() -> list[str]:
    """root's own Claude login dir, resolved (never spelled)."""
    h = os.path.expanduser("~root")
    return [h.rstrip("/") + "/.claude"] if h.startswith("/") else []


def _static_deny_globs() -> list[str]:
    """Trees a non-super-admin turn must not mutate that NEVER contain a task
    workspace -- safe for static deny globs. The code dir and the state dir
    (which holds every workspace) are enforced by the hook instead, which
    knows the task's own workspace and exempts it.

    The selfmod worktree roots are here because the worktrees live OUTSIDE
    every other protected prefix: without them the deployed tree is protected
    but a guarded turn could still edit Neo's files through a worktree."""
    repos, _data, homes, webs, _env = _deny_layout()
    roots = list(webs) + ["/etc"]
    roots += [h + "/.claude" for h in homes] + _root_claude()
    roots += [r + "-selfmod" for r in repos]
    roots += [h + "/" + os.path.basename(r) + "-selfmod" for h in homes for r in repos]
    roots += [h + "/echobot-selfmod" for h in homes] + ["/tmp/echo-selfmod"]
    return list(dict.fromkeys(_glob(r) for r in roots))


def _secret_read_globs() -> list[str]:
    """Credentials are not even READABLE on a guarded turn. The PreToolUse
    hook only sees Bash/Edit/Write, so the Read tool has to be denied here
    ("cannot change anything" is worth little if the turn can read the
    tokens that change everything elsewhere)."""
    repos, datas, homes, _webs, envs = _deny_layout()
    out = [_glob(c) for c in _root_claude() + [h + "/.claude" for h in homes]]
    for r in repos + datas:
        out += [_glob(r, "/**/.env"), _glob(r, "/.env")]
    out += [_glob(e, "") for e in envs]
    # Any ``credentials`` directory, anywhere: an install whose creds dir is
    # not configured still refuses the conventional layout (fail closed).
    out.append("//**/credentials/**")
    # A background job's saved values (guard_rules.JOB_SECRETS).
    out += ["//**/job-secrets/**", "//**/.neo-job-secrets/**",
            "//**/.echo-jobs/*/env.json", "//**/.echo-jobs/*/prior_creds.json"]
    return list(dict.fromkeys(out))


STATIC_DENY_GLOBS = _static_deny_globs()
SECRET_READ_GLOBS = _secret_read_globs()


def _cred_globs() -> list[str]:
    """The deployment's credential roots (paths.protected_cred_roots) as deny
    globs. Computed per install so no org's path is spelled out here."""
    try:
        from neo.core.paths import protected_cred_roots
        roots = [str(r).rstrip("/") for r in protected_cred_roots()]
    except Exception:  # noqa: BLE001 - the static globs still apply
        roots = []
    return ["/" + r + "/**" for r in roots if r.startswith("/")]


_MARKER = "echo_guard.marker"  # sibling marker: we only manage what we wrote

# The PreToolUse guard, written into <workspace>/.claude/. Handles BOTH
# Bash (tool_input.command) and Edit/Write/NotebookEdit (tool_input.file_path).
#
# ONE EVALUATION SOURCE (E4.2): the rules themselves live in
# ``neo/core/guard_rules.py``. This hook used to carry its own copy of every
# regex; now the hook file is COMPOSED at install time from guard_rules'
# source plus the driver below, so the external-model tool loop
# (``neo/core/agent_loop``), which imports ``guard_rules.evaluate`` directly,
# enforces byte-for-byte the same policy the Claude runtime does. The compose
# (rather than an import in the hook) keeps the written hook standalone: it
# runs under bare python3 with no sys.path help and keeps evaluating even if
# the repo moves under it.
#
# __WORKSPACE__ / __REQUESTER__ / __TASK__ are replaced at install.
_HOOK_DRIVER = r'''

# ---- PreToolUse hook driver (installed by neo.core.workspace_guard) --------
# Everything above is neo/core/guard_rules.py, composed in verbatim at
# install time. Fail-open posture on infrastructure errors is deliberate and
# long-standing: a broken guard must not kill turns; unknown REQUESTERS (not
# errors) fail closed earlier, in ensure_workspace_guard.
if __name__ == "__main__":
    import json as _json
    import sys as _sys
    try:
        _payload = _json.load(_sys.stdin)
    except Exception:
        _sys.exit(0)  # malformed hook input fails open, as always
    try:
        _why = evaluate(_payload.get("tool_name") or "",
                        _payload.get("tool_input") or {}, "__WORKSPACE__")
    except Exception:
        _sys.exit(0)
    if _why:
        print("Blocked: " + format_denial(_why, requester="__REQUESTER__",
                                          task_number="__TASK__"),
              file=_sys.stderr)
        _sys.exit(2)
    _sys.exit(0)
'''


def _hook_script() -> str:
    """The full hook file: guard_rules' source + the stdin/stderr driver."""
    rules_src = (Path(__file__).resolve().parent / "guard_rules.py").read_text(
        encoding="utf-8")
    return "#!/usr/bin/env python3\n" + rules_src + _HOOK_DRIVER


def _composed_layout() -> dict:
    """This deployment's layout, for the hook's JSON sidecar (the composed
    hook cannot import neo.core.paths; see guard_rules.GUARD_ROOTS_FILE)."""
    try:
        from neo.core import guard_rules
        return guard_rules._paths_layout()
    except Exception:  # noqa: BLE001 - the hook still has its env + generic rules
        return {}


SUPER_ADMIN_ROLES = ("super_admin", "owner")  # "owner" = legacy spelling


# Prepended to a guarded turn's PROMPT by runner.run() — the model must know
# the rules BEFORE it starts, not discover them from a blocked tool call
# after it has already written a lot of code it was never allowed to ship,
# and then end mid-sentence with nothing filed and no answer to the user.
from neo.core.paths import render_paths as _render_paths, venv_python as _venv_python  # noqa: E402

GUARD_PREAMBLE = _render_paths("""\
=== SELF-MOD GUARD ACTIVE (this turn's requester is NOT a super admin) ===
This turn CANNOT modify Neo itself: Neo's code (<<REPO>> and any
worktree of it), the deployed app, nginx/systemd, or credentials. The
runtime hard-blocks those mutations. If the user asks for a change to Neo
(its UI, features, behavior, defaults, infrastructure):
  1. Do NOT start building, and do NOT create a selfmod worktree or branch.
  2. FIRST ASK the user, in your reply, whether to file it as a change
     request for a super admin — describe in one line what you'd file. STOP
     and wait for their answer. (Skip the ask only when they already said
     to file it.)
  3. On yes, file it:
     <<SERVICE_PY>> <<REPO>>/neo/core/self_improve.py \\
       file --requester {requester} --task {task} \\
       --summary '<one line>' --details '<exactly what to change and why>'
     This records the request and notifies the super admins. The user can
     view, edit, or withdraw it under Settings -> Neo change requests.
  4. ALWAYS end your reply with a clear answer: what you filed (its id) and
     that a super admin will review it — or why you filed nothing. Never
     end the turn silently or mid-thought.
Work scoped to the user's OWN data/layout/settings is fine as normal.
=== END SELF-MOD GUARD ===
""").replace("<<SERVICE_PY>>", _venv_python())


# The org switched self-modification off (allow_neo_mods=false). Same hard
# guard, different reason: the requester may well be a super admin, and the
# change-request channel above is for members — there is no "propose to Neo"
# path, so the honest answer is the setting itself.
MODS_OFF_PREAMBLE = """\
=== SELF-MOD GUARD ACTIVE (this organization has Neo self-modification OFF) ===
This turn CANNOT modify Neo itself: its code (any checkout or worktree of
it), the deployed app, nginx/systemd, or credentials — even for a super
admin. The runtime hard-blocks those mutations. If the user asks for a
change to Neo itself, say plainly that self-modification is switched off for
this organization, and that a super admin can turn it on under
Settings > Updates (Let Neo change itself). Do not start building, and do not
create a selfmod worktree or branch.
Work scoped to the user's OWN data/layout/settings is fine as normal.
=== END SELF-MOD GUARD ===
"""


def mods_allowed(store) -> bool:
    """The org's allow_neo_mods (org_config.neo_mods_allowed: pre-Neo installs
    and an unreadable org_kv keep the historical 'allowed'). Never raises."""
    try:
        from neo.core import org_config as _oc
        return bool(_oc.neo_mods_allowed(db=getattr(store, "_base", store)))
    except Exception:  # noqa: BLE001 — guard failure must not kill turns
        log.warning("allow_neo_mods unreadable; keeping historical default",
                    exc_info=True)
        return True


def guard_preamble(requester: str | None, task_number=None, *,
                   store=None) -> str:
    if store is not None and not mods_allowed(store) and \
            requester_is_super_admin(requester, store):
        return MODS_OFF_PREAMBLE
    return GUARD_PREAMBLE.format(
        requester=(requester or "<requester email>"),
        task=(str(task_number) if task_number else "<task number>"),
    )


def requester_role(requester_email: str | None, store) -> str | None:
    """The requester's users-table role, or None when it cannot be read.

    Two answers:
      * a role string ("super_admin" / "member" / …) — a KNOWN user;
      * None — NO identity, unknown email, empty role, or an unreadable
        store. Every caller must treat None as its most-restricted outcome
        (fail closed): here that means "not a super admin"; in agent_loop it
        means NO tools.

    An EMPTY identity is None, never "super_admin". Something can
    lose the identity on the way in (a Slack workflow/webhook @mention with no
    ``user`` field), and that must never give an unrestricted turn. The
    primary user is resolved to their real email (``turn_requester`` maps the
    legacy author via ``primary_identity``), so
    the role comes from the users table like everyone else's.
    """
    email = (requester_email or "").strip().lower()
    if not email:
        return None
    try:
        base = store._base if hasattr(store, "_base") else store
        u = base.get_user(email)
    except Exception:  # noqa: BLE001 — store hiccup: don't grant power on error
        return None
    if not u:
        return None
    return (u.get("role") or "").strip().lower() or None


def requester_is_super_admin(requester_email: str | None, store) -> bool:
    """True when the turn's requester holds the SUPER ADMIN role.

    No identity or an unknown email → NOT a super admin (fail closed)."""
    return (requester_role(requester_email, store) or "") in SUPER_ADMIN_ROLES


# Back-compat alias (wired call sites predate the rename).
requester_is_owner = requester_is_super_admin


# Thread rows mirrored in from a chat channel. Their ``author`` is DISPLAY
# TEXT the sender controls (a Slack real/display name, a Teams users-table
# name), never a verified identity, so a non-email author from one of these
# sources must not fall back to the task OWNER: a
# display name must never be read as the thread owner's identity.
CHANNEL_MIRROR_SOURCES = ("slack", "teams")
# Prefix for a requester we could not verify. Never a users-table key, so
# requester_role() answers None and every caller takes its restricted path.
UNVERIFIED_PREFIX = "unverified:"
# The legacy author literal for the primary user (pre-identity rows and the
# Slack/Teams owner mirror). turn_requester reads it as primary semantics.
from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR  # noqa: E402,F401
# Author literals with special meaning to turn_requester / the thread UI.
RESERVED_AUTHORS = (LEGACY_PRIMARY_AUTHOR, "echo", "vulcan", "reminder")


# The author Neo stamps on every machine-opened turn row: fired reminders,
# detach finish/start-check wakes, continuations, edit/access/browser wakes.
# Never a person; the human it acts for is the row's ``principal``.
MACHINE_AUTHOR = "reminder"


def is_machine_author(author: str | None) -> bool:
    """True for a row Neo wrote to open a turn on its own: a fired reminder /
    wake ("reminder") or a cross-task agent post ("task:<n>"). Such a row's
    author is never the requester."""
    a = (author or "").strip().lower()
    return a == MACHINE_AUTHOR or (a.startswith("task:") and a[5:].isdigit())


def safe_channel_author(name: str | None, fallback_id: str | None) -> str:
    """Display text from a chat channel, made safe to store as a NON-OWNER's
    ``author``. A name that spells a reserved literal (the legacy author label means the primary
    user), looks like an email, or names another task is replaced by a tagged
    id, so nobody can become the owner by choosing their Slack display name."""
    n = (name or "").strip()
    low = n.lower()
    if (not n or "@" in n or low in RESERVED_AUTHORS
            or low.startswith(("task:", UNVERIFIED_PREFIX))):
        fid = (fallback_id or "").strip().replace("@", "_at_") or "unknown"
        return f"user-{fid}"
    return n


def primary_identity(store, task: dict | None = None) -> str | None:
    """The EMAIL behind the legacy primary-user author (the legacy author label rows): the
    configured primary user (NEO_PRIMARY_USER / org_kv primary_user_email),
    else the task's owner. None when neither is known — and None is
    restricted, so a box with no primary configured fails CLOSED rather than
    reading a missing identity as super admin."""
    try:
        from neo.core import org_config as _oc
        base = store._base if hasattr(store, "_base") else store
        email = (_oc.primary_user_email(db=base) or "").strip().lower()
        if email:
            try:
                return (base.resolve_alias(email) or email).strip().lower()
            except Exception:  # noqa: BLE001 — alias map is best-effort
                return email
    except Exception:  # noqa: BLE001 — unreadable config: fall to the owner
        pass
    return ((task or {}).get("owner_email") or "").strip().lower() or None


def turn_requester(store, task: dict) -> str | None:
    """WHO is asking for the current turn: the author of the newest human
    message on the task (real emails since the author-identity fix). Legacy
    the legacy author label rows mean the primary user, resolved to an email by
    ``primary_identity`` (None, i.e. restricted, when unknown). Display
    -name authors on Slack/Teams mirror rows are NOT identities and fail
    closed (``unverified:<name>``). A machine row
    ("reminder", "task:<n>") is never the requester itself: its
    ``principal`` column, when Neo set one, names the human it acts for;
    otherwise it is SKIPPED and the walk continues to the newest human
    message. Only a thread with no human message at all falls back to the
    task owner — the older behavior.

    An email author is ALIAS-MAPPED to their
    canonical address (user_aliases via Store.resolve_alias) before the role
    lookup — otherwise a teammate writing as e.g. alias@example.com would
    fail the users-table lookup and be gated as a stranger despite being
    primary@example.com. Best-effort: no alias row → the email stands as-is."""
    try:
        base = store._base if hasattr(store, "_base") else store
        for m in reversed(base.list_vulcan_messages(int(task["task_number"]))):
            a = (m.get("author") or "").strip().lower()
            if not a or a in ("echo", "vulcan"):
                continue
            if (m.get("kind") or "message") != "message":
                continue
            if a == LEGACY_PRIMARY_AUTHOR:
                # The primary user, by their REAL email — never a bare None,
                # which no longer means super admin.
                return primary_identity(store, task)
            if "@" in a:
                try:
                    return (base.resolve_alias(a) or a).strip().lower()
                except Exception:  # noqa: BLE001 — alias map is best-effort
                    return a
            if (m.get("source") or "").strip().lower() in CHANNEL_MIRROR_SOURCES:
                # A channel display name is not an identity: fail CLOSED
                # rather than hand the turn the owner's role.
                return UNVERIFIED_PREFIX + a
            if is_machine_author(a):
                # A machine row (fired reminder / detach wake / continuation
                # "reminder", cross-task agent post "task:<n>") is never a
                # person. When Neo stamped WHO it acts for in the
                # row's ``principal`` column, that human is the requester;
                # a principal that is not an email fails CLOSED. Without one
                # it never moves who the requester is: keep walking back to
                # the newest HUMAN message.
                p = (m.get("principal") or "").strip().lower()
                if p:
                    if "@" not in p:
                        return UNVERIFIED_PREFIX + p
                    try:
                        return (base.resolve_alias(p) or p).strip().lower()
                    except Exception:  # noqa: BLE001
                        return p
                continue
            break  # an unrecognised literal → owner fallback (unchanged)
    except Exception:  # noqa: BLE001
        pass
    return (task.get("owner_email") or "").strip().lower() or None


def _write_app_lock(ws: Path, store, task_number, subject) -> None:
    """App-bound thread (Ask Neo): when this turn's requester can
    see the bound app but not manage it, write the lock guard_rules enforces
    (APP_LOCK_FILE). Otherwise make sure no stale lock is left behind — the
    same workspace serves every requester in a shared thread.

    Fails CLOSED: if the binding exists but the lock cannot be computed, a
    lock naming the slug is still written (lock_for itself treats an unknown
    can_manage as locked)."""
    from neo.core.guard_rules import APP_LOCK_FILE
    target = f".claude/{APP_LOCK_FILE}"
    lock = None
    if task_number:
        try:
            from neo.domain import app_threads
            lock = app_threads.lock_for(store, task_number, subject or "")
        except Exception:  # noqa: BLE001
            log.warning("app lock: could not evaluate task=%s; locking", task_number,
                        exc_info=True)
            try:
                from neo.domain import app_threads
                b = app_threads.binding(store, task_number)
                lock = {"slugs": [b["slug"]], "paths": []} if b else None
            except Exception:  # noqa: BLE001
                lock = None
    if lock:
        safe_files.write_text(ws, target, json.dumps(
            {"slugs": [lock["slug"]] if "slug" in lock else lock.get("slugs", []),
             "paths": lock.get("paths", [])}))
        log.info("workspace guard: app lock on %s for requester=%s task=%s",
                 lock.get("slug") or lock.get("slugs"), subject, task_number)
    else:
        safe_files.remove(ws, target)


def ensure_workspace_guard(
    workspace, *, owner_email, store, requester_email: str | None = None,
    task_number=None,
) -> bool:
    """Install (non-super-admin requester) or remove (super-admin requester)
    the deny settings for this workspace. ``requester_email`` wins over
    ``owner_email`` when provided — pass ``turn_requester(store, task)`` at
    turn spawn. Returns True when the guard is ACTIVE. Never raises."""
    try:
        ws = Path(workspace)
        cdir = ws / ".claude"
        marker = cdir / _MARKER
        guard_py = cdir / "echo_guard.py"

        subject = requester_email if requester_email is not None else owner_email
        if requester_is_super_admin(subject, store) and mods_allowed(store):
            # Only remove what WE wrote (marker present) — never clobber a
            # hand-authored settings file.
            if marker.exists():
                for name in ("settings.json", "echo_guard.py", "echo_guard_roots.json",
                             "echo_guard_apps.json", _MARKER):
                    safe_files.remove(ws, f".claude/{name}")
            # Log the STAND-DOWN too, not just the restrict. Without this the
            # unrestricted path is silent, and "correctly recognised a super
            # admin" is indistinguishable in the journal from "the wiring never
            # ran" or "it errored and failed open" — which is exactly the
            # question when auditing a self-modification turn.
            log.info("workspace guard STOOD DOWN for %s (requester=%s is a "
                     "super admin — self-modification allowed)", ws,
                     subject)
            return False

        ws.mkdir(parents=True, exist_ok=True)
        safe_files.write_text(
            ws, ".claude/echo_guard.py",
            _hook_script().replace("__WORKSPACE__", str(ws.resolve()))
                         .replace("__REQUESTER__", subject or "<requester email>")
                         .replace("__TASK__",
                                  str(task_number) if task_number else "<task number>"),
            mode=0o755,
        )
        from neo.core.guard_rules import GUARD_ROOTS_FILE
        safe_files.write_text(ws, f".claude/{GUARD_ROOTS_FILE}", json.dumps(_composed_layout()))
        _write_app_lock(ws, store, task_number, subject)
        deny = []
        cred = _cred_globs()
        for g in STATIC_DENY_GLOBS + cred:
            deny += [f"Edit({g})", f"Write({g})", f"NotebookEdit({g})"]
        for g in SECRET_READ_GLOBS + cred:
            deny += [f"Read({g})", f"Edit({g})", f"Write({g})"]
        deny += ["Bash(sudo:*)", "Bash(systemctl:*)", "Bash(service:*)",
                 "Bash(git worktree:*)"]
        hook = {"type": "command", "command": f"python3 {guard_py}"}
        safe_files.write_text(ws, ".claude/settings.json", json.dumps({
            "permissions": {"deny": deny},
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Bash", "hooks": [hook]},
                    # Repo-tree Edit/Write enforcement lives here (not in the
                    # deny globs) so the task's own workspace stays writable.
                    {"matcher": "Edit|Write|NotebookEdit", "hooks": [hook]},
                ],
            },
        }, indent=2))
        safe_files.write_text(ws, f".claude/{_MARKER}", "managed by neo/core/workspace_guard.py\n")
        log.info("workspace guard ACTIVE for %s (requester=%s%s)", ws, subject,
                 "" if mods_allowed(store) else "; allow_neo_mods is OFF")
        return True
    except Exception as e:  # noqa: BLE001 — guard failure must not kill turns
        log.warning("workspace guard setup failed ws=%s err=%s", workspace, e)
        return False


# ---------------------------------------------------------------------------
# Tripwire — the part that does not depend on the model's cooperation
# ---------------------------------------------------------------------------
#
# The hook above is a GUARDRAIL. It stops the ordinary path (cut a
# worktree, edit files there) and it tells the model
# what to do instead. It is not a boundary, because a turn may legitimately
# write a script into its own workspace and then run it.
#
# So every guarded turn is also SAMPLED: what Neo's tree, the deployed app
# and the neo-* units look like before it starts, and again when it ends. Any
# drift is logged at ERROR and pushed to the super admins. Detection is not
# prevention, but it turns "a member silently edited Neo" into an alert with
# a diff.
#
# The real boundary is a read-only mount for the session worker; that needs
# root and a DB relocation, and is written up in tools/README-readonly-tree.md.

from neo.core import paths as _paths  # noqa: E402

TRIPWIRE_REPO = str(_paths.deployed_repo())
TRIPWIRE_APP = str(_paths.web_root())
TRIPWIRE_UNITS = "/etc/systemd/system"


def _digest(parts) -> str:
    import hashlib

    return hashlib.sha256("|".join(parts).encode("utf-8", "replace")).hexdigest()[:16]


def tree_fingerprint() -> dict:
    """A cheap (~30ms) snapshot of everything a guarded turn must not change.

    Tracked-file drift only for the repo: untracked scratch (task attachments,
    logs, build output) is normal and would cry wolf every turn.
    """
    import glob
    import os
    import subprocess

    fp: dict = {}
    try:
        fp["head"] = subprocess.run(
            ["git", "-C", TRIPWIRE_REPO, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=20).stdout.strip()
        fp["branch"] = subprocess.run(
            ["git", "-C", TRIPWIRE_REPO, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=20).stdout.strip()
        fp["worktree"] = _digest([subprocess.run(
            ["git", "-C", TRIPWIRE_REPO, "status", "--porcelain",
             "--untracked-files=no"],
            capture_output=True, text=True, timeout=60).stdout])
    except Exception:  # noqa: BLE001 — a tripwire must never break a turn
        log.debug("tripwire: repo sample failed", exc_info=True)
    for key, patterns in (("units", (os.path.join(TRIPWIRE_UNITS, "neo-*"),)),
                          ("app", (os.path.join(TRIPWIRE_APP, "*"),))):
        try:
            fp[key] = _digest([
                f"{p}:{os.path.getsize(p)}:{int(os.path.getmtime(p))}"
                for p in sorted(q for pat in patterns for q in glob.glob(pat))
                if os.path.isfile(p)])
        except Exception:  # noqa: BLE001
            log.debug("tripwire: %s sample failed", key, exc_info=True)
    return fp


_TRIPWIRE_LABEL = {
    "head": "the deployed commit moved",
    "branch": "the deployed BRANCH changed",
    "worktree": f"tracked files in {TRIPWIRE_REPO} were modified",
    "units": "a neo-* systemd unit changed",
    "app": f"the deployed web app ({TRIPWIRE_APP}) changed",
}


def fingerprint_delta(before: dict, after: dict) -> list[str]:
    """Human-readable list of what moved between two samples. Keys missing
    from either side are ignored — a sample that could not be taken is not
    evidence of a change."""
    out = []
    for k, label in _TRIPWIRE_LABEL.items():
        b, a = (before or {}).get(k), (after or {}).get(k)
        if b is not None and a is not None and b != a:
            out.append(f"{label} ({b} -> {a})")
    return out
