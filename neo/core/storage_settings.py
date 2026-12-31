"""The storage settings: what Neo may keep in temporary files, and when it cleans.

EVERY number and switch is read here, from the first of three places that has it:

    1. saved          Settings > Storage or ``neo storage set`` (the database)
    2. server config  ``NEO_STORAGE_<NAME>`` in the instance env file or the
                      environment, for whoever installs or runs the server
    3. default        ``SHIPPED`` below, the ONE place the shipped values live

``SHIPPED`` holds starting values, not recommendations. Change one there and the
behaviour, the settings page, the command and every message follow: nothing else
in the code, the page or the docs repeats a number.

Three states. ``saved``: a super admin saved something. ``unset``: nobody did.
``unreadable``: a value cannot be read or cannot be right (start below target,
say). Then NOTHING is deleted, by any rule, and uploads fall back to the shipped
free-space amount.

Readers look again every ``_TTL_S`` seconds, so a change needs no restart.
Standard library only: the job runner and the cleaner load this as a bare module.
GB here is 2**30 bytes, like the rest of the disk code.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from neo.core import paths

GB = 1 << 30
_TTL_S = 2.0

# ---- the shipped defaults: the only copy ------------------------------------
SHIPPED: dict = {
    "budget": "20%",
    "start_pct": 70,
    "target_pct": 30,
    "warn_pct": 80,
    "idle_days": 30,
    "keep_free": "10 GB or 5%, at least 1 GB",
    "job_delay_minutes": 0,
    "unused_days": 2,
    "unused_days_blind": 14,
    "upload_wait_seconds": 25,
    "retry_minutes": 60,
    "clean_jobs": True,
    "clean_over_budget": True,
    "clean_idle": True,
    "clean_for_uploads": True,
}


@dataclass(frozen=True)
class Spec:
    key: str
    kind: str          # amount | number | switch
    label: str
    help: str
    unit: str = ""
    lo: float = 0
    hi: float = 0


SPECS: tuple[Spec, ...] = (
    Spec("budget", "amount", "Space for temporary files",
         "How much Neo's own temporary files may take together: job folders, "
         "copies of code, installed packages, build output. A percent of the "
         "disk or an amount in GB."),
    Spec("start_pct", "number", "Start cleaning at",
         "When temporary files pass this share of their space, cleaning starts.",
         "%", 1, 100),
    Spec("target_pct", "number", "Clean down to",
         "Cleaning stops as soon as temporary files are back to this share.",
         "%", 0, 99),
    Spec("clean_over_budget", "switch", "Clean when over the start point",
         "Delete the longest-unused leftovers that can be made again. Off: "
         "nothing is deleted for being over."),
    Spec("unused_days", "number", "Unused for at least",
         "A leftover used more recently than this is never deleted by itself.",
         "days", 0, 3650),
    Spec("unused_days_blind", "number", "Unused, on a drive that keeps no read times",
         "Some drives do not note when a file was read, so only changes show. "
         "There a leftover has to be this old.", "days", 0, 3650),
    Spec("retry_minutes", "number", "Wait before trying again",
         "After a cleaning that could not free enough, wait this long before "
         "the next automatic one. The wait doubles each time, up to a day.", "minutes", 1, 100000),
    Spec("clean_jobs", "switch", "Delete a job's temporary folder when it ends",
         "Every background job gets its own temporary folder. Results, "
         "attachments, notes and logs are kept."),
    Spec("job_delay_minutes", "number", "Keep a finished job's folder for",
         "Time to look into the temporary folder after the job ended.",
         "minutes", 0, 100000),
    Spec("clean_idle", "switch", "Clean threads nobody uses",
         "Remove working files of threads that have been quiet for long. "
         "Attachments, documents, notes, databases, keys and files named in the "
         "chat are kept."),
    Spec("idle_days", "number", "A thread is quiet after",
         "Days without a message or a changed file.", "days", 1, 3650),
    Spec("keep_free", "amount", "Always keep free for the server",
         "An upload is refused when it would leave less than this. A percent of "
         "the disk, an amount, or both: \"A or B\" takes the smaller, "
         "\"at least C\" sets a minimum."),
    Spec("clean_for_uploads", "switch", "Make room when an upload does not fit",
         "Clean temporary files first, and refuse the file only if there is "
         "still no room."),
    Spec("upload_wait_seconds", "number", "An upload waits up to",
         "How long one upload request waits for that cleaning. After that the "
         "app keeps trying by itself.", "seconds", 0, 90),
    Spec("warn_pct", "number", "Warn when the disk is",
         "Super admins get one notice when the whole disk is this full.",
         "% full", 1, 100),
)
BY_KEY = {s.key: s for s in SPECS}


class SettingError(ValueError):
    """A value that cannot be used. The text is shown to the person."""


# ---- amounts ----------------------------------------------------------------
_ONE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(%|percent|tb|gb|mb)\s*$", re.I)


def _one(text: str, total: int) -> float:
    m = _ONE.match(text)
    if not m:
        raise SettingError(f"'{text.strip()}' is not an amount. Write it like 15% or 100 GB.")
    n, unit = float(m.group(1)), m.group(2).lower()
    if unit in ("%", "percent"):
        if n > 100:
            raise SettingError(f"{text.strip()} is more than the whole disk.")
        return total * n / 100.0
    return n * {"tb": 1024 * GB, "gb": GB, "mb": GB / 1024}[unit]


def amount(value, total: int) -> int:
    """Bytes meant by ``20%``, ``100 GB``, ``10 GB or 5%, at least 1 GB``."""
    main, _, least = str(value).partition("at least")
    main = main.strip().rstrip(",").strip()
    got = min(_one(p, total) for p in re.split(r"\bor\b", main, flags=re.I)) if main else 0.0
    if least.strip():
        got = max(got, _one(least, total))
    elif not main:
        raise SettingError("Write an amount like 15% or 100 GB.")
    return int(got)


def gb(n: float) -> str:
    v = n / GB
    if v >= 100 or not n:
        return f"{v:.0f} GB"
    num, unit = (v, "GB") if v >= 0.1 else (n / (1 << 20), "MB")
    return f"{num:.1f}".removesuffix(".0") + " " + unit


def disk(path: Path | None = None) -> tuple[int, int, int]:
    """(total, used, free) of the disk Neo's workspaces are on."""
    p = Path(path or paths.workspace_base())
    while not p.exists() and p != p.parent:
        p = p.parent
    d = shutil.disk_usage(p)
    return d.total, d.used, d.free


# ---- one value --------------------------------------------------------------
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def clean_value(key: str, raw):
    """``raw`` in the type of ``key``, or SettingError with a plain reason."""
    s = BY_KEY.get(key)
    if s is None:
        raise SettingError(f"There is no storage setting called '{key}'.")
    if s.kind == "switch":
        if isinstance(raw, bool):
            return raw
        t = str(raw).strip().lower()
        if t in _TRUE or t in _FALSE:
            return t in _TRUE
        raise SettingError(f"{s.label}: write on or off, not '{raw}'.")
    if s.kind == "amount":
        text = " ".join(str(raw).split())
        try:
            amount(text, 1000 * GB)
        except SettingError as e:
            raise SettingError(f"{s.label}: {e}") from None
        return text
    if isinstance(raw, bool):
        raise SettingError(f"{s.label}: write a number.")
    try:
        n = float(str(raw).strip().rstrip("%").strip())
    except ValueError:
        raise SettingError(f"{s.label}: '{raw}' is not a number.") from None
    if not (s.lo <= n <= s.hi):          # also refuses nan
        raise SettingError(f"{s.label}: {n:g} is outside {s.lo:g} to {s.hi:g}.")
    return int(n) if n == int(n) else n


def check_together(v: dict, total: int) -> None:
    """Refuse combinations that cannot work, with a plain reason."""
    room = amount(v["budget"], total)
    if room <= 0:
        raise SettingError("The space for temporary files cannot be 0. To stop "
                           "cleaning, switch the rule off instead.")
    if room > total:
        raise SettingError(f"The space for temporary files ({gb(room)}) is more "
                           f"than this server's disk ({gb(total)}).")
    if v["target_pct"] >= v["start_pct"]:
        raise SettingError(
            f"\"{BY_KEY['target_pct'].label}\" ({v['target_pct']:g}%) must be below "
            f"\"{BY_KEY['start_pct'].label}\" ({v['start_pct']:g}%).")
    if amount(v["keep_free"], total) >= total:
        raise SettingError("The space kept free is as large as the whole disk, so "
                           "no file could ever be uploaded.")


# ---- server config ----------------------------------------------------------
_PREFIXES = ("NEO_", "ECHO_")
_LINE = re.compile(r"^\s*(?:export\s+)?((?:NEO|ECHO)_(?:STORAGE_[A-Z_]+|UPLOAD_MIN_FREE_(?:GB|PCT)))"
                   r"\s*=\s*(.*?)\s*$")


def config_name(key: str) -> str:
    return "NEO_STORAGE_" + key.upper()


def _file_config() -> dict[str, str]:
    """Only the storage lines of the instance env file, read now, so an edit
    counts without a restart. A file this account may not read = none."""
    out: dict[str, str] = {}
    try:
        with open(paths.env_file(), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = _LINE.match(line)
                if m:
                    val = m.group(2)
                    if len(val) > 1 and val[0] == val[-1] and val[0] in "\"'":
                        val = val[1:-1]
                    out[m.group(1)] = val
    except OSError:
        pass
    return out


def server_config() -> dict[str, tuple[str, str]]:
    """{key: (raw value, the name it was set under)}. The file wins over the
    process environment, which can be older than the file."""
    fromfile = _file_config()

    def look(bare: str):
        for src in (fromfile, os.environ):
            for p in _PREFIXES:
                if (src.get(p + bare) or "").strip():
                    return src[p + bare].strip(), p + bare
        return None

    out = {}
    for s in SPECS:
        hit = look("STORAGE_" + s.key.upper())
        if hit:
            out[s.key] = hit
    if "keep_free" not in out:           # the names used before this page existed
        g, p = look("UPLOAD_MIN_FREE_GB"), look("UPLOAD_MIN_FREE_PCT")
        if g and p:
            out["keep_free"] = (f"{g[0]} GB, at least {p[0]}%", f"{g[1]} and {p[1]}")
        elif g or p:
            out["keep_free"] = (f"{g[0]} GB", g[1]) if g else (f"{p[0]}%", p[1])
    return out


# ---- the resolved policy ----------------------------------------------------
SAVED, UNSET, UNREADABLE = "saved", "unset", "unreadable"


@dataclass
class Policy:
    state: str
    values: dict
    source: dict = field(default_factory=dict)   # key -> saved | config | default
    reason: str = ""
    fresh: bool = False       # installed with this feature, so all rules are on
    saved: dict = field(default_factory=dict)
    config: dict = field(default_factory=dict)

    def __getitem__(self, key):
        return self.values[key]

    @property
    def readable(self) -> bool:
        return self.state != UNREADABLE

    def on(self, switch: str) -> bool:
        """May this rule delete anything right now?"""
        if not self.readable or not self.values[switch]:
            return False
        return switch != "clean_idle" or self.idle_agreed

    @property
    def idle_agreed(self) -> bool:
        """A server that was updated keeps its quiet threads until somebody
        saved a storage setting (or set the rule in the server config)."""
        return (self.fresh or self.state == SAVED
                or self.source.get("clean_idle") == "config"
                or self.source.get("idle_days") == "config")

    def budget(self, total: int) -> int:
        return amount(self.values["budget"], total)

    def start(self, total: int) -> int:
        return int(self.budget(total) * self.values["start_pct"] / 100)

    def target(self, total: int) -> int:
        return int(self.budget(total) * self.values["target_pct"] / 100)

    def keep_free(self, total: int) -> int:
        return amount(self.values["keep_free"], total)


def resolve(saved: dict | None, fresh: bool, total: int,
            config: dict | None = None) -> Policy:
    """The three layers in order. Never raises: a bad value = unreadable."""
    config = server_config() if config is None else config
    own = {k: v for k, v in (saved or {}).items() if k in BY_KEY}
    values, source = {}, {}
    state = UNSET if saved is None else SAVED
    reason = ""
    for s in SPECS:
        layers = ([("saved", own[s.key], "the saved setting")] if s.key in own else [])
        if s.key in config:
            layers.append(("config", config[s.key][0],
                           f"the server config ({config[s.key][1]})"))
        layers.append(("default", SHIPPED[s.key], "the shipped default"))
        where, raw, name = layers[0]
        try:
            values[s.key], source[s.key] = clean_value(s.key, raw), where
        except SettingError as e:
            reason = reason or f"{name[0].upper()}{name[1:]} cannot be used. {e}"
            values[s.key], source[s.key] = SHIPPED[s.key], where
    if not reason:
        try:
            check_together(values, total)
        except SettingError as e:
            reason = str(e)
    if reason:
        state = UNREADABLE
        values["keep_free"] = SHIPPED["keep_free"]
    return Policy(state, values, source, reason, fresh, own, config)


# ---- reading what is saved --------------------------------------------------
def storage_dir() -> Path:
    return paths.data() / "storage"


def effective_file() -> Path:
    """The settings in force, for accounts that may not read the database."""
    return storage_dir() / "effective.json"


def read_json(p: Path) -> dict:
    try:
        d = json.loads(Path(p).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def own(p: Path) -> None:
    """A server whose web app runs as root leaves the storage files to the
    account that does the cleaning."""
    if os.geteuid() == 0:
        try:
            pw = paths.service_pw()
            os.chown(p, pw.pw_uid, pw.pw_gid)
        except Exception:  # noqa: BLE001 -- no such account on this machine
            pass


def make_dir() -> None:
    if not storage_dir().is_dir():
        storage_dir().mkdir(parents=True, exist_ok=True)
        own(storage_dir())


def write_json(p: Path, data: dict, mode: int = 0o644) -> None:
    p = Path(p)
    if p.parent == storage_dir():
        make_dir()
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(tmp, mode)
        if p.parent == storage_dir():
            own(tmp)
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


def _read_saved(db: Path) -> tuple[dict | None, bool]:
    """(what is saved or None, fresh install). Raises when it cannot be read."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        row = con.execute("SELECT storage_policy, storage_fresh FROM org_settings "
                          "WHERE id = 1").fetchone()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e) or "no such column" in str(e):
            return None, False           # a database from before this feature
        raise
    finally:
        con.close()
    if row is None:
        return None, False
    if row[0] is None or row[0] == "":
        return None, bool(row[1])
    got = json.loads(row[0])
    if not isinstance(got, dict):
        raise ValueError("not an object")
    return got, bool(row[1])


_cache: dict = {}
_lock = threading.Lock()


def forget() -> None:
    with _lock:
        _cache.clear()


def policy(fresh: bool = False, db: Path | None = None) -> Policy:
    """The settings in force. Never raises."""
    db = Path(db or paths.state_db_path())
    with _lock:
        hit = _cache.get(str(db))
        if hit and not fresh and time.monotonic() - hit[0] < _TTL_S:
            return hit[1]
    p = _load(db)
    with _lock:
        _cache[str(db)] = (time.monotonic(), p)
    return p


def _load(db: Path) -> Policy:
    try:
        total = disk()[0]
    except OSError as e:
        return Policy(UNREADABLE, dict(SHIPPED), {k: "default" for k in SHIPPED},
                      f"The disk cannot be read ({e.strerror}).")
    try:
        there = db.exists() and os.access(db, os.R_OK)
        if not there:
            # The database exists but not for this account, or not yet at all.
            eff = read_json(effective_file())
            if eff.get("values"):
                p = resolve(eff["values"], bool(eff.get("fresh")), total, {})
                p.source = eff.get("source") or p.source
                p.state = eff.get("state", UNREADABLE) if p.readable else UNREADABLE
                p.reason = p.reason or eff.get("reason", "")
                return p
            if db.exists() or not os.access(db.parent, os.X_OK):
                p = resolve(None, False, total)
                p.state, p.reason = UNREADABLE, "This account may not read the settings."
                return p
            p = resolve(None, False, total)      # which server is this? delete nothing
            p.state, p.reason = UNREADABLE, "The settings database was not found."
            return p
        saved, fresh = _read_saved(db)
    except (OSError, sqlite3.Error, ValueError) as e:
        p = resolve(None, False, total)
        p.state = UNREADABLE
        p.reason = f"The saved storage settings cannot be read ({type(e).__name__})."
        p.values["keep_free"] = SHIPPED["keep_free"]
        return p
    return resolve(saved, fresh, total)


def publish(p: Policy) -> None:
    """Write the settings in force where job accounts can read them."""
    now = {"state": p.state, "reason": p.reason, "values": p.values,
           "source": p.source, "fresh": p.fresh}
    if read_json(effective_file()) != now:
        write_json(effective_file(), now)


# ---- changing ---------------------------------------------------------------
def with_changes(saved: dict | None, changes: dict, total: int) -> dict:
    """What to store after ``changes`` ({key: value}, None = back to default).
    Refuses anything that would not work together. Unknown keys already stored
    (another version's) are kept as they are."""
    new = dict(saved or {})
    for k, raw in changes.items():
        if k not in BY_KEY:
            raise SettingError(f"There is no storage setting called '{k}'.")
        if raw is None:
            new.pop(k, None)
        else:
            new[k] = clean_value(k, raw)
    p = resolve(new, False, total)
    if not p.readable:
        raise SettingError(p.reason)
    return new


def show_value(key: str, v) -> str:
    s = BY_KEY[key]
    if s.kind == "switch":
        return "on" if v else "off"
    if s.kind == "amount":
        return str(v)
    return f"{v:g}{'' if s.unit.startswith('%') else ' '}{s.unit}".strip()


def meaning(key: str, p: Policy, total: int) -> str:
    """What the value comes to on this server, or ''."""
    try:
        if key == "budget":
            return f"{gb(p.budget(total))} of this server's {gb(total)}"
        if key == "start_pct":
            return f"above {gb(p.start(total))}"
        if key == "target_pct":
            return f"{gb(p.target(total))}"
        if key == "keep_free":
            return f"{gb(p.keep_free(total))} on this server"
        if key == "warn_pct":
            return f"{gb(total * p[key] / 100)} used of {gb(total)}"
    except SettingError:
        pass
    if key == "clean_idle" and p[key] and not p.idle_agreed:
        return "not running yet: it starts when you save a storage setting"
    return ""


def rows(p: Policy, total: int) -> list[dict]:
    """Every setting for the page and the command: value, source, meaning."""
    out = []
    for s in SPECS:
        fallback = resolve({k: v for k, v in p.saved.items() if k != s.key}, p.fresh,
                           total, p.config).values[s.key] if p.saved else p.values[s.key]
        out.append({
            "key": s.key, "kind": s.kind, "label": s.label, "help": s.help,
            "unit": s.unit, "min": s.lo, "max": s.hi, "value": p.values[s.key],
            "text": show_value(s.key, p.values[s.key]),
            "source": p.source.get(s.key, "default"),
            "source_name": (p.config.get(s.key) or ("", config_name(s.key)))[1],
            "meaning": meaning(s.key, p, total),
            "reset_to": show_value(s.key, fallback),
            "shipped": show_value(s.key, SHIPPED[s.key])})
    return out


def explain(p: Policy, total: int) -> list[str]:
    """The rules in plain sentences, from the live values."""
    if not p.readable:
        return [f"{p.reason} Until that is fixed Neo deletes nothing."]
    out = []
    jobs = "Each background job gets its own temporary folder. "
    if p.on("clean_jobs"):
        late = p["job_delay_minutes"]
        out.append(jobs + ("It is deleted as soon as the job ends." if not late else
                           f"It is deleted {late:g} minutes after the job ends."))
    else:
        out.append(jobs + "It stays after the job ends, because that rule is off.")
    if p.on("clean_over_budget"):
        out.append(f"When temporary files pass {gb(p.start(total))}, Neo deletes the "
                   f"longest-unused leftovers until they are back at {gb(p.target(total))}. "
                   f"Anything used in the last {p['unused_days']:g} days stays.")
    else:
        out.append("Nothing is deleted for taking too much space, because that rule is off.")
    if p.on("clean_idle"):
        out.append(f"Working files of threads that were quiet for {p['idle_days']:g} days "
                   "are removed, in one check a day.")
    elif p["clean_idle"]:
        out.append(f"Threads quiet for {p['idle_days']:g} days are not cleaned yet. "
                   "This server was set up before that rule existed, so it starts only "
                   "after you save a storage setting.")
    else:
        out.append("Quiet threads are not cleaned, because that rule is off.")
    keep = gb(p.keep_free(total))
    out.append(f"{keep} always stays free for the server. " + (
        "A file that does not fit makes Neo clean first; it is refused only if there "
        "is still no room." if p.on("clean_for_uploads") else
        "A file that does not fit is refused."))
    return out


KEPT = ("Attachments, documents, notes, databases, backups, keys, job logs and results, "
        "files named in a chat, code that is not saved anywhere else, and anything a "
        "running job, an app or a link uses.")
