"""Changing Neo's own code from a turn, without the turn holding the service account.

A turn runs under its own Linux account and cannot write Neo's code, its git
history or its database, a super admin's turn included. It edits a private copy
in its workspace (``tools/selfmod_submit.py``) and sends the resulting diff here,
as one more held request (``neo/core/service_send.py``):

* only a super admin's turn may ask, and only while Settings allows changes;
* the person sees the whole diff and says yes to exactly that;
* then, and not before, the service applies the frozen diff in a worktree of its
  own and starts ``tools/selfmod_ship.py``, which tests it, commits it and posts
  the usual "Approve & ship" card.

The yes comes first because testing a change runs it, under the service's
account and next to its keys.
"""
from __future__ import annotations

import os
import re
import secrets
import shlex
import sys
import time
from pathlib import Path

from neo.core.service_send import (NotSent, Prepared, ReadPath, Refused, SendPath,
                                   register, register_read)

PATH = "neo.change"
_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,60}$")
_DATED = re.compile(r"\d{4}-\d{2}-\d{2}$")
_TRAILER = re.compile(r"^\s*(authorized-by|agent|agent-operator|platform-service|co-authored-by)\s*:", re.I)
_LOG_TAIL = 20000


def _tools():
    """``(neo_promote, neo_localmods)`` of the running tree."""
    from neo.core.paths import deployed_repo
    for p in (str(deployed_repo()), str(deployed_repo() / "tools")):
        if p not in sys.path:
            sys.path.insert(0, p)
    import neo_localmods
    import neo_promote
    return neo_promote, neo_localmods


def _may(store, who: str) -> None:
    from neo.core import org_config
    promote, _ = _tools()
    try:
        ok = bool(who) and promote._is_super_admin(who)
        on = org_config.neo_mods_allowed(db=getattr(store, "_base", store))
    except Exception:  # noqa: BLE001 — a role that cannot be read is not one
        raise Refused("role_unknown", "Neo could not check who is asking.", 503) from None
    if not ok:
        raise Refused("super_admin_required", "Only a super admin can change Neo's own code.", 403)
    if not on:
        raise Refused("changes_off", "Changes to Neo's own code are switched off in Settings.", 403)


# Plain names only: they are shown to a person and written into a script.
_HEADER = re.compile(r"diff --git a/([A-Za-z0-9._/@+-]+) b/([A-Za-z0-9._/@+-]+)")


def patch_paths(patch: str) -> list[str]:
    """Every path a git diff names, on either side. Refuses one it cannot read
    plainly: a path that is hidden from the check must not reach ``git apply``."""
    out: set[str] = set()
    for ln in patch.splitlines():
        if ln.startswith("diff --git "):
            m = _HEADER.fullmatch(ln)
            if not m:
                raise Refused("bad_patch", "A file name in the change has spaces, quotes or "
                                           "special characters. Rename it.")
            out.update(m.groups())
    for p in out:
        if p.startswith("/") or ".." in p.split("/") or "\\" in p:
            raise Refused("bad_patch", f"The change names a file outside Neo's code: {p}")
    if not out:
        raise Refused("bad_patch", "There is no change in this request.")
    return sorted(out)


# Lines of a diff that name a file. git apply believes these, so each has to name
# a path the "diff --git" lines already showed.
_NAMES = re.compile(r"^(--- |\+\+\+ |rename from |rename to |copy from |copy to )(.*)$")


def _check_names(patch: str) -> None:
    old = new = None                              # the file the last header showed
    left = [0, 0]
    for ln in patch.splitlines():
        if left[0] > 0 or left[1] > 0:           # inside a hunk: file text, not names
            if ln[:1] in ("-", " ", ""):
                left[0] -= 1
            if ln[:1] in ("+", " ", ""):
                left[1] -= 1
            continue
        if ln.startswith("diff --git "):
            old, new = _HEADER.fullmatch(ln).groups()
            continue
        if ln.startswith("GIT binary patch"):
            raise Refused("binary", "The change has a file that is not text. A person cannot "
                                    "read that in the question, so it has to go in another way.")
        m = re.match(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", ln)
        if m:
            left = [int(m[1] or 1), int(m[2] or 1)]
            continue
        m = _NAMES.match(ln)
        if m:
            kind, name = m[1], m[2].split("\t")[0]
            ok = {"--- ": (f"a/{old}", "/dev/null"), "+++ ": (f"b/{new}", "/dev/null"),
                  "rename from ": (old,), "copy from ": (old,)}.get(kind, (new,))
            if old is None or name not in ok:
                raise Refused("bad_patch", "The change names a file in a way Neo cannot check.")
        elif re.match(r"^(?:new file|new|deleted file|old) mode (120000|160000)", ln):
            raise Refused("bad_patch", "The change adds a link. Links are not taken.")


def _prepare(caller, request, files):
    who = (caller.requester or "").strip().lower()
    _may(caller.store, who)
    if not caller.task_number:
        raise Refused("no_task", "This only works inside a task.")
    name = str(request.get("name") or "").strip()
    message = str(request.get("message") or "").strip()
    patch = str(request.get("patch") or "")
    if not _SLUG.match(name) or _DATED.search(name):
        raise Refused("bad_name", "The name must be short: lowercase letters, digits and dashes, no date.")
    if not message or len(message) > 300 or len(message.splitlines()) != 1 or _TRAILER.match(message):
        raise Refused("bad_message", "Say in one line what the change fixes.")
    if files:
        raise Refused("bad_patch", "Send the change as a diff, without files.")
    if "\r" in patch or "\0" in patch or any(c in patch for c in "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"):
        raise Refused("bad_patch", "The change has characters that hide line ends.")
    paths = patch_paths(patch)
    _check_names(patch)
    _, mods = _tools()
    bad = sorted(set(mods.protected_paths(paths)) | {p for p in paths if mods.release_only(p)})
    if bad:
        raise Refused("protected", "These files only change with a signed Neo release: "
                      + ", ".join(bad[:8]))
    return Prepared(account="Neo on this server", recipients=["Everyone who uses this Neo"],
                    content={"name": name, "message": message, "patch": patch},
                    show=[("What it fixes", message), ("Name", name), ("Files", "\n".join(paths)),
                          ("The change", patch)],
                    title="Change Neo's own code: test it and prepare it for shipping")


def _dir() -> Path:
    from neo.core.paths import data
    d = Path(data()) / "promote" / "changes"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def log_file(name: str) -> Path:
    return _dir() / f"{name}.log"


def _script(patch: Path, paths: list[str]) -> str:
    """Applies the change, then asks git which files moved: exactly those the person
    was shown, none a link. The check above reads the diff, this one what git did."""
    want = " ".join(shlex.quote(p) for p in paths)
    return ("#!/usr/bin/env bash\nset -euo pipefail\ncd \"$WORKTREE\"\n"
            f"git apply --index --whitespace=nowarn {shlex.quote(str(patch))}\n"
            f"shown=$(printf '%s\\n' {want} | LC_ALL=C sort -u)\n"
            "raw=$(git -c core.quotePath=true diff --cached --raw --no-renames HEAD)\n"
            "moved=$(printf '%s\\n' \"$raw\" | cut -f2- | LC_ALL=C sort -u)\n"
            "[ \"$moved\" = \"$shown\" ] || { echo 'The change touches other files than the person "
            "was shown.' >&2; exit 1; }\n"
            "if printf '%s\\n' \"$raw\" | grep -qE '^:[0-7]+ (120000|160000) '; then\n"
            "  echo 'The change adds a link.' >&2; exit 1\nfi\n")


def _perform(held):
    who = held.requester
    try:
        _may(held.store, who)
    except Refused as e:
        raise NotSent(str(e)) from None
    from neo.core.paths import deployed_repo, venv_python
    from neo.web.routes import selfmod
    c, d = held.content, _dir()
    stem = f"{c['name']}-{int(time.time())}-{secrets.token_hex(3)}"
    patch, script = d / f"{stem}.patch", d / f"{stem}.sh"
    for p, text in ((patch, c["patch"] if c["patch"].endswith("\n") else c["patch"] + "\n"),
                    (script, _script(patch, patch_paths(c["patch"])))):
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
    argv = ["bash", "-c", 'log="$1"; shift; exec "$@" >"$log" 2>&1', "neo-change",
            str(log_file(c["name"])), str(venv_python()),
            str(deployed_repo() / "tools" / "selfmod_ship.py"),
            f"--name={c['name']}", f"--authorized-by={who}", f"--task={int(held.task_number)}",
            f"--patch-script={script}", f"--message={c['message']}"]
    selfmod._launch_engine(argv, unit=f"neo-change-{stem}")
    return {"started": True, "name": c["name"],
            "next": "Neo tests it now. The Approve & ship card comes into this task when it passes; "
                    f"see how it goes with: selfmod_submit.py status {c['name']}"}


def _status(caller, args):
    _may(caller.store, (caller.requester or "").strip().lower())
    name = str(args.get("name") or "")
    if not _SLUG.match(name):
        raise Refused("bad_name", "Which change? Give its name.")
    try:
        text = log_file(name).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"found": False}
    return {"found": True, "log": text[-_LOG_TAIL:]}


register(SendPath(PATH, _prepare, _perform))
register_read(ReadPath("neo.change_status", _status))
