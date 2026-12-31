"""What a folder is used by right now, and which folders can be made again.

A folder counts as in use when a process works in it, or when an unfinished or
queued job, a cron line, a service, an app or a link names it. What cannot be
checked counts as in use. Standard library only.
"""
from __future__ import annotations

import bisect
import json
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path
from urllib.parse import unquote

from neo.core import paths
from neo.core.storage_files import BUILDS, CACHES, TRASH, _git

THREAD_PATH = re.compile(r"(?:thread|neo-job)-[^\s\"'`,;)]+")
FILE_PATH = re.compile(r"/[^\s\"'`,;|&<>()=\\]+")
PROJECT_FILES = ("package.json", "pyproject.toml", "setup.py")


def keep_top(name: str) -> bool:
    """Folders at the top of a thread that are never cleaned: its files, those a channel saved
    ("<channel>_attachments") and its patches."""
    return name in ("attachments", "patches") or name.endswith("_attachments")


def _has_args(proc: str) -> bool:
    try:
        return bool(Path(proc, "cmdline").read_bytes())
    except OSError:
        return True


class InUse:
    """What must not be touched now: paths open in a process, and text (cron,
    apps, services, unfinished jobs) that may name a folder."""

    def __init__(self, roots: list[Path], workspaces: Path, db: Path, extra: str = ""):
        """``extra``: more such text, for a preview that may not open ``db``."""
        self.roots = [os.path.realpath(r) for r in roots]
        self.ok = True
        self.unread: list[str] = []  # what could not be checked, in plain words
        self.links: list[tuple[str, str]] = []  # (target, where the link is)
        self.hidden: set[str] = set()  # threads whose jobs cannot be read
        self._open = sorted(self._scan_proc())
        self.job_text: dict[str, str] = {}
        self.weak = ""  # app data: counts for the exact folder it names only
        self.refs = extra + "\n" + self._references(db)
        self.text = self.refs + "\n" + self.weak  # and the unfinished jobs, below
        self._jobs(workspaces)

    def _mine(self, p: str) -> bool:
        return any(p == r or p.startswith(r + "/") for r in self.roots)

    def _scan_proc(self) -> set[str]:
        out: set[str] = set()
        try:
            pids = [d for d in os.listdir("/proc") if d.isdigit() and int(d) != os.getpid()]
        except OSError:
            self.ok = False
            return out
        foreign = 0
        for pid in pids:
            base, cwd = f"/proc/{pid}", ""
            names = [f"{base}/cwd", f"{base}/exe"]
            try:
                names += [f"{base}/fd/{x}" for x in os.listdir(f"{base}/fd")]
            except OSError:
                pass
            for n in names:
                try:
                    p = os.readlink(n)
                except OSError as e:
                    closed = n.endswith("/cwd") and isinstance(e, PermissionError)
                    foreign += closed and _has_args(base)  # the kernel's own have none
                    continue
                cwd = p if n.endswith("/cwd") else cwd
                if p.startswith("/") and self._mine(p):
                    out.add(p)
            self._relative(base, cwd, out)
            for f, sep in (("cmdline", "\0"), ("maps", "\n")):
                try:
                    data = Path(base, f).read_bytes().decode("utf-8", "replace")
                except OSError:
                    continue
                for part in data.split(sep):
                    i = part.find("/")
                    while f == "cmdline" and i >= 0:
                        # Every path in the argument ("bash -c 'cd /a && /b/c'").
                        j = i
                        while j < len(part) and part[j] not in " \t\n;&|\"'`()<>":
                            j += 1
                        self._add(part[i:j], out)
                        i = part.find("/", j)
                    if f == "maps" and i >= 0 and self._mine(part[i:]):
                        out.add(part[i:])
        if foreign:
            self.unread.append(f"{foreign} processes of other users: only their command line "
                               "was read, not the folder they run in")
        return out

    def _add(self, path: str, out: set[str]) -> None:
        """A path and what it points to: venv/bin/python is a link to the
        system's Python, yet it is the venv that is in use."""
        d, name = os.path.split(path.rstrip("/"))
        for q in (os.path.realpath(path), os.path.join(os.path.realpath(d), name)):
            if self._mine(q):
                out.add(q)

    def _relative(self, base: str, cwd: str, out: set[str]) -> None:
        """What a process names without a full path ("node lane/server.js"),
        and the package folders its environment points at."""
        try:
            if self._mine(cwd):
                for arg in Path(base, "cmdline").read_bytes().decode("utf-8", "replace").split("\0"):
                    for w in arg.split() if len(arg) < 4096 else ():
                        if w[0] not in "/-" and os.path.exists(os.path.join(cwd, w)):
                            self._add(os.path.join(cwd, w), out)
            for kv in Path(base, "environ").read_bytes().decode("utf-8", "replace").split("\0"):
                k, _, v = kv.partition("=")
                if k in ("VIRTUAL_ENV", "NODE_PATH", "PYTHONPATH"):
                    for q in v.split(":"):
                        if q.startswith("/"):
                            self._add(q, out)
        except (OSError, ValueError):
            pass

    def _references(self, db: Path) -> str:
        bits = []
        try:
            r = subprocess.run(["crontab", "-l"], capture_output=True, text=True,
                               errors="surrogateescape", timeout=20)
            bits.append(r.stdout)
        except FileNotFoundError:
            pass  # no cron on this machine
        except (OSError, subprocess.SubprocessError):
            self._blind("the service user's cron lines")
        etc = Path("/etc")
        for u in [*etc.glob("systemd/system/*.service"), *etc.glob("cron.d/*"),
                  *etc.glob("systemd/system/*.service.d/*.conf"), etc / "crontab"]:
            try:
                bits.append(u.read_text(errors="replace"))
            except FileNotFoundError:
                pass
            except OSError:
                bits.append(self._closed_unit(u))
        db_bits = self._records(db)
        bits += self._scripts("\n".join(bits + db_bits)) + db_bits + self._app_files()
        return "\n".join(bits)

    def _blind(self, what: str) -> None:
        """Something that may name a folder cannot be read: keep everything."""
        self.ok = False
        self.unread.append(what)

    def _closed_unit(self, u: Path) -> str:
        """systemd tells anyone what a service runs, even from a closed file."""
        name = u.parent.name[:-2] if u.suffix == ".conf" else u.name
        try:
            if u.suffix in (".conf", ".service"):
                r = subprocess.run(["systemctl", "show", name, "-p",
                                    "ExecStart,WorkingDirectory,Environment"],
                                   capture_output=True, text=True,
                                   errors="surrogateescape", timeout=20)
                if r.returncode == 0 and "ExecStart=" in r.stdout:
                    return r.stdout
        except (OSError, subprocess.SubprocessError):
            pass
        self._blind(str(u))
        return ""

    def _records(self, db: Path) -> list[str]:
        """What the apps, automations and scheduled jobs in the database name."""
        if not db.is_file():
            self.unread.append("the database: apps, automations and scheduled jobs")
            return []
        bits: list[str] = []
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            self._blind("the database: apps, automations and scheduled jobs")
            return []
        try:
            for q in ("SELECT spec_json FROM org_apps", "SELECT source FROM app_automations",
                      "SELECT argv_json || ' ' || cwd FROM scheduled_jobs",
                      "SELECT CAST(content AS TEXT) FROM app_ui_files "
                      "WHERE instr(content, CAST('thread-' AS BLOB)) "
                      "OR instr(content, CAST('neo-job-' AS BLOB))",
                      "SELECT value FROM app_ui_data WHERE instr(value, 'thread-') "
                      "OR instr(value, 'neo-job-')"):
                try:
                    got = [str(x[0] or "") for x in con.execute(q)]
                except sqlite3.OperationalError as e:
                    if "no such table" not in str(e):  # an old database lacks the table
                        raise
                    continue
                if "app_ui" in q:
                    got = [" ".join(THREAD_PATH.findall(t)) for t in got]
                if "app_ui_data" in q:
                    self.weak = "\n".join(got)
                else:
                    bits += got
        except sqlite3.Error:
            self._blind("the database: apps, automations and scheduled jobs")
        finally:
            con.close()
        return bits

    @staticmethod
    def _names_threads(path: str) -> list[str]:
        """Thread folders named in a text file (up to 20 MB)."""
        if not os.path.isfile(path):
            return []
        if os.path.getsize(path) > 20_000_000:
            raise OSError("too large")
        data = Path(path).read_bytes()
        return (THREAD_PATH.findall(data.decode("utf-8", "replace"))
                if b"thread-" in data or b"neo-job-" in data else [])

    def _scripts(self, text: str) -> list[str]:
        """A cron line or service often names a script elsewhere, and only that
        script, or a file beside it, names the thread folder it works in."""
        out: set[str] = set()
        skip = ("/usr/", "/bin/", "/etc/", "/proc/", "/dev/", "/sys/", "/run/", "/lib",
                *{os.path.realpath(r) + "/" for r in (paths.home(), *paths.repo_spellings())})
        dirs = set()
        for q in set(FILE_PATH.findall(text)):
            if q.startswith(skip) or os.path.realpath(q).startswith(skip):
                continue
            d = q if os.path.isdir(q) else os.path.dirname(q) if os.path.isfile(q) else ""
            if d and d not in ("/", "/tmp", str(paths.data()), str(paths.data() / "jobs"),
                               str(paths.data() / "locks")):
                dirs.add(d)
        for d in dirs:
            try:
                files = [e.path for e in os.scandir(d) if e.name.endswith(
                    (".py", ".sh", ".js", ".mjs", ".cjs", ".ts", ".json", ".toml", ".yaml", ".yml",
                     ".conf", ".cfg", ".ini")) or (e.is_file() and "." not in e.name)]
            except OSError:
                continue
            for f in files:
                try:
                    # Which thread, not which file in it: enough to keep it all.
                    out.update(x.split("/")[0] for x in self._names_threads(f))
                except OSError:
                    continue
        return sorted(out)

    def _app_files(self) -> list[str]:
        """Thread folders named in the apps' own files: an app may run a job
        in a thread's folder and say so only there, not in its record. A link
        from an app into a thread counts too."""
        out: set[str] = set()
        missed = 0
        for root, dirs, files in os.walk(paths.apps_root()):
            for name in [*dirs, *files]:
                q = os.path.join(root, name)
                if os.path.islink(q):
                    out.update(THREAD_PATH.findall(f"{os.readlink(q)} {os.path.realpath(q)}"))
            dirs[:] = [d for d in dirs if d not in CACHES
                       and d not in (".git", ".venv", "venv", ".image-cache", "rootfs")]
            for name in files:
                if name.endswith((".log", ".jsonl")):
                    continue
                try:
                    out.update(self._names_threads(os.path.join(root, name)))
                except OSError:
                    missed += 1
        if missed:
            self.unread.append(f"{missed} app files that are closed to this user or over 20 MB")
        return sorted(out)

    def _jobs(self, workspaces: Path) -> None:
        """Text of every unfinished detached job, by the workspace it names."""
        seen: set[str] = set()
        dirs = [Path(paths.data()) / "jobs"]
        try:
            dirs += [w / ".echo-jobs" for w in workspaces.iterdir()]
        except OSError:
            self.ok = False
        for d in dirs:
            try:
                jobs = [j for j in d.iterdir() if j.is_dir()
                        and not (j / "DONE").exists() and not (j / "exit").exists()]
            except PermissionError:
                if d.name == ".echo-jobs":
                    self.hidden.add(d.parent.name)
                else:
                    self.ok = False
                continue
            except OSError:
                continue
            for j in jobs:
                seen.add(os.path.realpath(j))
                try:
                    text = (j / "job.json").read_text(errors="replace")
                    if time.time() - (j / "job.json").stat().st_mtime > 7 * 86400:
                        continue  # died without a marker long ago
                except OSError:
                    continue
                for w in set(text.replace('"', " ").replace("'", " ").split()):
                    w = w.rstrip(",;")
                    try:
                        if w.startswith("/") and os.path.isfile(w) and os.path.getsize(w) < 200_000:
                            text += "\n" + Path(w).read_text(errors="replace")
                    except OSError:
                        pass
                self.text += "\n" + text
                if d.name == ".echo-jobs":
                    self.job_text[d.parent.name] = self.job_text.get(d.parent.name, "") + text

        # A job started from a folder further down is only in the waiting list.
        spools = [Path(paths.data()) / "jobs" / "spool"]
        try:
            spools += [w / ".home" / ".echo-jobs" / "spool" for w in workspaces.iterdir()]
        except OSError:
            pass
        for sp in spools:
            try:
                entries = [e for e in sp.iterdir() if e.name.endswith(".json")]
            except OSError:
                continue
            for e in entries:
                try:
                    jd = Path(json.loads(e.read_text())["job_dir"])
                    if os.path.realpath(jd) in seen or (jd / "DONE").exists():
                        continue
                    text = (jd / "job.json").read_text(errors="replace")
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                self.text += "\n" + text
                for w in workspaces.iterdir():
                    if str(jd).startswith((str(w) + "/", os.path.realpath(w) + "/")):
                        self.job_text[w.name] = self.job_text.get(w.name, "") + text

    def open_under(self, p: Path) -> bool:
        real = os.path.realpath(p)
        i = bisect.bisect_left(self._open, real)
        while i < len(self._open) and self._open[i].startswith(real):
            if self._open[i] == real or self._open[i][len(real)] == "/":
                return True
            i += 1
        # A link from inside the folder goes away with it and does not count.
        i = bisect.bisect_left(self.links, (real, ""))
        while i < len(self.links) and self.links[i][0].startswith(real):
            target, src = self.links[i]
            if (target == real or target[len(real)] == "/") and not src.startswith(real + "/"):
                return True
            i += 1
        return False

    def runs_beside(self, p: Path) -> bool:
        """A process works in the folder this package folder belongs to. A
        server opens its packages once at the start, and may load more later."""
        real = os.path.realpath(p.parent)
        i = bisect.bisect_left(self._open, real)
        while i < len(self._open) and self._open[i].startswith(real):
            if self._open[i] == real or self._open[i][len(real)] == "/":
                return True
            i += 1
        return False

    def busy(self, p: Path, ws: Path | None = None) -> bool:
        """In use, or cannot be proven otherwise."""
        if not self.ok or (ws or p).name in self.hidden or self.open_under(p):
            return True
        if str(p) in self.text or os.path.realpath(p) in self.text:
            return True
        if ws is not None and p != ws:
            # A thread an app, cron line or service works in stays whole: a
            # script there may use any folder of it, and says so nowhere.
            return (p.relative_to(ws).parts[0] in self.job_text.get(ws.name, "")
                    or re.search(re.escape(ws.name) + r"(?![\w-])", self.refs) is not None)
        return False


def alternates(f: Path) -> list[tuple[str, str]]:
    """The copies whose git objects this copy borrows, as links to them."""
    try:
        text = f.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return []
    return [(x.strip(), str(f)) for x in text.splitlines() if x.strip()]


def scan(ws: Path) -> tuple[list[tuple[str, Path]], list[tuple[str, str]]]:
    """(candidates, links as (target, link path)) of one thread folder. Never enters a
    candidate, a protected folder or a link."""
    found: list[tuple[str, Path]] = []
    links: list[tuple[str, str]] = []
    closed: list[str] = []  # folders this user cannot look into
    top = os.path.realpath(ws)
    for root, dirs, files in os.walk(top):
        for name in list(dirs):
            q = os.path.join(root, name)
            p = Path(q)
            if os.path.islink(q):
                dirs.remove(name)
                links.append((os.path.realpath(q), q))
                continue
            if not os.access(q, os.R_OK | os.X_OK):
                dirs.remove(name)
                closed.append(q)
                continue
            if name.startswith(TRASH):
                found.append(("trash", p))
            elif root == top and keep_top(name):
                pass
            elif name in CACHES or name.startswith("pytest-of-"):
                found.append(("packages" if name == "node_modules" else "caches", p))
            elif os.path.isfile(os.path.join(q, "pyvenv.cfg")):
                found.append(("packages", p))
            elif name in BUILDS and any(f in files for f in PROJECT_FILES):
                found.append(("builds", p))
                continue  # may be refused later: still look inside
            elif name == ".git":
                links += alternates(p / "objects" / "info" / "alternates")
            else:
                if os.path.exists(os.path.join(q, ".git")):
                    found.append(("checkouts", p))
                continue
            dirs.remove(name)
        for name in files:
            q = os.path.join(root, name)
            if os.path.islink(q):
                links.append((os.path.realpath(q), q))
    # What cannot be looked into cannot be called rebuildable either.
    found = [(k, p) for k, p in found if not any(c.startswith(f"{p}/") for c in closed)]
    return found, links


def _repo_of(p: Path, stop: str) -> Path | None:
    q = p.parent
    while str(q).startswith(stop):
        if (q / ".git").exists():
            return q
        if str(q) == stop:
            return None
        q = q.parent
    return None


def _git_allows(kind: str, p: Path, ws: Path) -> bool:
    """Tracked files are never leftovers; build output only when ignored."""
    repo = _repo_of(p, os.path.realpath(ws))
    if repo is None:
        return kind != "builds"
    tracked = _git(repo, "ls-files", "--", str(p))
    if tracked.returncode != 0 or tracked.stdout.strip():
        return False
    return kind != "builds" or _git(repo, "check-ignore", "-q", str(p)).returncode == 0


PUBLIC = ("registry.npmjs.org", "registry.yarnpkg.com")
IN_BUILD = {"dist", "build", ".next", ".nuxt", ".output", "standalone"}


def _public(url: str) -> bool:
    return url.split("://")[-1].split("/")[0] in PUBLIC


def private_source(p: Path, ws: Path) -> bool:
    """Are packages in this node_modules from a registry that may need a
    sign-in, or from a package file that is gone? Then nobody can promise
    they can be installed again."""
    for d in [q for q in p.parents if q == ws or q.is_relative_to(ws)]:
        try:
            text = (d / ".npmrc").read_text(errors="replace")
        except FileNotFoundError:
            continue
        for scope, url in re.findall(r"^\s*(?:(@[\w.-]+):)?registry\s*=\s*(\S+)", text, re.M):
            if not _public(url) and (not scope or (p / scope).is_dir()):
                return True
    for f in (p / ".package-lock.json", p.parent / "package-lock.json", p.parent / "yarn.lock",
              p.parent / "pnpm-lock.yaml"):
        try:
            text = f.read_text(errors="replace")
        except FileNotFoundError:
            continue
        urls = re.findall(r"(?:resolved|tarball)\"?:?\s+\"?(https?://[^\s\"',}]+)", text)
        if any(not _public(u) for u in urls):
            return True
    try:
        d = json.loads((p.parent / "package.json").read_text(errors="replace"))
        wants = {**(d.get("devDependencies") or {}), **(d.get("dependencies") or {})}
    except FileNotFoundError:
        return False
    except (ValueError, AttributeError, TypeError):
        return True
    return any(str(v).startswith("file:") and not (p.parent / str(v)[5:]).exists()
               for v in wants.values())


def contents(p: Path, ws: Path) -> list[str] | None:
    """What was in a package folder beyond the list that lies beside it. None
    when nobody can promise that it can be built again: then it stays."""
    def beside(*names):
        return any((p.parent / n).is_file() for n in names)
    if IN_BUILD & set(p.relative_to(ws).parts[:-1]):
        return None  # a finished build without its packages is a broken one
    if p.name == "node_modules":
        return [] if beside("package.json") and not private_source(p, ws) else None
    if not beside("requirements.txt", "pyproject.toml", "uv.lock", "Pipfile", "setup.py"):
        return None
    got = []  # a Python list rarely names every version, so the note does
    for d in p.glob("lib/python*/site-packages/*.dist-info"):
        name, _, version = d.name[:-len(".dist-info")].rpartition("-")
        line = f"{name}=={version}"
        try:
            url = json.loads((d / "direct_url.json").read_text())["url"]
            if url.startswith("file://") and not os.path.exists(unquote(url[7:])):
                return None
            line += "  # from " + url
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            return None
        got.append(line)
    return sorted(got)


def note_contents(p: Path, ws: Path, what: list[str]) -> None:
    """Say in the thread's folder what was in a package folder that goes."""
    try:
        cfg = (p / "pyvenv.cfg").read_text(errors="replace")
        v = re.search(r"^version(?:_info)?\s*=\s*(\S+)", cfg, re.M)
        kind = f"Python {v[1]}" if v else "Python"
    except OSError:
        kind = "Python"
    with open(ws / "removed-packages.md", "a", encoding="utf-8", errors="surrogateescape") as fh:
        fh.write(f"## {p.relative_to(ws)} ({kind}), removed {time.strftime('%Y-%m-%d')}\n"
                 + "".join(f"- {x}\n" for x in what) + "\n")
