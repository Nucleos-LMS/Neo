#!/usr/bin/env python3
"""Ship a selfmod with ONE deterministic command.

WHY. CLAUDE.md used to describe shipping as prose: make a
worktree, install hooks, merge, test, commit with trailers, push, run the
promotion check. Every agent re-implemented that sequence by hand and each
re-implementation drifted -- a merge commit without Authorized-By, a pytest
pipeline that collected nothing and "passed", a ship check run with the
worktree's (absent) state.db. This script IS the sequence. Nothing about
shipping is left for a model to improvise.

Usage:
    python3 tools/selfmod_ship.py --name <slug> --authorized-by <email> --task <N>
        [--merge <ref>...] [--patch-script <file>] [--test <pytest target>...]
        [--message <commit msg>] [--platform-service <text>] [--author-name <name>]

Commits and merge commits are authored AND committed as
"Neo (for <requester full name>) <requester email>", with trailers
Authorized-By, Agent: Neo and Agent-Operator: <requester email>.

Every step prints "== <step>" and the first failure stops the run with a
nonzero exit naming the step. The last line is JSON:
    {"branch": ..., "sha": ..., "check_exit": ...}

It never promotes: the --check run posts the approval card, and a super
admin's tap is the approval.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

CO_AUTHOR = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
# Every commit Neo makes to its own repo is authored AND committed as
# "Neo (for <Requester Full Name>) <requester email>":
# the work lands on the REQUESTER's GitHub contribution graph,
# and the name says plainly that an agent wrote it. The trailers below make
# the same statement machine-readably.
AGENT_NAME = "Neo"
_NAME_JUNK = re.compile(r"[<>\n\r\t\"]+")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
# pytest's last line: "3 passed, 1 skipped in 0.2s" / "1 failed, 2 passed ..."
_COUNT = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|deselected)")
# "=== 1 failed, 37 passed, 2 warnings in 3.2s ===" or bare "3 passed in 0.2s"
_SUMMARY = re.compile(r"^\s*=*\s*\d+ \w+(?:, \d+ \w+)* in [\d.]+s\b")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


class StepFailed(RuntimeError):
    def __init__(self, step: str, detail: str):
        super().__init__(f"{step}: {detail}")
        self.step = step
        self.detail = detail


def _neo_env(base: str, default: str = "") -> str:
    """NEO_<base>, else the legacy ECHO_<base>, else ``default`` (stdlib-only:
    this file runs by path, without the neo package)."""
    for prefix in ("NEO_", "ECHO_"):
        v = os.environ.get(prefix + base)
        if v:
            return v
    return default


def low_priority_preexec(env: dict | None = None):
    """detach.py's background-priority preexec (nice +N, ionice be/7), loaded
    from THIS tree by path. None (normal priority) if it cannot be loaded:
    lowering priority must never block a ship."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_selfmod_ship_detach_prio", Path(__file__).resolve().with_name("detach.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.low_priority_preexec(env=env)
    except Exception:  # noqa: BLE001
        return None


def _paths():
    """neo/core/paths.py from THIS file's tree, by path (stdlib-only)."""
    import importlib.util
    name = "_selfmod_ship_paths"
    mod = sys.modules.get(name)
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parents[1] / "neo" / "core" / "paths.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def deployed_repo() -> Path:
    """Same rule as tools/selfmod_worktree.sh: NEO_HOME (env, else the
    install's .neo-layout), else the tree this file is in."""
    return Path(_paths().home())


def repo_data(repo: Path) -> Path:
    """The state directory that belongs to ``repo``: the configured NEO_DATA
    for the deployed checkout, else the checkout's own ``.neo-data`` (a
    scratch repo keeps its own databases)."""
    p = _paths()
    try:
        if Path(repo).resolve() == Path(p.home()).resolve():
            return Path(p.data())
    except OSError:
        pass
    return Path(repo) / ".neo-data"


def voice_python(repo: Path) -> str:
    """The voice suite's interpreter: NEO_VOICE_PYTHON, else the voice venv
    in ``repo`` (<repo>/neo/channels/voice/.venv)."""
    v = (os.environ.get("NEO_VOICE_PYTHON") or "").strip()
    return v or str(Path(repo) / "neo" / "channels" / "voice" / ".venv" / "bin" / "python")


def app_python(repo: Path) -> str:
    """The app interpreter: NEO_PYTHON, else <repo>/.venv, else this one."""
    v = (os.environ.get("NEO_PYTHON") or "").strip()
    if v:
        return v
    venv = Path(repo) / ".venv" / "bin" / "python"
    return str(venv) if venv.exists() else sys.executable


def pacific_date(now: _dt.datetime | None = None) -> str:
    from zoneinfo import ZoneInfo
    now = now or _dt.datetime.now(_dt.timezone.utc)
    return now.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="selfmod_ship.py",
                                 description="Ship a selfmod deterministically.")
    ap.add_argument("--name", required=True, help="slug, e.g. fix-card-links")
    ap.add_argument("--authorized-by", required=True, help="requester email")
    ap.add_argument("--task", required=True, type=int, help="task number for the card")
    ap.add_argument("--merge", action="append", default=[], metavar="REF",
                    help="ref to merge in (repeatable), e.g. origin/selfmod/x")
    ap.add_argument("--patch-script", help="script run inside the worktree")
    ap.add_argument("--test", action="append", default=[], metavar="TARGET",
                    help="pytest target, relative to the worktree (repeatable)")
    ap.add_argument("--message", help="commit message (trailers are appended)")
    ap.add_argument("--author-name",
                    help="requester's full name for the commit identity (default: "
                    "their users-table name, else the email's local part)")
    ap.add_argument("--platform-service",
                    help="Platform-Service trailer (needed for a new neo/domain/ or tools/ module)")
    ap.add_argument("--python", help="interpreter for --test targets "
                    "(default: NEO_PYTHON, else <repo>/.venv/bin/python, else this one)")
    a = ap.parse_args(argv)
    if not _SLUG.match(a.name):
        ap.error(f"--name must be a lowercase slug ([a-z0-9._-]), got {a.name!r}")
    if re.search(r"\d{4}-\d{2}-\d{2}$", a.name):
        ap.error("--name must not carry a date; the ship command adds today's (PT)")
    if not _EMAIL.match(a.authorized_by):
        ap.error(f"--authorized-by must be an email, got {a.authorized_by!r}")
    if a.task <= 0:
        ap.error("--task must be a positive task number")
    if a.patch_script and not Path(a.patch_script).is_file():
        ap.error(f"--patch-script not found: {a.patch_script}")
    return a


def _live_db_guard():
    """neo/core/live_db_guard.py from THIS file's tree (by path: this script
    needs nothing on sys.path), shared with the conftests under one module
    name. None if missing."""
    import importlib.util
    name = "neo.core.live_db_guard"
    mod = sys.modules.get(name)
    if mod is not None:
        return mod
    path = Path(__file__).resolve().parents[1] / "neo" / "core" / "live_db_guard.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules[name] = mod
    return mod


def _under_test() -> bool:
    g = _live_db_guard()
    return bool(g is not None and g.guard_active())


def state_db(repo: Path) -> Path:
    default = repo_data(repo) / "state.db"
    if _under_test():
        # Read-only callers only, but a test still gets ITS database.
        g = _live_db_guard()
        explicit = g.explicit_state_db()
        return Path(explicit or default)
    return Path(os.environ.get("NEO_STATE_DB") or default)


def check_state_db(repo: Path) -> Path:
    """The state DB the --check step hands neo_promote. A real ship points
    it at the deployed tree's database on purpose (the approval card lives
    there), whatever the turn's env said. Under a test run (the live-DB
    guard's marker) the test's explicit
    NEO_STATE_DB is used instead, and with none the step is REFUSED:
    the deployed DB is never reopened behind the test's back."""
    default = repo_data(repo) / "state.db"
    if not _under_test():
        return default
    # env_first=False: a scratch repo keeps its own DB; only the DEPLOYED
    # default is swapped for the test's explicit DB (or refused).
    return Path(_live_db_guard().resolve_state_db(default, env_first=False))


def users_table_name(email: str, db: Path) -> str:
    """The requester's display name from the users table, READ-ONLY (a
    mode=ro URI: never creates, migrates or locks the live DB for writing).
    "" when the DB, the table or the row is missing or unreadable."""
    if not db.is_file():
        return ""
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return ""
    try:
        row = conn.execute("SELECT name FROM users WHERE lower(email) = ?",
                           (email.strip().lower(),)).fetchone()
    except sqlite3.Error:
        return ""
    finally:
        conn.close()
    return (row[0] or "").strip() if row else ""


def clean_name(name: str) -> str:
    return " ".join(_NAME_JUNK.sub(" ", name or "").split())


def name_from_email(email: str) -> str:
    local = email.split("@", 1)[0]
    return " ".join(w.capitalize() for w in re.split(r"[._+-]+", local) if w) or local


def requester_full_name(email: str, *, repo: Path, override: str | None = None) -> str:
    """--author-name, else the users-table name, else the email's local part
    title-cased ("sam.rivera" -> "Sam Rivera")."""
    for cand in (override, users_table_name(email, state_db(repo))):
        if cand and clean_name(cand):
            return clean_name(cand)
    return name_from_email(email)


def commit_identity(email: str, full_name: str) -> tuple[str, str]:
    return f"{AGENT_NAME} (for {full_name})", email.strip().lower()


def identity_env(name: str, email: str, base: dict | None = None) -> dict:
    """Author AND committer, via env so it beats any user.name config."""
    env = dict(os.environ if base is None else base)
    env.update(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
               GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
    return env


# A TURN'S ENVIRONMENT IS NOT THE GATE'S (audit systemic #6). This tool runs
# inside a Neo turn; its pytest and --check inherited the turn token (every
# Store() in a suite then refuses as "inside a turn"), the autorecord dirs and
# a PYTHONPATH naming the DEPLOYED tree, so a worktree's tests measured the
# old code. Any *AUTORECORD* name is dropped, not a fixed list.
TURN_ENV = ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN", "PYTHONPATH")


def gate_env(base=None, **extra) -> dict:
    """``base`` (default os.environ) minus the turn's variables, plus ``extra``."""
    env = {k: v for k, v in dict(os.environ if base is None else base).items()
           if k not in TURN_ENV and "AUTORECORD" not in k.upper()}
    env.update(extra)
    return env


def _has_trailer(message: str, key: str) -> bool:
    return re.search(rf"^{re.escape(key)}:\s*\S", message, re.I | re.M) is not None


def trailers(authorized_by: str, platform_service: str | None = None,
             message: str = "") -> str:
    """Trailer block; any key the message already carries is not repeated."""
    wanted = [("Authorized-By", authorized_by),
              ("Agent", AGENT_NAME),
              ("Agent-Operator", authorized_by.strip().lower())]
    if platform_service:
        wanted.append(("Platform-Service", platform_service))
    lines = [f"{k}: {v}" for k, v in wanted if not _has_trailer(message, k)]
    if CO_AUTHOR not in message:
        lines.append(CO_AUTHOR)
    return "\n".join(lines)


def with_trailers(message: str, authorized_by: str, platform_service: str | None = None) -> str:
    block = trailers(authorized_by, platform_service, message)
    return message.rstrip() + ("\n\n" + block if block else "") + "\n"


def merge_message(ref: str, branch: str, authorized_by: str) -> str:
    """EVERY merge commit carries Authorized-By -- the promotion gate refuses
    a branch with even one commit that lacks it."""
    return with_trailers(f"Merge {ref} into {branch}", authorized_by)


def _tally(text: str) -> dict:
    counts: dict = {}
    for n, kind in _COUNT.findall(text):
        kind = "errors" if kind.startswith("error") else kind
        counts[kind] = counts.get(kind, 0) + int(n)
    return counts


def pytest_counts(output: str) -> dict:
    """Counts from the LAST pytest summary line ANYWHERE in the output.

    It used to read only the last 5 lines, and a Playwright teardown traceback
    printed AFTER the summary (stderr is appended after stdout) pushed it out
    of that window -- the gate then said "ran NO tests" about a 24/24 pass.
    """
    lines = [_ANSI.sub("", ln) for ln in output.splitlines()]
    for line in reversed(lines):
        if _SUMMARY.match(line) and _COUNT.search(line):
            return _tally(line)
    # No recognisable summary line: the old behaviour, on a tail.
    return _tally("\n".join(lines[-5:]))


def ran_tests(counts: dict) -> int:
    return sum(v for k, v in counts.items() if k != "deselected")


class Shipper:
    def __init__(self, args: argparse.Namespace, *, repo: Path | None = None,
                 run=subprocess.run, out=sys.stdout, today: str | None = None):
        self.a = args
        self.repo = repo or deployed_repo()
        self._run = run
        self.out = out
        # An installed Neo: code in a release directory, git in <data>/src.git
        # (tools/neo_packaged.py).
        self.packaged = ((self.repo / "MANIFEST.json").is_file()
                         and not (self.repo / ".git").exists())
        self.date = today or pacific_date()
        self.branch = f"selfmod/{args.name}-{self.date}"
        self.wt: Path | None = None
        self.results: dict = {}
        self.ident = commit_identity(
            args.authorized_by,
            requester_full_name(args.authorized_by, repo=self.repo,
                                override=getattr(args, "author_name", None)))

    # -- plumbing ------------------------------------------------------------
    def say(self, msg: str) -> None:
        print(msg, file=self.out, flush=True)

    def sh(self, step: str, cmd: list[str], *, cwd: Path | None = None,
           env: dict | None = None, check: bool = True,
           preexec_fn=None) -> subprocess.CompletedProcess:
        kw = {"preexec_fn": preexec_fn} if preexec_fn is not None else {}
        p = self._run(cmd, cwd=str(cwd or self.wt or self.repo), env=env,
                      capture_output=True, text=True, **kw)
        if p.stdout:
            self.say(p.stdout.rstrip())
        if p.stderr:
            self.say(p.stderr.rstrip())
        if check and p.returncode != 0:
            raise StepFailed(step, f"`{' '.join(cmd)}` exited {p.returncode}")
        return p

    def git(self, step: str, *args: str, **kw) -> subprocess.CompletedProcess:
        return self.sh(step, ["git", *args], **kw)

    # -- steps ---------------------------------------------------------------
    def step_worktree(self) -> None:
        s = "worktree"
        git_repo = self.repo
        if self.packaged:
            p = self.sh(s, [sys.executable, str(self.repo / "tools" / "neo_packaged.py"), "setup"],
                        cwd=self.repo)
            git_repo = Path(p.stdout.strip().splitlines()[-1])
        if self.git(s, "show-ref", "--verify", "--quiet", f"refs/heads/{self.branch}",
                    cwd=git_repo, check=False).returncode == 0:
            raise StepFailed(s, f"branch {self.branch} already exists locally -- pick a new --name")
        remote = self.git(s, "ls-remote", "--heads", "origin", f"refs/heads/{self.branch}",
                          cwd=git_repo, check=False)
        if remote.returncode != 0:
            raise StepFailed(s, "cannot reach origin to check the branch name")
        if remote.stdout.strip():
            raise StepFailed(s, f"branch {self.branch} already exists on origin -- pick a new --name")
        env = dict(os.environ, NEO_SELFMOD_DATE=self.date, NEO_REPO_DIR=str(self.repo))
        p = self.sh(s, ["bash", str(self.repo / "tools" / "selfmod_worktree.sh"), self.a.name],
                    cwd=self.repo, env=env)
        lines = [ln for ln in (p.stdout or "").splitlines() if ln.strip()]
        if not lines or not Path(lines[-1].strip()).is_dir():
            raise StepFailed(s, "selfmod_worktree.sh did not print a worktree directory")
        self.wt = Path(lines[-1].strip())
        self.say(f"worktree: {self.wt}  branch: {self.branch}")

    def step_hooks(self) -> None:
        self.sh("hooks", ["bash", "tools/install_git_hooks.sh"])

    def step_merge(self) -> None:
        if not self.a.merge:
            self.say("(no --merge refs)")
            return
        self.git("merge", "fetch", "-q", "origin")
        for ref in self.a.merge:
            msg = merge_message(ref, self.branch, self.a.authorized_by)
            p = self.git("merge", "merge", "--no-ff", "--no-edit", "-m", msg, ref,
                         env=identity_env(*self.ident), check=False)
            if p.returncode != 0:
                raise StepFailed("merge", f"merging {ref} failed (conflicts left in "
                                 f"{self.wt} -- resolve there, or `git merge --abort`)")

    def step_patch(self) -> None:
        ps = self.a.patch_script
        if not ps:
            self.say("(no --patch-script)")
            return
        path = Path(ps).resolve()
        if path.suffix == ".py":
            cmd = [sys.executable, str(path)]
        elif path.suffix == ".sh":
            cmd = ["bash", str(path)]
        else:
            cmd = [str(path)]
        self.sh("patch", cmd, env=dict(os.environ, WORKTREE=str(self.wt)))

    def _pytest(self, label: str, python: str, targets: list[str], cwd: Path) -> dict:
        env = gate_env(PYTHONPATH=str(self.wt),
                       NEO_ALLOW_ANY_BRANCH="1", ECHO_ALLOW_ANY_BRANCH="1")
        cmd = [python, "-m", "pytest", *targets, "-q", "-p", "no:cacheprovider",
               f"--rootdir={self.wt}"]
        # A test run is background work: it yields the CPU and disk to the
        # serving app (NEO_DETACH_NICE, default +10). Git, push and
        # the --check step keep normal priority.
        p = self.sh("tests", cmd, cwd=cwd, env=env, check=False,
                    preexec_fn=low_priority_preexec(env))
        counts = pytest_counts((p.stdout or "") + "\n" + (p.stderr or ""))
        self.results[label] = counts
        if p.returncode == 5 or ran_tests(counts) == 0:
            raise StepFailed("tests", f"{label}: pytest collected/ran NO tests -- "
                             "a gate that ran nothing is not a pass")
        if p.returncode != 0:
            raise StepFailed("tests", f"{label}: pytest exited {p.returncode} ({counts})")
        return counts

    def step_tests(self) -> None:
        if self.a.test:
            py = self.a.python
            if not py:
                py = app_python(self.repo)
            self._pytest("targets", py, list(self.a.test), self.wt)
        if self.packaged and not (self.wt / "neo/channels/voice/tests").is_dir():
            # Neo's own suites are not in the package. The check step starts
            # Neo from this tree instead (tools/neo_packaged.py gate).
            self.say("(installed Neo: the check step loads and starts the changed tree)")
            return
        voice_py = voice_python(self.repo)
        self._pytest("voice_gate", voice_py, ["tests/"], self.wt / "neo" / "channels" / "voice")
        self.say(f"tests: {json.dumps(self.results)}")

    def step_commit(self) -> None:
        self.git("commit", "add", "-A")
        if self.git("commit", "diff", "--cached", "--quiet", check=False).returncode == 0:
            self.say("(nothing to commit)")
            return
        msg = with_trailers(self.a.message or f"selfmod: {self.a.name}",
                            self.a.authorized_by, self.a.platform_service)
        p = self._run(["git", "commit", "-q", "-F", "-"], cwd=str(self.wt), input=msg,
                      env=identity_env(*self.ident), capture_output=True, text=True)
        if p.returncode != 0:
            self.say((p.stdout or "") + (p.stderr or ""))
            raise StepFailed("commit", f"git commit exited {p.returncode}")

    def step_push(self) -> None:
        self.git("push", "push", "-u", "origin", self.branch)

    def step_check(self) -> int:
        try:
            db = check_state_db(self.repo)
        except PermissionError as e:  # live_db_guard.LiveDatabaseRefused
            raise StepFailed("check", str(e)) from e
        env = gate_env(NEO_STATE_DB=str(db))
        p = self.sh("check", [sys.executable, str(self.repo / "tools" / "neo_promote.py"),
                              "--branch", self.branch, "--check", "--task", str(self.a.task)],
                    cwd=self.repo, env=env, check=False)
        return p.returncode

    # -- driver --------------------------------------------------------------
    def run(self) -> int:
        steps = [("worktree", self.step_worktree), ("hooks", self.step_hooks),
                 ("merge", self.step_merge), ("patch", self.step_patch),
                 ("tests", self.step_tests), ("commit", self.step_commit),
                 ("push", self.step_push)]
        try:
            for name, fn in steps:
                self.say(f"== {name}")
                fn()
            sha = self.git("push", "rev-parse", "HEAD").stdout.strip()
            self.say("== check")
            check_exit = self.step_check()
        except StepFailed as e:
            self.say(f"!! FAILED at step '{e.step}': {e.detail}")
            self.say(json.dumps({"branch": self.branch, "failed_step": e.step,
                                 "worktree": str(self.wt) if self.wt else None}))
            return 1
        card = {"type": "selfmod", "branch": self.branch, "sha": sha,
                "title": (self.a.message or self.a.name).splitlines()[0],
                "draft_id": f"selfmod--{self.branch.split('/', 1)[1]}"}
        self.say(f"[DRAFT_CARD: {json.dumps(card)}]")
        self.say(json.dumps({"branch": self.branch, "sha": sha, "check_exit": check_exit,
                             "worktree": str(self.wt), "tests": self.results,
                             "identity": f"{self.ident[0]} <{self.ident[1]}>"}))
        return check_exit


def main(argv: list[str] | None = None) -> int:
    return Shipper(parse_args(argv)).run()


if __name__ == "__main__":
    sys.exit(main())
