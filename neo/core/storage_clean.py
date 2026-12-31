"""Clean Neo's temporary files: when they pass the start point, when an upload
does not fit, when a super admin asks, and once a day for quiet threads.

Every number and switch comes from neo/core/storage_settings.py. A setting that
cannot be read deletes nothing. What may go:

  * leftovers that can be made again (package folders, virtual environments,
    test caches, ignored build output, checkouts with nothing unsaved), the
    longest unused first, and only down to the target;
  * working files of quiet threads, when that rule is on;
  * folders of finished jobs (neo/core/job_scratch.py).

"Unused" is judged per folder: untouched for the set time, open in no process,
named by no unfinished job, cron line, app or service, linked from nowhere
(neo/core/storage_use.py). Processes are looked at again right before every
deletion. When something cannot be proven, it is kept.

The minute check (``tick``) walks no folders: it compares the total of the last
walk plus what the disk grew since. One cleaning runs at a time, and one that
could not reach its target is not repeated before the set wait is over.
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from neo.core import job_scratch, paths, storage_settings as ss
from neo.core.storage_files import (_git, _merged_into_remote,
                                    checkout_is_saved, last_touch, remove_tree, tree_bytes)
from neo.core.storage_use import (InUse, _git_allows, alternates, contents, keep_top,
                                   note_contents, scan)

KEEP_SUFFIX = (".md", ".pem", ".key", ".p12", ".pfx", ".kdbx", ".gpg", ".asc", ".env", ".bak",
               ".dump", ".sql", ".sql.gz", ".mp4", ".webm", ".mov", ".mkv", ".wav", ".mp3",
               ".m4a", ".ogg")
KEEP_WORD = ("backup", "record", "credential", "secret", "token", "passw", "id_rsa", "id_ed25519")
LIVE_SUFFIX = (".db", ".sqlite", ".sqlite3", "-wal", "-shm", "-journal", ".log", ".jsonl")
DAY = 86400
PROC_FRESH_S = 5            # how old the list of open files may be at a deletion
MODES = ("auto", "daily", "now", "upload", "preview")


def _f(name: str) -> Path:
    return ss.storage_dir() / name


class Clean:
    def __init__(self, mode: str, need: int = 0, only: Path | None = None,
                 dry: bool = False, now: float | None = None, extra_refs: str = ""):
        self.mode, self.need = mode, need
        self.dry = dry or mode == "preview"
        self.only = Path(os.path.realpath(only)) if only else None
        self.now = time.time() if now is None else now
        self.extra_refs = extra_refs
        self.policy = ss.policy(fresh=True)
        self.ws_root = Path(paths.workspace_base())
        self.db = Path(paths.state_db_path())
        self.by_kind: dict[str, dict] = {}
        self.items: list[dict] = []
        self.idle_items: list[dict] = []
        self.errors: list[str] = []
        self.total = 0
        # When earlier runs read in which thread, and the last use they found:
        # git reads a checkout to say whether it is saved, which is no use of it.
        seen = ss.read_json(_f("looks.json"))
        self.looks: dict[str, list] = seen.get("looks") or {}
        self.touched: dict[str, float] = seen.get("touched") or {}
        self.mine: set[str] = set()

    # ---- look ---------------------------------------------------------------
    def find(self, index: dict | None = None) -> None:
        """Fill ``self.items``: every leftover that can be made again, with its
        size, last use, and why it has to stay (if it has to)."""
        selfmod = Path(paths.data()) / "selfmod"

        def subdirs(d):
            try:
                return sorted(w for w in d.iterdir()
                              if w.is_dir() and not w.is_symlink() and not w.name.startswith("."))
            except OSError:
                return []

        self.workspaces = [w for w in subdirs(self.ws_root) if self._in_scope(w)]
        clones = [d for d in subdirs(selfmod) if (d / ".git").is_dir() and self._in_scope(d)]
        self.use = InUse([self.ws_root, selfmod, Path("/tmp"), job_scratch.base()],
                         self.ws_root, self.db, self.extra_refs)
        self.proc_at = time.monotonic()
        if not self.dry and not self.db.is_file():
            self.use.ok = False              # nobody can say what the apps use
        links: list[tuple[str, str]] = []
        if index is not None:                # an upload waits: no full walk
            for it in index.get("items", []):
                p, w = Path(it["path"]), Path(it["ws"])
                if self._in_scope(p) and p.is_dir():
                    if w in clones:
                        self._clone(p)
                    else:
                        self._look(it["kind"], p, w)
            links = [tuple(x) for x in index.get("links", [])] + self._new_links(index["at"])
        else:
            for w in [*subdirs(self.ws_root), *clones]:
                found, ln = scan(w)          # links count from every thread
                links += ln
                if w in clones:
                    self._clone(w)
                elif self._in_scope(w):
                    self._look_all(w, found)
        self.links = sorted(set(links))
        self.use.links = self.links
        for it in self.items:
            if not it["stays"]:
                it["stays"] = self._in_use(it)
        self._save_looks()
        self.items = self._no_overlap(self.items)
        self.total = sum(it["bytes"] for it in self.items)

    def _in_scope(self, p: Path) -> bool:
        if self.only is None:
            return True
        q = os.path.realpath(p)
        return q == str(self.only) or q.startswith(str(self.only) + "/") \
            or str(self.only).startswith(q + "/")

    def _new_links(self, since: float) -> list[tuple[str, str]]:
        """Links made since the last look, in every thread and every work copy.
        By change time: a copied link keeps its old date."""
        tops = [str(d) for d in (self.ws_root, Path(paths.data()) / "selfmod") if d.is_dir()]
        r = subprocess.run(["find", *tops, "-type", "d", "-name", "node_modules", "-prune", "-o",
                            "-newerct", f"@{int(since) - 60}", "(", "-type", "l", "-o",
                            "-path", "*/objects/info/alternates", ")", "-print0"],
                           capture_output=True, text=True, errors="surrogateescape", timeout=1800)
        out: list[tuple[str, str]] = []
        for q in filter(None, r.stdout.split("\0")):
            if os.path.islink(q):
                out.append((os.path.realpath(q), q))
            else:
                out += alternates(Path(q))
        return out

    def _look_all(self, w: Path, cands) -> None:
        for kind, p in sorted(cands, key=lambda c: (c[0] != "checkouts", len(c[1].parts))):
            if self.only is None or os.path.realpath(p).startswith(str(self.only)):
                self._look(kind, p, w)

    @contextmanager
    def _reading(self, w: Path):
        """Remember that what is read in ``w`` now was read by the cleaner."""
        t = time.time() - 0.05               # a drive's clock is a little behind
        try:
            yield
        finally:
            own = self.looks.setdefault(str(w), [])
            if str(w) in self.mine and t - own[-1][1] < 1:
                own[-1][1] = time.time()
            else:
                own.append([t, time.time()])
            self.mine.add(str(w))

    def _touch(self, p: Path, w: Path) -> float:
        return max(last_touch(p, ours=self.looks.get(str(w), ())), self.touched.get(str(p), 0.0))

    def _save_looks(self) -> None:
        days = max(30, self.policy["unused_days"], self.policy["unused_days_blind"])
        since = time.time() - days * DAY
        looks = {w: [x for x in v if x[1] > since] for w, v in self.looks.items()}
        ss.write_json(_f("looks.json"), {
            "looks": {w: v for w, v in looks.items() if v},
            "touched": {p: t for p, t in self.touched.items() if t > since}}, 0o600)

    def _look(self, kind: str, p: Path, w: Path) -> None:
        """Can it be made again? Only then is it temporary space at all."""
        try:
            touched = 0.0 if kind == "trash" else self._touch(p, w)   # before anything is read
            with self._reading(w):
                if not self._again(kind, p, w):
                    return
            self._item(kind, p, w, touched)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            self.errors.append(f"{p}: {e}")

    @staticmethod
    def _again(kind: str, p: Path, w: Path) -> bool:
        if kind == "trash":
            return True
        if kind == "checkouts":
            return checkout_is_saved(p)
        return _git_allows(kind, p, w) and (
            kind != "packages" or contents(p, Path(os.path.realpath(w))) is not None)

    def _clone(self, c: Path) -> None:
        try:
            touched = self._touch(c, c)
            with self._reading(c):
                if not (checkout_is_saved(c) and _merged_into_remote(c)):
                    return
            self._item("checkouts", c, c, touched)
        except (OSError, subprocess.SubprocessError) as e:
            self.errors.append(f"{c}: {e}")

    def _item(self, kind: str, p: Path, w: Path, touched: float) -> None:
        self.touched[str(p)] = touched
        self.items.append({"kind": kind, "path": str(p), "ws": str(w), "bytes": tree_bytes(p),
                           "touched": int(touched), "stays": self._recent(p, touched)})

    def _recent(self, p: Path, touched: float) -> str:
        blind = os.statvfs(p).f_flag & os.ST_NOATIME
        days = self.policy["unused_days_blind" if blind else "unused_days"]
        return "" if self.now - touched > days * DAY else "used recently"

    def _in_use(self, it: dict) -> str:
        if it["kind"] == "trash":
            return ""
        p, w = Path(it["path"]), Path(os.path.realpath(it["ws"]))
        if self.use.busy(p, w if w != p else None):
            return "in use"
        if it["kind"] in ("packages", "builds") and self.use.runs_beside(p):
            return "in use"
        return ""

    @staticmethod
    def _no_overlap(items: list[dict]) -> list[dict]:
        """A checkout that can go takes what is inside it along. One that stays
        counts without the parts listed on their own."""
        items = sorted(items, key=lambda i: i["path"])
        out: list[dict] = []
        open_: list[dict] = []
        for it in items:
            while open_ and not it["path"].startswith(open_[-1]["path"] + "/"):
                open_.pop()
            if open_ and not open_[-1]["stays"]:
                continue
            if open_:
                open_[-1]["bytes"] = max(0, open_[-1]["bytes"] - it["bytes"])
            out.append(it)
            open_.append(it)
        return out

    # ---- delete -------------------------------------------------------------
    def removable(self) -> list[dict]:
        return sorted((i for i in self.items if not i["stays"]), key=lambda i: i["touched"])

    def record(self, kind: str, path, size: int, why: str) -> None:
        k = self.by_kind.setdefault(kind, {"count": 0, "bytes": 0})
        k["count"] += 1
        k["bytes"] += size
        if not self.dry:
            job_scratch.log_removal(kind, path, size, why)

    @property
    def freed(self) -> int:
        return sum(k["bytes"] for k in self.by_kind.values())

    def _still_free(self, it: dict) -> bool:
        """Look again right before the deletion: a job may have started since."""
        if time.monotonic() - self.proc_at > PROC_FRESH_S:
            self.use._open = sorted(self.use._scan_proc())
            self.use.job_text, self.use.text = {}, self.use.refs + "\n" + self.use.weak
            self.use._jobs(self.ws_root)
            self.proc_at = time.monotonic()
        p = Path(it["path"])
        return p.is_dir() and not self._in_use(it) and (
            it["kind"] == "trash" or not self._recent(p, self._touch(p, Path(it["ws"]))))

    def remove(self, items: list[dict], done) -> bool:
        """Delete in this order until ``done()``. True when it was reached."""
        for it in items:
            if done():
                return True
            p, w = Path(it["path"]), Path(it["ws"])
            size = it["bytes"]
            if not self.dry:
                try:
                    if not self._still_free(it):
                        it["stays"] = "in use"
                        continue
                    if it["kind"] == "checkouts":
                        with self._reading(w):
                            saved = checkout_is_saved(p)
                        if not saved:
                            it["stays"] = "changed"
                            continue
                    if it["kind"] == "packages" and not (w / ".git").exists():
                        what = contents(p, Path(os.path.realpath(w)))
                        if what:
                            note_contents(p, Path(os.path.realpath(w)), what)
                    self._remove(it["kind"], p)
                except (OSError, ValueError, subprocess.SubprocessError) as e:
                    self.errors.append(f"{p}: {e}")
                    continue
                self.items.remove(it)
            self.total -= size
            self.record(it["kind"], p, size, "can be made again")
        return done()

    def _remove(self, kind: str, p: Path) -> None:
        if kind == "checkouts" and (p / ".git").is_file():
            r = _git(p, "worktree", "remove", "--force", str(p))
            if r.returncode != 0:
                raise OSError(r.stderr.strip()[-200:])
            return
        remove_tree(p)

    # ---- quiet threads ------------------------------------------------------
    def idle_threads(self, days: float) -> list[Path]:
        """Thread folders whose every task row is idle that long, oldest
        first. No row, or an unreadable database: not idle."""
        db = Path(self.db)
        if not db.is_file():
            return []
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            try:
                rows = con.execute("SELECT thread_ts, MAX(COALESCE(last_active_at, 9e18)) FROM tasks "
                                   "WHERE thread_ts IS NOT NULL AND thread_ts != '' "
                                   "GROUP BY thread_ts").fetchall()
                try:
                    waiting = {str(x[0]) for x in con.execute(
                        "SELECT t.thread_ts FROM reminders r JOIN tasks t "
                        "ON t.task_number = r.task_number WHERE r.status = 'pending'")}
                except sqlite3.OperationalError:
                    waiting = set()
            finally:
                con.close()
        except sqlite3.Error as e:
            self.errors.append(f"state database unreadable: {e}")
            return []
        cut = self.now - days * DAY
        last = {}
        for ts, at in rows:
            n = "thread-" + str(ts).replace(".", "_")
            last[n] = max(last.get(n, 0), 9e18 if str(ts) in waiting else float(at))
        out = [w for w in self.workspaces if last.get(w.name, 9e18) < cut]
        return sorted(out, key=lambda w: last[w.name])

    def _chat(self, names: list[str]) -> dict[str, str]:
        """thread folder name -> all chat text of that thread."""
        want = set(names)
        out: dict[str, list[str]] = {}
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=5)
        try:
            tasks = {n: "thread-" + str(ts).replace(".", "_") for n, ts in con.execute(
                "SELECT task_number, thread_ts FROM tasks WHERE thread_ts IS NOT NULL")}
            for n, name in tasks.items():
                if name in want:
                    out.setdefault(name, []).extend(str(x[0] or "") for x in con.execute(
                        "SELECT body FROM vulcan_thread_messages WHERE task_number = ?", (n,)))
        finally:
            con.close()
        return {k: "\n".join(v) for k, v in out.items()}

    def expire_idle(self) -> None:
        if not self.policy.on("clean_idle"):
            return
        days = self.policy["idle_days"]
        threads = [w for w in self.idle_threads(days) if not self.use.busy(w)
                   and w.name not in self.use.text]
        if not threads:
            return
        try:
            chat = self._chat([w.name for w in threads])
        except sqlite3.Error as e:
            self.errors.append(f"chat unreadable, no idle thread cleaned: {e}")
            return
        cut = self.now - days * DAY
        for w in threads:
            text = chat.get(w.name)
            if not text:
                continue  # nothing says what was delivered here: keep it all
            count = size = 0
            top = os.path.realpath(w)
            for root, dirs, files in os.walk(top, topdown=True):
                dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))
                           and not (root == top and keep_top(d))
                           and not d.startswith(".")
                           and not any(k in d.lower() for k in KEEP_WORD)
                           and not os.path.exists(os.path.join(root, d, ".git"))]
                if root == top and os.path.exists(os.path.join(top, ".git")):
                    break
                for f in files:
                    p = Path(root, f)
                    try:
                        st = p.lstat()
                    except OSError:
                        continue
                    if not self._expirable(p, st, cut, text):
                        continue
                    if not self.dry:
                        try:
                            p.unlink()
                        except OSError as e:
                            self.errors.append(f"{p}: {e}")
                            continue
                    count += 1
                    size += st.st_blocks * 512 if st.st_nlink == 1 else 0
            if count:
                self.idle_items.append({"kind": "quiet threads", "path": str(w), "bytes": size,
                                        "files": count})
                self.record("quiet threads", w, size,
                            f"{count} working files, quiet for {days:g} days")

    def _expirable(self, p: Path, st, cut: float, chat: str) -> bool:
        n = p.name.lower()
        return (stat.S_ISREG(st.st_mode) and max(st.st_mtime, st.st_ctime) < cut
                and not n.startswith(".")
                and not n.endswith(KEEP_SUFFIX) and not n.endswith(LIVE_SUFFIX)
                and ".log." not in n and not any(k in n for k in KEEP_WORD)
                and p.name not in chat and not self.use.open_under(p))

    # ---- one run ------------------------------------------------------------
    def run(self) -> dict:
        t0 = time.time()
        p = self.policy
        out = {"at": int(self.now), "mode": self.mode, "dry": self.dry, "state": p.state,
               "freed_bytes": 0, "by_kind": {}, "reached": None, "reason": "", "errors": []}
        if not p.readable and not self.dry:
            out["reason"] = p.reason + " Nothing was deleted."
            return self._finish(out, t0)
        if not self.dry and self.only is None and p.on("clean_jobs"):
            job_scratch.sweep()
        total = ss.disk(self.ws_root)[0]
        index = None
        if self.mode == "upload":
            index = ss.read_json(_f("index.json"))
            index = index if index.get("items") is not None and \
                self.now - index.get("at", 0) < 2 * DAY else None
        self.find(index)
        if self.only is None:
            self.total += _scratch_bytes()
        out["before_bytes"] = self.total
        target, start = p.target(total), p.start(total)
        if self.mode == "upload":
            want = self.need + p.keep_free(total)
            if p.on("clean_for_uploads"):
                self.remove(self.removable(), lambda: ss.disk(self.ws_root)[2] >= want)
            have = ss.disk(self.ws_root)[2]
            out["reached"] = have >= want
            if not out["reached"]:
                out["reason"] = (f"{ss.gb(have)} is free and {ss.gb(want)} is needed. "
                                 + self._what_stays())
        elif self.mode in ("now", "preview"):
            self.remove(self.removable(), lambda: False)
            self._step(self.expire_idle)
            out["reached"] = True
        else:
            if self.total > start and p.on("clean_over_budget"):
                out["reached"] = self.remove(self.removable(), lambda: self.total <= target)
                if not out["reached"]:
                    out["reason"] = (f"Temporary files take {ss.gb(self.total)}, the target is "
                                     f"{ss.gb(target)}. " + self._what_stays())
            if self.mode == "daily":
                self._step(self.expire_idle)
        out["after_bytes"] = self.total
        out["start_bytes"], out["target_bytes"] = start, target
        if self.dry:
            out["items"] = sorted(self.removable() + self.idle_items,
                                  key=lambda i: -i["bytes"])[:300]
        elif self.only is None:
            self._save_index(sizes=self.mode == "daily")
        return self._finish(out, t0)

    def _what_stays(self) -> str:
        left = {"in use": 0, "used recently": 0}
        for i in self.items:
            if i["stays"]:
                key = "used recently" if i["stays"] == "used recently" else "in use"
                left[key] += i["bytes"]
        bits = [f"{ss.gb(n)} is {k}" for k, n in left.items() if n]
        if not self.use.ok:
            bits.append("some of what may use these files could not be checked")
        return ("What is left has to stay: " + ", ".join(bits) + "." if bits
                else "There is nothing else that can be made again.")

    def _step(self, fn, *a) -> None:
        try:
            fn(*a)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            self.errors.append(f"{fn.__name__}: {e}")

    def _save_index(self, sizes: bool) -> None:
        old = ss.read_json(_f("index.json"))
        threads = old.get("threads", [])
        if sizes and self.workspaces:
            r = subprocess.run(["du", "-s", "--block-size=1", "--", *map(str, self.workspaces)],
                               capture_output=True, text=True, errors="replace")
            rows = [ln.split("\t", 1) for ln in r.stdout.splitlines() if "\t" in ln]
            threads = sorted(([Path(x[1]).name, int(x[0])] for x in rows),
                             key=lambda x: -x[1])[:5]
        ss.write_json(_f("index.json"), {
            "at": int(self.now), "walked": int(time.time()), "total": self.total,
            "disk_used": ss.disk(self.ws_root)[1],
            "daily_at": int(self.now) if self.mode == "daily" else old.get("daily_at", 0),
            "threads": threads, "links": self.links, "items": self.items}, 0o600)

    def _finish(self, out: dict, t0: float) -> dict:
        out.update(took_s=round(time.time() - t0, 1), freed_bytes=self.freed,
                   by_kind=self.by_kind, errors=self.errors[:20],
                   unread=getattr(getattr(self, "use", None), "unread", []))
        if self.only is not None:
            return out
        if self.dry:
            if self.mode == "preview":
                ss.write_json(_f("preview.json"), out, 0o600)
            return out
        old = ss.read_json(_f("last_clean.json"))
        if out["reached"] is False:          # in vain: wait, and longer every time
            out["in_vain"] = old.get("in_vain", 0) + 1
            wait = self.policy["retry_minutes"] * 60 * 2 ** min(out["in_vain"] - 1, 20)
            out["again_at"] = int(time.time() + max(self.policy["retry_minutes"] * 60,
                                                    min(wait, DAY)))
        out["last_removal"] = ({k: out[k] for k in ("at", "freed_bytes", "by_kind")}
                               if self.freed else old.get("last_removal"))
        ss.write_json(_f("last_clean.json"), out, 0o600)
        return out


def _scratch_bytes() -> int:
    return sum(tree_bytes(d) for d in job_scratch.folders())


# ---- one at a time ----------------------------------------------------------
def _lock(wait: bool = False):
    ss.make_dir()
    fh = open(_f("clean.lock"), "a")
    ss.own(_f("clean.lock"))
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
    except OSError:
        fh.close()
        return None
    return fh


def running() -> bool:
    fh = _lock()
    if fh is None:
        return True
    fh.close()
    return False


def run(mode: str, wait: bool = False, **kw) -> dict:
    """One cleaning, or {'busy': True} when one is already at work. With
    ``wait`` it starts when that one ends."""
    if os.geteuid() == 0:
        raise SystemExit("Run this as the account Neo runs under, not as root.")
    fh = _lock(wait)
    if fh is None:
        return {"busy": True, "reason": "Another cleaning is running."}
    with fh:
        return Clean(mode, **kw).run()


def spawn(mode: str, need: int = 0) -> None:
    """Start it on its own at low priority and return at once."""
    log = Path(paths.data()) / "logs" / "storage.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    if log.exists() and log.stat().st_size > 5 << 20:
        os.replace(log, log.with_suffix(".log.1"))
    root = Path(__file__).resolve().parents[2]
    cmd = [sys.executable, str(root / "tools" / "neo_storage.py"), "_work", mode, str(int(need))]
    if mode != "upload":
        cmd = ["nice", "-n19", *(["ionice", "-c3"] if shutil.which("ionice") else []), *cmd]
    env = {**os.environ, "PYTHONPATH": str(root)}
    who = {}
    if os.geteuid() == 0:                    # never clean as root
        pw = paths.service_pw()
        who = {"user": pw.pw_uid, "group": pw.pw_gid, "extra_groups": []}
        env.update(HOME=pw.pw_dir, USER=pw.pw_name, LOGNAME=pw.pw_name)
        log.touch()
        ss.own(log)
    job_env = (job_scratch.SCRATCH_ENV, job_scratch.RESULTS_ENV, "NEO_TURN_TOKEN")
    with open(log, "a") as fh:
        subprocess.Popen(cmd, stdout=fh, stderr=fh, stdin=subprocess.DEVNULL,
                         start_new_session=True, cwd=str(root), **who,
                         env={k: v for k, v in env.items() if k not in job_env})


# ---- the minute check -------------------------------------------------------
def estimate() -> int | None:
    """Temporary files now, without walking: the last total plus what the disk
    grew since. None before the first walk."""
    idx = ss.read_json(_f("index.json"))
    if idx.get("total") is None:
        return None
    return int(idx["total"] + max(0, ss.disk()[1] - idx.get("disk_used", 0)))


def due(now: float | None = None) -> str:
    """Which cleaning should start now: 'daily', 'auto' or ''."""
    now = time.time() if now is None else now
    p = ss.policy(fresh=True)
    if not p.readable:
        return ""
    idx, last = ss.read_json(_f("index.json")), ss.read_json(_f("last_clean.json"))
    if now - idx.get("daily_at", 0) >= DAY:
        return "daily"
    if now < last.get("again_at", 0):
        return ""
    if now - idx.get("walked", 0) < p["retry_minutes"] * 60 and \
            idx.get("total", 0) <= p.start(ss.disk()[0]):
        return ""                            # just measured: the growth is something else
    est = estimate()
    if p.on("clean_over_budget") and est is not None and est > p.start(ss.disk()[0]):
        return "auto"
    return ""


def tick() -> str:
    """Every minute: settings out to the job accounts, finished job folders,
    the warning, and a cleaning when one is due. Walks nothing."""
    p = ss.policy(fresh=True)
    ss.publish(p)
    if job_scratch.folders(mine=False):
        try:
            names = sorted(job_scratch.database_names(Path(paths.state_db_path())))
            ss.write_json(_f("named.json"), {"at": int(time.time()), "names": names})
        except sqlite3.Error:
            pass                             # job accounts then keep their folders
    warn(p)
    mode = "" if running() else due()
    if mode:
        spawn(mode)
    elif p.on("clean_jobs") and any(job_scratch.ended(d) is not None
                                    for d in job_scratch.folders()):
        spawn("jobs")
    return mode


def settings_changed() -> None:
    """A saved change counts at once: no waiting time from an earlier try."""
    ss.forget()
    p = ss.policy(fresh=True)
    ss.publish(p)
    last = ss.read_json(_f("last_clean.json"))
    last.pop("in_vain", None)
    if last.pop("again_at", None):
        ss.write_json(_f("last_clean.json"), last, 0o600)
    if p.readable and not running():
        spawn("daily")


def warn(p: ss.Policy) -> None:
    """One bell notice when the disk passes the warning level, and the next one
    only after it was below that level (or the level was changed)."""
    total, used, free = ss.disk()
    sent = ss.read_json(_f("warned.json"))
    if used * 100 < p["warn_pct"] * total:
        if sent:
            ss.write_json(_f("warned.json"), {}, 0o600)
        return
    if sent.get("level") == p["warn_pct"]:
        return
    idx = ss.read_json(_f("index.json"))
    big = (idx.get("threads") or [None])[0]
    can = sum(i["bytes"] for i in idx.get("items", []) if not i.get("stays"))
    body = f"The server's disk is {used * 100 / total:.0f}% full, {ss.gb(free)} is free."
    if big:
        body += f" The biggest thread is {_thread_title(big[0])} with {ss.gb(big[1])}."
    body += (f" Settings > Storage can free {ss.gb(can)} now." if can else
             " Settings > Storage shows what takes the space.")
    try:
        from neo.core.notify_user import persist_inapp
        from neo.core.storage import Store
        store = Store.system(Path(paths.state_db_path()), reason="storage warning")
        for who in _super_admins(store):
            persist_inapp(store, to_email=who, kind="blocked", title="Neo storage", body=body,
                          url="/app/settings/storage", ref=f"storage-{int(time.time())}")
    except Exception as e:  # noqa: BLE001 -- a warning must not stop the check
        print(f"storage: could not warn the super admins ({type(e).__name__})")
        return
    ss.write_json(_f("warned.json"), {"at": int(time.time()), "level": p["warn_pct"]}, 0o600)


def _super_admins(store) -> list[str]:
    from neo.core.workspace_guard import SUPER_ADMIN_ROLES
    return sorted({u["email"].strip().lower() for u in store.list_users()
                   if (u.get("role") or "").strip().lower() in SUPER_ADMIN_ROLES
                   and u.get("email")})


def _thread_title(folder: str) -> str:
    try:
        con = sqlite3.connect(f"file:{paths.state_db_path()}?mode=ro", uri=True, timeout=5)
        try:
            for n, ts, title in con.execute("SELECT task_number, thread_ts, ai_title FROM tasks"):
                if "thread-" + str(ts).replace(".", "_") == folder:
                    return f"\"{title}\" (task {n})" if title else f"task {n}"
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return folder


# ---- uploads ----------------------------------------------------------------
def fits(need: int, p: ss.Policy | None = None) -> bool:
    p = p or ss.policy()
    total, _used, free = ss.disk()
    return free - need >= p.keep_free(total)


def can_make_room(p: ss.Policy | None = None) -> bool:
    """Is it worth cleaning for an upload, or was that just tried in vain?"""
    p = p or ss.policy()
    last = ss.read_json(_f("last_clean.json"))
    return p.on("clean_for_uploads") and not (
        last.get("mode") == "upload" and last.get("reached") is False
        and time.time() < last.get("again_at", 0))


def refusal(need: int, p: ss.Policy | None = None) -> str:
    p = p or ss.policy()
    total, _used, free = ss.disk()
    keep = p.keep_free(total)
    return (f"There is not enough room on the server. {ss.gb(free)} is free, this needs "
            f"{ss.gb(need)}, and {ss.gb(keep)} always stays free for the server. A super admin "
            "can change that in Settings > Storage.")


# ---- for the page and the command -------------------------------------------
def status() -> dict:
    p = ss.policy(fresh=True)
    total, used, free = ss.disk()
    idx, last = ss.read_json(_f("index.json")), ss.read_json(_f("last_clean.json"))
    kinds: dict[str, int] = {}
    for i in idx.get("items", []):
        kinds[i["kind"]] = kinds.get(i["kind"], 0) + i["bytes"]
    prev = ss.read_json(_f("preview.json"))
    return {
        "state": p.state, "reason": p.reason, "rows": ss.rows(p, total),
        "explain": ss.explain(p, total), "kept": ss.KEPT,
        "disk": {"total": total, "used": used, "free": free},
        "temp": {"bytes": estimate(), "at": idx.get("at"), "budget": p.budget(total)
                 if p.readable else None, "start": p.start(total) if p.readable else None,
                 "target": p.target(total) if p.readable else None, "by_kind": kinds},
        "threads": [{"name": _thread_title(n), "bytes": b} for n, b in idx.get("threads", [])],
        "running": running(), "preview": prev or None, "last": last or None}
