"""Configuration from the environment — ``NEO_<X>`` first, legacy ``ECHO_<X>`` second.

The product is Neo; its settings were named ``ECHO_*`` for most of its life
and every live ``.env`` / unit still says so. Code reads a setting through
:func:`setting` by its bare name, so an operator may rename ``ECHO_FOO`` to
``NEO_FOO`` at any time (or never) without a code change:

    from neo.core.config import setting
    setting("PROMOTE_SUITES_ON", "local")   # NEO_PROMOTE_SUITES_ON, else ECHO_PROMOTE_SUITES_ON, else "local"

Semantics are exactly ``os.environ.get``'s: a name that is SET (even to "")
wins, so ``NEO_FOO=`` deliberately blanks a legacy ``ECHO_FOO``.

Code that holds a FULL legacy name (``FLAG = "ECHO_TURN_USERS"``) reads it
with :func:`env_get`, which accepts ``ECHO_X`` / ``NEO_X`` / ``X`` alike and
applies the same NEO_-first rule — optionally against a mapping other than
``os.environ`` (a child env being built, a parsed unit file).

Code that WRITES a child's environment uses :func:`stamp_env` /
:func:`pop_env`: the ``NEO_`` name is canonical and the ``ECHO_`` twin is
written as a MIRROR so a child still running pre-rename code (a live session,
a detached job, a saved org skill) keeps reading what it expects.
MIRROR (lane neoenv): drop the ECHO_ mirror once nothing reads
the legacy spelling — not before ``MIRROR_REMOVE_AFTER``.

Not routed through here, on purpose: ``env_guard`` (its one escape hatch,
``ECHO_ALLOW_TEST_SEND``, must not gain a second spelling).

Modules that must stay stdlib-only (the autorecord ``sitecustomize``, the
PreToolUse hooks run as bare scripts, the app sandbox harness) carry a
four-line copy of :func:`env_get` instead of importing this one; the parity
test in ``neo/web/tests/test_neo_env_rename.py`` holds every copy to it.
"""
from __future__ import annotations

import os
from typing import Mapping, MutableMapping, overload

PREFIX = "NEO_"
LEGACY_PREFIX = "ECHO_"
# MIRROR (lane neoenv): the ECHO_ twin written by stamp_env may be dropped
# after this date, once a grep for live ECHO_ readers comes back empty.
MIRROR_REMOVE_AFTER = "2027-02-28"


@overload
def setting(name: str) -> str | None: ...
@overload
def setting(name: str, default: str) -> str: ...
def setting(name, default=None):
    """``NEO_<name>`` if set, else ``ECHO_<name>``, else ``default``."""
    new = PREFIX + name
    if new in os.environ:
        return os.environ[new]
    return os.environ.get(LEGACY_PREFIX + name, default)


# The OSS default deploy branch is "main".
# A deployment whose trunk has another name says so in NEO_DEPLOY_BRANCH, or
# in the box-local file deploy/DEPLOY_BRANCH (excluded from every release
# export, see neo/release/EXCLUDE). Stdlib copies of this live in
# tools/neo_promote.py, tools/tree_drift.py and the shell tools.
DEFAULT_DEPLOY_BRANCH = "main"
DEPLOY_BRANCH_FILE = os.path.join("deploy", "DEPLOY_BRANCH")
_BRANCH_RE = r"[A-Za-z0-9._/-]{1,200}"


def deploy_branch(repo: str | None = None) -> str:
    """NEO_DEPLOY_BRANCH / ECHO_DEPLOY_BRANCH, else the repo's
    deploy/DEPLOY_BRANCH, else "main"."""
    import re
    v = (setting("DEPLOY_BRANCH") or "").strip()
    if v:
        return v
    root = repo or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    try:
        with open(os.path.join(root, DEPLOY_BRANCH_FILE), encoding="utf-8") as f:
            line = (f.readline() or "").strip()
        if re.fullmatch(_BRANCH_RE, line) and ".." not in line:
            return line
    except OSError:
        pass
    return DEFAULT_DEPLOY_BRANCH


def deploy_branches(repo: str | None = None) -> tuple[str, ...]:
    """Branches a deployed box may sit on: NEO_DEPLOY_BRANCHES if set, else
    the deploy branch plus "main"."""
    raw = setting("DEPLOY_BRANCHES")
    if raw is None or not raw.strip():
        raw = f"{deploy_branch(repo)},{DEFAULT_DEPLOY_BRANCH}"
    out: list[str] = []
    for b in raw.split(","):
        b = b.strip()
        if b and b not in out:
            out.append(b)
    return tuple(out)


def setting_is_set(name: str) -> bool:
    """True when either spelling of the setting is present."""
    return (PREFIX + name) in os.environ or (LEGACY_PREFIX + name) in os.environ


def bare(name: str) -> str:
    """``ECHO_X`` / ``NEO_X`` / ``X`` → ``X``."""
    for p in (PREFIX, LEGACY_PREFIX):
        if name.startswith(p):
            return name[len(p):]
    return name


def neo_name(name: str) -> str:
    """The canonical spelling: ``ECHO_X`` → ``NEO_X``."""
    return PREFIX + bare(name)


def legacy_name(name: str) -> str:
    """The legacy spelling: ``NEO_X`` → ``ECHO_X``."""
    return LEGACY_PREFIX + bare(name)


def env_get(name: str, default=None, environ: Mapping[str, str] | None = None):
    """:func:`setting` for a full name, against ``environ`` (default os.environ).

    ``env_get("ECHO_X")`` == ``env_get("NEO_X")`` == ``setting("X")``.
    A bare name that itself starts with ``NEO_`` (``ECHO_NEO_CHECKPOINT``'s
    ``NEO_CHECKPOINT``) is read as already-prefixed — pass the full
    ``ECHO_NEO_CHECKPOINT`` / ``NEO_NEO_CHECKPOINT``, or use ``setting()``.
    """
    e = os.environ if environ is None else environ
    b = bare(name)
    new = PREFIX + b
    if new in e:
        return e[new]
    return e.get(LEGACY_PREFIX + b, default)


def env_is_set(name: str, environ: Mapping[str, str] | None = None) -> bool:
    e = os.environ if environ is None else environ
    b = bare(name)
    return (PREFIX + b) in e or (LEGACY_PREFIX + b) in e


def stamp_env(env: MutableMapping[str, str], name: str, value: str) -> MutableMapping[str, str]:
    """Write ``NEO_<name>`` (canonical) AND ``ECHO_<name>`` (mirror) into ``env``.

    MIRROR (lane neoenv): the ECHO_ write keeps pre-rename
    readers in children working; remove after MIRROR_REMOVE_AFTER.
    """
    env[neo_name(name)] = value
    env[legacy_name(name)] = value
    return env


def stamp_env_default(env: MutableMapping[str, str], name: str, value: str) -> MutableMapping[str, str]:
    """:func:`stamp_env` unless either spelling is already present — then
    mirror whatever is there into both, so the pair never disagrees."""
    if env_is_set(name, env):
        return stamp_env(env, name, env_get(name, environ=env))
    return stamp_env(env, name, value)


def pop_env(env: MutableMapping[str, str], name: str, default=None):
    """Remove both spellings from ``env``; return what :func:`env_get` saw."""
    v = env_get(name, default, env)
    env.pop(neo_name(name), None)
    env.pop(legacy_name(name), None)
    return v


def env_pair(name: str, value: str) -> dict[str, str]:
    """``{"NEO_<name>": value, "ECHO_<name>": value}`` for ``{**env, **pair}``."""
    return {neo_name(name): value, legacy_name(name): value}


_EPHEMERAL_SECRET: str | None = None


def signing_secret() -> str:
    """The instance's token-signing secret (``VULCAN_SESSION_SECRET``), read
    at call time.

    With none configured this returns a random per-process secret, never a
    constant: until recently five signers fell back to the literal
    "dev-insecure" (approvals to "echo-approval-dev-secret-change-me"), so a
    box missing the env line signed attachment links, app-UI viewer tokens
    and approval links with a key anyone can read in the source. A random
    fallback only costs dev boxes their links across restarts; prod already
    refuses to boot without the secret (neo/web/app.py).
    """
    global _EPHEMERAL_SECRET
    s = (os.environ.get("VULCAN_SESSION_SECRET") or "").strip()
    if s:
        return s
    if _EPHEMERAL_SECRET is None:
        import secrets as _secrets
        _EPHEMERAL_SECRET = _secrets.token_urlsafe(48)
    return _EPHEMERAL_SECRET
