"""Make every attachment a reply links to actually exist, BEFORE it is stored.

Avery ("fifth time I'm asking"): inline images in chat
rendered as small broken "?" chips. The image route, auth, CSP and renderer
were all fine. Every broken chip was a 404: the reply linked
``/api/tasks/<N>/attachments/<file>`` for a file that was NOT in that task's
``attachments/`` directory. nginx, 14 days, 15 distinct broken images:

  - never written anywhere (most): the agent described a screenshot it had not
    saved (for example hv_phone.png / hv_desk.png);
  - written somewhere else in the workspace (the workspace root);
  - written to ``attachments/<subdir>/``: the route serves
    a bare basename only, so a link with a slash can never resolve.

Nothing checked, so the thread recorded a picture that was not there. This
runs over a reply's text on the way into the store and, for each link to THIS
task's attachments:

  1. file present in attachments/ (or slack_attachments/)  -> unchanged;
  2. a subdir path that exists under attachments/           -> copied up to
     attachments/<basename>, link rewritten to the flat name;
  3. a file of that basename elsewhere in the task workspace -> copied into
     attachments/ (newest match wins);
  4. otherwise -> replaced by a VISIBLE note, "(image missing: name)", so a
     reader sees the claim failed instead of a silent broken chip.

Links to OTHER tasks' attachments are left alone (different scope). Fails open:
any error returns the text unchanged.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
from pathlib import Path
from urllib.parse import unquote

from neo.core import safe_files

log = logging.getLogger(__name__)

# ![alt](url "title") or [text](url "title"), url optionally <wrapped> and
# optionally absolute on our own host.
_MD_LINK = re.compile(
    r"(?P<bang>!?)\[(?P<label>[^\]\n]*)\]\(\s*<?"
    r"(?P<url>(?:https?://[^/\s)>]+)?/api/tasks/(?P<tn>\d+)/attachments/"
    r"(?P<name>[^)\s?#>]+)(?P<rest>[?#][^)\s>]*)?)"
    r">?(?P<title>\s+\"[^\"\n]*\")?\s*\)"
)

_SERVED_DIRS = ("attachments", "slack_attachments")
_SKIP_DIRS = {
    "node_modules", ".git", ".venv", "venv", "__pycache__", ".cache",
    ".npm", ".claude", "site-packages",
}
_MAX_WALK_ENTRIES = 20000
_MAX_DEPTH = 6
_MAX_COPY_BYTES = 200 * 1024 * 1024
_IMG_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".heic", ".avif", ".bmp"}


def _served(ws: Path, base: str) -> bool:
    for sub in _SERVED_DIRS:
        try:
            safe_files.open_read(ws / sub / base).close()
            return True
        except OSError:
            continue
    return False


def _inside(root: Path, cand: Path) -> bool:
    try:
        root_r, cand_r = root.resolve(), cand.resolve()
    except OSError:
        return False
    return os.path.commonpath([str(root_r), str(cand_r)]) == str(root_r)


def _find_in_workspace(ws: Path, base: str) -> Path | None:
    """Newest regular file named ``base`` under the workspace (bounded walk,
    symlinks not followed, never outside the workspace)."""
    best: tuple[float, Path] | None = None
    seen = 0
    root_depth = len(ws.parts)
    for dirpath, dirnames, filenames in os.walk(ws, followlinks=False):
        seen += len(dirnames) + len(filenames)
        if seen > _MAX_WALK_ENTRIES:
            break
        dp = Path(dirpath)
        if len(dp.parts) - root_depth >= _MAX_DEPTH:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        if base in filenames:
            cand = dp / base
            try:
                if cand.is_symlink() or not cand.is_file() or not _inside(ws, cand):
                    continue
                st = cand.stat()
            except OSError:
                continue
            if st.st_size > _MAX_COPY_BYTES:
                continue
            if best is None or st.st_mtime > best[0]:
                best = (st.st_mtime, cand)
    return best[1] if best else None


def _copy_in(src: Path, adir: Path, base: str) -> str | None:
    """Copy ``src`` to attachments/<base>; on a name clash with DIFFERENT
    bytes, use '<parent>-<base>'. Returns the served name or None."""
    with safe_files.open_read(src) as fh, safe_files.pinned(adir, make=True) as d:
        if os.path.lexists(d / base):
            try:
                with safe_files.open_read(adir / base) as had:
                    if had.read() == fh.read():
                        return base
            except OSError:
                return None
            fh.seek(0)
            base = f"{src.parent.name}-{base}"
            if os.path.lexists(d / base):
                return base if _served(adir.parent, base) else None
        st = os.fstat(fh.fileno())
        with open(d / base, "xb") as out:
            shutil.copyfileobj(fh, out)
            out.flush()
            os.utime(out.fileno(), ns=(st.st_atime_ns, st.st_mtime_ns))
    return base


def resolve(text: str, task_number: int | str, workspace: Path | str | None) -> str:
    """``text`` with every link to this task's attachments either made real
    or replaced by a visible missing-file note. Fails open."""
    if not text or "/attachments/" not in text or workspace is None:
        return text
    try:
        tn = int(task_number)
        ws = Path(workspace)
        if not ws.is_dir():
            return text
    except Exception:  # noqa: BLE001
        return text
    adir = ws / "attachments"
    cache: dict[str, str | None] = {}

    def _resolve_name(raw: str) -> str | None:
        """Served basename for ``raw`` (maybe after a copy), or None."""
        if raw in cache:
            return cache[raw]
        out: str | None = None
        name = unquote(raw).replace("\\", "/")
        base = os.path.basename(name)
        if base and base not in (".", "..") and ".." not in name.split("/"):
            if "/" not in name and _served(ws, base):
                out = base
            else:
                src: Path | None = None
                if "/" in name:
                    cand = adir / name
                    if cand.is_file() and not cand.is_symlink() and _inside(adir, cand):
                        src = cand
                if src is None:
                    src = _find_in_workspace(ws, base)
                if src is not None:
                    try:
                        out = _copy_in(src, adir, base)
                        if out:
                            log.info("attachment_refs: copied %s -> attachments/%s (task %s)",
                                     src, out, tn)
                    except OSError as e:
                        log.warning("attachment_refs: copy failed %s: %s", src, e)
                        out = None
        cache[raw] = out
        return out

    def _sub(m: re.Match) -> str:
        if int(m.group("tn")) != tn:
            return m.group(0)
        raw = m.group("name")
        served = _resolve_name(raw)
        if served is not None:
            if served == raw:
                return m.group(0)
            from urllib.parse import quote
            url = m.group("url")
            new_url = url[: m.start("name") - m.start("url")] + quote(served) + (m.group("rest") or "")
            return (f"{m.group('bang')}[{m.group('label')}]({new_url}"
                    f"{m.group('title') or ''})")
        name = os.path.basename(unquote(raw)) or raw
        is_img = bool(m.group("bang")) or Path(name).suffix.lower() in _IMG_EXTS
        note = f"*({'image' if is_img else 'file'} missing: {name})*"
        log.warning("attachment_refs: task %s links missing attachment %r", tn, raw)
        if m.group("bang"):
            return note
        label = m.group("label").strip()
        return f"{label} {note}" if label and label != name else note

    try:
        return _MD_LINK.sub(_sub, text)
    except Exception as e:  # noqa: BLE001 — never break delivery
        log.warning("attachment_refs: resolve failed task=%s err=%s", task_number, e)
        return text
