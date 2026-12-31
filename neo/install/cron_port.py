#!/usr/bin/env python3
"""Carry the old service user's crontab over to a packaged Neo box.

The legacy cutover used to DELETE the old user's crontab. A box that has run
for a while can have many jobs there (the detach spooler, a certificate
renewal, app collectors, ...), all naming the old checkout and its venv. This
module PORTS them.

    python3 -I cron_port.py plan  --crontab FILE [layout flags]
    python3 -I cron_port.py apply --crontab FILE [layout flags] [--no-system]
    python3 -I cron_port.py remove --user neo      # rollback: drop what apply added

Every job gets ONE verdict, and none is dropped silently:

  PORT     the line is rewritten to the packaged paths and installed in the
           service user's crontab, wrapped in ``neo-cron-env`` (cron has no
           environment; the units get theirs from /etc/neo/neo.env).
  SPOOL    the detach spooler: the packaged ``tools/detach.py`` line for the
           service user's own spool (``tools/detach.py`` also re-installs it
           on every ``launch``).
  REPLACE  a packaged unit already does it (named; ``apply`` enables it and
           FAILS when the unit is not installed, so the gap is loud).
  ROOT     needs root (a reload of nginx): a systemd timer, not a crontab line.
  DROP     dead. Only a rule in this server's own rules file can say so, and it
           has to give the reason: an unknown line is PORTed generically and
           flagged ``unreviewed``.

What one server's jobs are is not in this file. A box with jobs that need more
than the general treatment says so in a LOCAL RULES FILE, which stays on that
box: ``--rules FILE``, else ``<etc>/cron-port-rules.json`` if it is there
(--etc is /etc/neo by default). Only root (or whoever runs this) may own it and
nobody else may be able to write it. Its rules are tried first, in order:

    {"version": 1, "rules": [
      {"match": "nightly-report", "verdict": "PORT", "name": "nightly-report",
       "why": "mails a summary", "outward": true,
       "needs": ["file:bin/nightly-report.sh", "tree:.report-data"]},
      {"match": "old-check\\.py", "verdict": "DROP", "name": "old-check",
       "why": "what it checked is gone"}]}

  match    a regular expression, looked for in the whole crontab line
  verdict  PORT or DROP
  name     what to call the job (optional)
  why      shown in the plan; DROP must have one
  outward  true for a job that reaches other people or machines (optional)
  needs    files and folders in the old home the job needs, relative to it
           (optional). Without it, the scripts the line names are found by
           themselves; a key or a data folder has to be listed.

stdlib only: the cutover runs it from the signed artifact, before any install.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

BEGIN = "# >>> neo-cron-port (cutover): jobs carried from the old user's crontab"
END = "# <<< neo-cron-port"
TAG = "neo-cron-port"
SPOOL_TAG = "# echo-detach-spool"        # tools/detach.py CRON_TAG (spool lines are its own)
UNIT_DIR = Path("/etc/systemd/system")
RULES_FILE = "cron-port-rules.json"      # in the settings folder; see above
CARRIED = "carried from the old crontab"  # in the description of a unit apply() wrote: remove() finds it by this


# ------------------------------------------------------------------ layout
@dataclass
class Layout:
    old_root: str
    old_home: str
    data: str = "/var/lib/neo"
    code: str = "/opt/neo/current"  # install-path-ok: default, --code overrides
    prefix: str = "/opt/neo"  # install-path-ok: default, --prefix overrides
    svc_home: str = "/var/lib/neo/home"
    apps: str = ""
    etc: str = "/etc/neo"
    user: str = "neo"

    def __post_init__(self):
        self.old_root = self.old_root.rstrip("/")
        self.old_home = self.old_home.rstrip("/")
        self.apps = self.apps or f"{self.data}/apps"

    @property
    def locks(self) -> str:
        return f"{self.data}/locks"

    @property
    def wrapper(self) -> str:
        return f"{self.prefix}/bin/neo-cron-env"

    def prefix_map(self) -> list[tuple[str, str]]:
        """Old absolute prefix -> new: the RESTORE's own map (neo_restore.Target),
        imported from the directory this file ships in. A path rewritten in a
        database and the same path in a crontab are one decision, so there is
        no second copy of the table to drift."""
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import neo_restore as NR  # noqa: E402
        t = NR.Target(data=Path(self.data), etc=Path(self.etc), code=Path(self.code),
                      creds=Path(self.data) / "credentials", apps=Path(self.apps),
                      svc_home=Path(self.svc_home), service_user=self.user,
                      src_root=self.old_root, src_home=self.old_home)
        return t.prefix_map()

    def remap(self, text: str) -> str:
        for old, new in self.prefix_map():
            text = text.replace(old, new)
        # a lock under the shared /tmp is owned by the OLD user and (with
        # fs.protected_regular) cannot be opened by the new one: own dir.
        return re.sub(r"(?<![\w/.-])/tmp/([\w.-]+\.lock)\b", lambda m: f"{self.locks}/{m.group(1)}", text)


# ------------------------------------------------------------------ parsing
def split_comment(cmd: str) -> tuple[str, str]:
    """('command', 'tag text') split at the first ' # ' outside quotes."""
    sq = dq = False
    for i, ch in enumerate(cmd):
        if ch == "'" and not dq:
            sq = not sq
        elif ch == '"' and not sq:
            dq = not dq
        elif ch == "#" and not sq and not dq and i > 0 and cmd[i - 1] in " \t":
            return cmd[:i].rstrip(), cmd[i + 1:].strip()
    return cmd.strip(), ""


_SCHED5 = re.compile(r"^\s*((?:\S+\s+){4}\S+)\s+(.*)$")
_SCHEDAT = re.compile(r"^\s*(@\w+)\s+(.*)$")


def parse(text: str) -> list["Job"]:
    jobs = []
    for raw in text.splitlines():
        line = raw.rstrip()
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", s):     # a crontab VAR=value line
            continue
        m = _SCHEDAT.match(line) or _SCHED5.match(line)
        if not m:
            continue
        cmd, tag = split_comment(m.group(2))
        jobs.append(Job(raw=raw, schedule=m.group(1).strip(), command=cmd, tag=tag))
    return jobs


@dataclass
class Job:
    raw: str
    schedule: str
    command: str
    tag: str
    name: str = ""
    verdict: str = "PORT"
    why: str = ""
    outward: bool = False
    needs: list = field(default_factory=list)   # home assets the command needs
    new_line: str = ""
    unreviewed: bool = False


# (regex, verdict, name, why, outward, what it needs), tried in order against the
# whole raw line, after the box's own rules file.
RULES = [
    (r"detach\.py spool", "SPOOL", "detach-spool",
     "every `neo detach` job starts from this spooler; replaced by the packaged tools/detach.py "
     "line for the service user's own spool (detach.py re-installs it on every launch)", False, []),
    (r"systemctl start [\w-]*disk-reaper|disk_reaper\.py", "REPLACE", "disk-reaper",
     "neo-disk-reaper.timer runs the packaged tools/disk_reaper.py; the cutover installs the "
     "'reaper' group", False, ["unit:neo-disk-reaper.timer"]),
    (r"claude-update\.sh|\bclaude update\b", "REPLACE", "claude-update",
     "neo-updater.timer: a release pins its own claude-agent-sdk/CLI, and the release "
     "venv is read-only, so an upgrade in place is neither possible nor needed", False,
     ["unit:neo-updater.timer"]),
    (r"acme/renew\.sh", "ROOT", "cert-renew",
     "certbot must reload nginx; a packaged service user has no sudo, so this is a root systemd "
     "timer (neo-cert-renew.timer). The certs stay in the old home: the old nginx site "
     "references them there", True, []),
]


class RulesError(Exception):
    """The box's own rules file cannot be used; said in full, nothing is guessed."""


def load_rules(path: Path) -> list[tuple]:
    """The box's own rules, in the shape of RULES. Read as it is on disk, never
    through a link, and only if nobody but its owner (root, or whoever runs
    this) can write it: a rule decides what is copied and what is left behind."""
    def bad(why: str):
        raise RulesError(f"{path}: {why}")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as e:
        bad(e.strerror)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            bad("not a regular file")
        if st.st_uid not in (0, os.geteuid()) or st.st_mode & 0o022:
            bad("only root may own it and nobody else may be able to write it")
        raw = f.read(1 << 20)
    try:
        doc = json.loads(raw)
    except ValueError as e:
        bad(f"not JSON ({e})")
    if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("rules"), list):
        bad('expected {"version": 1, "rules": [...]}')
    out = []
    for n, r in enumerate(doc["rules"], 1):
        if not isinstance(r, dict):
            bad(f"rule {n} is not an object")
        extra = set(r) - {"match", "verdict", "name", "why", "outward", "needs"}
        if extra:
            bad(f"rule {n}: unknown key {sorted(extra)[0]!r}")
        match, verdict, why, needs = r.get("match"), r.get("verdict"), r.get("why", ""), r.get("needs", [])
        if not isinstance(match, str) or not match:
            bad(f"rule {n}: no match")
        try:
            re.compile(match)
        except re.error as e:
            bad(f"rule {n}: match: {e}")
        if verdict not in ("PORT", "DROP"):
            bad(f"rule {n}: verdict is PORT or DROP")
        if not isinstance(why, str) or (verdict == "DROP" and not why.strip()):
            bad(f"rule {n}: why has to say why the job is dropped")
        name = r.get("name", "")
        if not isinstance(name, str) or not re.fullmatch(r"[\w.-]{0,60}", name):
            bad(f"rule {n}: name is letters, digits, dot, dash and underscore")
        if not isinstance(r.get("outward", False), bool):
            bad(f"rule {n}: outward is true or false")
        for need in needs if isinstance(needs, list) else [None]:
            kind, _, rel = need.partition(":") if isinstance(need, str) else ("", "", "")
            if kind not in ("file", "tree") or not rel or rel.startswith("/") or ".." in Path(rel).parts \
                    or not Path(rel).parts:
                bad(f"rule {n}: needs are file:<path> or tree:<folder>, relative to the old home")
        out.append((match, verdict, name, why, r.get("outward", False), list(needs)))
    return out


def find_rules(given: str, etc: str) -> tuple[list[tuple], str]:
    """(rules, the file they came from or '')."""
    path = Path(given) if given else Path(etc) / RULES_FILE
    if not given and not os.path.lexists(path):
        return [], ""
    return load_rules(path), str(path)


def _own_name(job: Job) -> str:
    tag = re.sub(r"[^\w.-]+", "-", job.tag.split("(")[0].split(" ")[0]).strip("-")
    if tag:
        return tag
    try:
        last = shlex.split(job.command.replace("&&", " ; "), posix=True)[-1]
    except (ValueError, IndexError):        # an unclosed quote, or no command
        last = "job"
    return re.sub(r"[^\w.-]+", "-", Path(last).name)[:40]


def classify(job: Job, rules: list = ()) -> Job:
    for rx, verdict, name, why, outward, needs in [*rules, *RULES]:
        if re.search(rx, job.raw):
            job.verdict, job.name, job.why = verdict, name or _own_name(job), why or "this server's own rule"
            job.outward, job.needs = outward, list(needs)
            return job
    job.name = _own_name(job)
    job.verdict = "PORT"
    job.why = "workspace/app script: same schedule and lock, paths and venv remapped, runs as the service user"
    # a line that names nothing we know (no tag, no workspace/app path) was not reviewed
    job.unreviewed = not job.tag
    return job


def scripts_in_home(command: str, lay: Layout) -> list[str]:
    """What the line itself names in the old home and the restore does not bring:
    a script by its path, the folder of a leading `cd`."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import legacy_map as LM  # noqa: E402
    known, out = {d for d, _ in LM.HOME_DIRS}, []
    for m in re.finditer(re.escape(lay.old_home) + r"/([\w./+-]+)", command):
        rel = m.group(1).rstrip("/")
        if not rel or ".." in Path(rel).parts or any(rel == d or rel.startswith(d + "/") for d in known):
            continue
        cd = re.search(r"(?:^|[;&|(]\s*)cd\s+[\"']?$", command[:m.start()])
        need = f"tree:{rel}" if cd else f"file:{rel}" if rel.endswith((".sh", ".py")) else ""
        if need and need not in out:
            out.append(need)
    return out


def port_command(job: Job, lay: Layout) -> str:
    """The new crontab line for a PORT job."""
    cmd = lay.remap(job.command)
    wrapped = f"{lay.wrapper} /bin/sh -c {shlex.quote(cmd)}"
    wrapped = wrapped.replace("%", "\\%")          # cron turns a bare % into a newline
    return f"{job.schedule} {wrapped} # {TAG}:{job.name}"


def spool_line(lay: Layout) -> str:
    sp = f"{lay.data}/jobs/spool"            # tools/detach.py: the service user's spool
    log = f"{lay.data}/jobs/spool.log"
    q = shlex.quote
    return (f"* * * * * NEO_DETACH_SPOOL={q(sp)} /usr/bin/python3 {q(lay.code + '/tools/detach.py')} "
            f"spool >> {q(log)} 2>&1 {SPOOL_TAG}:{sp}")


def build_plan(crontab_text: str, lay: Layout, rules: list = ()) -> list[Job]:
    jobs = [classify(j, rules) for j in parse(crontab_text)]
    for j in jobs:
        if j.verdict == "PORT":
            j.needs = j.needs or scripts_in_home(j.command, lay)
            j.new_line = port_command(j, lay)
        elif j.verdict == "SPOOL":
            j.new_line = spool_line(lay)
    return jobs


def render(jobs: list[Job]) -> str:
    out = [f"  {len(jobs)} job(s) in the old crontab; every one has a verdict:"]
    for j in jobs:
        flag = " [OUTWARD]" if j.outward else ""
        flag += " [UNREVIEWED: ported generically]" if j.unreviewed else ""
        out.append(f"    {j.verdict:<7} {j.name:<28}{flag}")
        out.append(f"            {j.why}")
    c = {}
    for j in jobs:
        c[j.verdict] = c.get(j.verdict, 0) + 1
    out.append("  totals: " + ", ".join(f"{k} {v}" for k, v in sorted(c.items())))
    return "\n".join(out)


# ------------------------------------------------------------------ apply
def _run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def _owner(user: str):
    try:
        p = pwd.getpwnam(user)
        return p.pw_uid, p.pw_gid
    except KeyError:
        return None


@contextlib.contextmanager
def _acting_as(user: str):
    """Work in the folders USER owns as USER: root would follow a link planted
    there. Only the acting account changes; none of USER's code runs here."""
    ids = _owner(user) if os.geteuid() == 0 else None
    if not ids:
        yield
        return
    groups, gid = os.getgroups(), os.getegid()
    try:
        os.setgroups([])
        os.setegid(ids[1])
        os.seteuid(ids[0])
        yield
    finally:
        os.seteuid(0)
        os.setegid(gid)
        os.setgroups(groups)


def _owner_of(folder: str) -> str:
    try:
        return pwd.getpwuid(os.stat(folder).st_uid).pw_name
    except (OSError, KeyError):
        return "root"


def _write(path: Path, text: str, mode: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def wrapper_source(lay: Layout) -> str:
    """neo-cron-env: cron has no environment, a unit has the unit's. This gives
    a cron job EXACTLY a neo unit's: NEO_HOME/NEO_DATA/HOME + /etc/neo/neo.env
    (systemd EnvironmentFile syntax: KEY=VALUE, optional quotes, # comments)."""
    return f'''#!/usr/bin/python3 -I
# neo-cron-env <cmd...>: run <cmd> with the environment of a neo-* unit. Installed by the cutover.
import os, sys
env = {{"PATH": "/usr/local/bin:/usr/bin:/bin", "NEO_HOME": {lay.code!r}, "NEO_DATA": {lay.data!r},
       "HOME": {lay.svc_home!r}, "PYTHONUNBUFFERED": "1"}}
try:
    for line in open({lay.etc + "/neo.env"!r}):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\\"":
            v = v[1:-1]
        if k:
            env.setdefault(k, v)
except OSError as e:
    sys.stderr.write("neo-cron-env: cannot read neo.env: %s\\n" % e)
    sys.exit(78)
if len(sys.argv) < 2:
    sys.exit(64)
os.execvpe(sys.argv[1], sys.argv[1:], env)
'''


def _copy_text_remapped(src: Path, dst: Path, lay: Layout, user: str):
    with _acting_as(_owner_of(lay.old_home)):   # a link there must not show it root's files
        data, mode = src.read_bytes(), src.stat().st_mode & 0o777
    if src.suffix in (".sh", ".py", ".conf", ".txt") or data[:2] == b"#!":
        try:
            data = lay.remap(data.decode()).encode()
        except UnicodeDecodeError:
            pass
    with _acting_as(user):
        dst.parent.mkdir(parents=True, exist_ok=True)
        new = dst.with_name(f".{dst.name}.port")
        new.unlink(missing_ok=True)
        with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(data)
        os.chmod(new, mode)
        os.replace(new, dst)


def copy_assets(jobs: list[Job], lay: Layout) -> list[str]:
    done = []
    seen = set()
    for j in jobs:
        for need in j.needs:
            kind, _, rel = need.partition(":")
            if kind == "unit" or need in seen:
                continue
            seen.add(need)
            src, dst = Path(lay.old_home) / rel, Path(lay.svc_home) / rel
            try:
                if kind == "file" and src.is_file():
                    _copy_text_remapped(src, dst, lay, lay.user)
                    if rel.startswith(".ssh/"):
                        with _acting_as(lay.user):
                            os.chmod(dst.parent, 0o700)
                    done.append(f"{rel} -> {dst}")
                elif kind == "tree" and src.is_dir():
                    for p in sorted(src.rglob("*")):
                        if p.is_file() and not p.is_symlink():
                            _copy_text_remapped(p, dst / p.relative_to(src), lay, lay.user)
                    with _acting_as(lay.user):
                        dst.mkdir(parents=True, exist_ok=True)
                    done.append(f"{rel}/ -> {dst}/")
                else:
                    done.append(f"MISSING {need} (job will fail until it exists)")
            except OSError as e:
                done.append(f"MISSING {need} ({e.strerror}: {e.filename}; job will fail until it exists)")
    return done


def rewrite_scripts(jobs: list[Job], lay: Layout) -> list[str]:
    """The restore copies <data>/apps and the workspaces verbatim, but a collector there
    often hardcodes the OLD root (a DB path, a sys.path.insert).
    Otherwise the collectors die with 'unable to open database
    file' because the neo user cannot read the old checkout. Remap the old prefixes in the .py/.sh files
    next to each ported command (its `cd` dir and its script's dir, not recursive), keeping
    the original as <file>.pre-cutover. Anything still naming the old tree is reported."""
    out, dirs = [], set()
    data = Path(lay.data).resolve()
    for j in jobs:
        if j.verdict != "PORT" or not j.new_line:
            continue
        for tok in re.findall(r"[\w./-]+", j.new_line):
            if not tok.startswith("/"):
                continue
            p = Path(tok)
            try:
                cand = p if p.is_dir() else (p.parent if p.suffix in (".py", ".sh") else None)
                if cand and cand.is_dir() and (cand.resolve() == data or data in cand.resolve().parents):
                    dirs.add(cand)
            except OSError:     # a folder closed to Neo's user is not in <data>
                continue
    for d in sorted(dirs):
        for f in sorted(d.iterdir()):
            if f.suffix not in (".py", ".sh") or not f.is_file() or f.is_symlink():
                continue
            try:
                old = f.read_text()
            except (UnicodeDecodeError, OSError):
                continue
            new = lay.remap(old)
            # a bare root (a sys.path.insert of it) has no trailing '/', which the map keys need
            new = re.sub(re.escape(lay.old_root) + r"(?![\w/.-])", lay.code, new)
            new = re.sub(re.escape(lay.old_home) + r"(?![\w/.-])", lay.svc_home, new)
            if new != old:
                bak = f.with_name(f.name + ".pre-cutover")
                try:
                    mode = f.stat().st_mode & 0o777
                    if not bak.exists():
                        _write(bak, old, mode)
                    _write(f, new, mode)
                except OSError as e:
                    out.append(f"WARN {f} still has old paths, it could not be changed ({e.strerror}): do it by hand")
                    continue
                out.append(f"{f} (old paths remapped; original kept as {bak.name})")
            if lay.old_root in new or lay.old_home in new:
                out.append(f"WARN {f} still names the old tree ({lay.old_root} / {lay.old_home}): review by hand")
    return out


def _merge_crontab(user: str, block: list[str], lay: Layout) -> None:
    cur = _run(["crontab", "-u", user, "-l"])
    lines = cur.stdout.splitlines() if cur.returncode == 0 else []
    lines = strip_block(lines)
    lines += [BEGIN] + block + [END]
    put = _run(["crontab", "-u", user, "-"], input="\n".join(lines) + "\n")
    if put.returncode != 0:
        raise SystemExit(f"crontab -u {user} failed: {put.stderr.strip()}")


def strip_block(lines: list[str]) -> list[str]:
    out, skip = [], False
    for ln in lines:
        if ln.startswith(BEGIN):
            skip = True
            continue
        if skip and ln.startswith(END):
            skip = False
            continue
        if not skip:
            out.append(ln)
    return out


def root_timer_units(lay: Layout) -> dict[str, str]:
    acme = f"{lay.old_home}/acme"
    return {
        "neo-cert-renew.service": f"""[Unit]
Description=Certificate renewal ({CARRIED}; reloads nginx after)
[Service]
Type=oneshot
# The settings are in the old user's home and can name commands: never as root.
User={_owner_of(lay.old_home)}
ExecStart=/usr/bin/certbot renew --config-dir {acme}/config --work-dir {acme}/work --logs-dir {acme}/logs --quiet
ExecStartPost=+/usr/bin/systemctl reload nginx
""",
        "neo-cert-renew.timer": """[Unit]
Description=Certificate renewal, twice a day
[Timer]
OnCalendar=*-*-* 00,12:00:00
RandomizedDelaySec=3600
Persistent=true
[Install]
WantedBy=timers.target
""",
    }


def apply(jobs: list[Job], lay: Layout, system: bool = True) -> dict:
    res = {"ported": [], "replaced": [], "root": [], "dropped": [], "assets": [], "rewritten": [], "errors": []}
    d = Path(lay.data)
    with _acting_as(lay.user):
        for sub, mode in (("locks", 0o755), ("jobs", 0o755), ("jobs/spool", 0o700)):
            p = d / sub
            p.mkdir(parents=True, exist_ok=True)
            if p.stat().st_mode & 0o777 != mode:
                os.chmod(p, mode)
    _write(Path(lay.wrapper), wrapper_source(lay), 0o755)
    res["assets"] = copy_assets(jobs, lay)
    block = []
    with _acting_as(lay.user):
        res["rewritten"] = rewrite_scripts(jobs, lay)
    for j in jobs:
        if j.verdict in ("PORT", "SPOOL"):
            block.append(j.new_line)
            res["ported" if j.verdict == "PORT" else "replaced"].append(j.name)
        elif j.verdict == "REPLACE":
            unit = next((n.split(":", 1)[1] for n in j.needs if n.startswith("unit:")), "")
            if system:
                if not (UNIT_DIR / unit).exists():
                    res["errors"].append(f"{j.name}: {unit} is not installed (the cutover must install it)")
                else:
                    r = _run(["systemctl", "enable", "--now", unit])
                    if r.returncode:
                        res["errors"].append(f"{j.name}: enable {unit}: {r.stderr.strip()}")
            res["replaced"].append(f"{j.name} -> {unit}")
        elif j.verdict == "ROOT":
            if system:
                for name, body in root_timer_units(lay).items():
                    _write(UNIT_DIR / name, body, 0o644)
                _run(["systemctl", "daemon-reload"])
                r = _run(["systemctl", "enable", "--now", "neo-cert-renew.timer"])
                if r.returncode:
                    res["errors"].append(f"{j.name}: {r.stderr.strip()}")
            res["root"].append(j.name)
        elif j.verdict == "DROP":
            res["dropped"].append(f"{j.name}: {j.why}")
    _merge_crontab(lay.user, block, lay)
    return res


def carried_units() -> list[str]:
    """The units an apply() wrote here, an earlier release's under another name
    included: by what their description says."""
    out = []
    for p in sorted(UNIT_DIR.glob("neo-*.service")):
        try:
            text = p.read_text()
        except (OSError, UnicodeDecodeError):
            continue
        if re.search(rf"^Description=.*{re.escape(CARRIED)}", text, re.M):
            out += [p.with_suffix(".timer").name, p.name]
    return out


def remove(user: str, system: bool = True) -> list[str]:
    """Rollback: take out exactly what apply added (the marked block, the
    detach-spool line it installed, the root timer)."""
    said = []
    cur = _run(["crontab", "-u", user, "-l"])
    if cur.returncode == 0:
        lines = [ln for ln in strip_block(cur.stdout.splitlines()) if SPOOL_TAG not in ln]
        if any(ln.strip() for ln in lines):
            _run(["crontab", "-u", user, "-"], input="\n".join(lines) + "\n")
        else:
            _run(["crontab", "-u", user, "-r"])
        said.append(f"removed the ported block from {user}'s crontab")
    if system:
        carried = carried_units()
        for u in (*carried, "neo-disk-reaper.timer"):
            _run(["systemctl", "disable", "--now", u])
        for u in carried:
            p = UNIT_DIR / u
            if p.exists():
                p.unlink()
                said.append(f"removed {u}")
        _run(["systemctl", "daemon-reload"])
    return said


# ------------------------------------------------------------------ cli
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mode", choices=("plan", "apply", "remove", "json"))
    ap.add_argument("--crontab", help="file holding the old user's crontab (crontab -l output)")
    ap.add_argument("--old-root", help="the old checkout (plan, json, apply)")
    ap.add_argument("--old-home", help="the old service user's home (plan, json, apply)")
    ap.add_argument("--rules", default="", help=f"this server's own rules (default: <etc>/{RULES_FILE}, if it is there)")
    ap.add_argument("--data", default="/var/lib/neo")
    ap.add_argument("--code", default="/opt/neo/current")  # install-path-ok: documented default
    ap.add_argument("--prefix", default="/opt/neo")  # install-path-ok: documented default
    ap.add_argument("--svc-home", default="")
    ap.add_argument("--etc", default="/etc/neo")
    ap.add_argument("--user", default="neo")
    ap.add_argument("--no-system", action="store_true", help="no systemctl (a test box)")
    a = ap.parse_args(argv)
    svc_home = a.svc_home
    if not svc_home:
        try:
            svc_home = pwd.getpwnam(a.user).pw_dir
        except KeyError:
            svc_home = f"{a.data}/home"
    if a.mode == "remove":
        for s in remove(a.user, not a.no_system):
            print("  " + s)
        return 0
    for flag in ("crontab", "old_root", "old_home"):
        if not getattr(a, flag):
            ap.error(f"--{flag.replace('_', '-')} is required")
    lay = Layout(a.old_root, a.old_home, a.data, a.code, a.prefix, svc_home, "", a.etc, a.user)
    try:
        rules, source = find_rules(a.rules, a.etc)
    except RulesError as e:
        print(f"cron_port: REFUSED: {e}", file=sys.stderr)
        return 2
    jobs = build_plan(Path(a.crontab).read_text(), lay, rules)
    if a.mode != "json":
        print(f"  this server's own rules: {source or 'none'}")
    if a.mode == "plan":
        print(render(jobs))
        return 0
    if a.mode == "json":
        print(json.dumps([j.__dict__ for j in jobs], indent=1))
        return 0
    res = apply(jobs, lay, not a.no_system)
    print(render(jobs))
    for k in ("ported", "replaced", "root", "dropped", "assets", "rewritten", "errors"):
        for v in res[k]:
            print(f"  {k}: {v}")
    return 1 if res["errors"] else 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import neo_update
    neo_update.plain_output()
    sys.exit(main())
