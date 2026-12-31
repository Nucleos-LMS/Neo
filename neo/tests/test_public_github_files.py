"""The public tree carries its GitHub community files, and the export keeps them.

The server artifact drops .github/ (EXCLUDE); the public SOURCE profile must keep it.
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
GH = REPO / ".github"


def _release():
    spec = importlib.util.spec_from_file_location("neo_release_gh", REPO / "tools" / "neo_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_issue_forms_are_valid():
    for name in ("bug_report.yml", "feature_request.yml"):
        d = yaml.safe_load((GH / "ISSUE_TEMPLATE" / name).read_text())
        assert d["name"] and d["description"]
        ids = [b["id"] for b in d["body"] if "id" in b]
        assert len(ids) == len(set(ids)) and ids
        assert any(b["type"] == "textarea" and b.get("validations", {}).get("required") for b in d["body"])


def test_issue_chooser_blocks_blank_issues_and_sends_security_to_policy():
    cfg = yaml.safe_load((GH / "ISSUE_TEMPLATE" / "config.yml").read_text())
    assert cfg["blank_issues_enabled"] is False
    bug = (GH / "ISSUE_TEMPLATE" / "bug_report.yml").read_text()
    assert "SECURITY.md" in bug


def test_pr_template_exists_and_has_checklist():
    t = (GH / "PULL_REQUEST_TEMPLATE.md").read_text()
    assert "- [ ]" in t and "signed off" in t


def test_no_invented_contact_address_in_github_files():
    # Community files only: the workflow's throwaway runner address is not a contact.
    for p in [GH / "PULL_REQUEST_TEMPLATE.md", *(GH / "ISSUE_TEMPLATE").glob("*")]:
        if p.is_file():
            assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", p.read_text()), p


def test_source_profile_keeps_github_artifact_profile_drops_it():
    rel = _release()
    for f in (".github/workflows/ci.yml", ".github/ISSUE_TEMPLATE/bug_report.yml",
              ".github/PULL_REQUEST_TEMPLATE.md"):
        assert not rel.is_excluded(f, rel.load_excludes(profile="source")), f
        assert rel.is_excluded(f, rel.load_excludes(profile="artifact")), f


def _workflow():
    return yaml.safe_load((GH / "workflows" / "ci.yml").read_text())


def test_ci_is_read_only_secretless_and_pins_every_action():
    wf = _workflow()
    text = (GH / "workflows" / "ci.yml").read_text()
    assert wf["permissions"] == {"contents": "read"}
    assert "secrets." not in text and "pull_request_target" not in text
    for j in wf["jobs"].values():
        assert j["runs-on"] == "ubuntu-24.04"
        assert "permissions" not in j or j["permissions"] == {"contents": "read"}
        for s in j["steps"]:
            if "uses" in s:  # third-party actions must be pinned by full commit SHA
                assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", s["uses"]), s["uses"]


def test_ci_has_the_documented_suites_and_the_stranger_install():
    wf = _workflow()
    jobs = wf["jobs"]
    assert {"lint", "core", "web-python", "js", "install-as-a-stranger"} <= set(jobs)
    runs = {k: "\n".join(s.get("run", "") for s in v["steps"]) for k, v in jobs.items()}
    assert "pytest neo/tests/" in runs["core"]
    assert "find neo/web/tests/" in runs["web-python"] and "-m pytest" in runs["web-python"]
    assert "vitest run" in runs["js"]
    st = runs["install-as-a-stranger"]
    assert "sudo python3 neo/install/source_install.py --admin-email" in st
    assert "/healthz" in st and "first-run/status" in st
    # the removal steps are the ones docs/SELF-HOST.md documents
    doc = (REPO / "docs" / "SELF-HOST.md").read_text()
    for line in ("rm -rf /opt/neo /etc/neo /var/lib/neo", "sudo rm -f /usr/local/bin/neo-setup",  # install-path-ok: the documented removal list
                 "sudo systemctl daemon-reload"):
        assert line in doc and line in st, line


def _step(job, name):
    return next(s for s in _workflow()["jobs"][job]["steps"] if s["name"].startswith(name))["run"]


def _commands(text):
    lines = (ln.strip() for ln in text.splitlines())
    return [ln for ln in lines if ln and not ln.startswith("#")]


def test_ci_removes_neo_with_exactly_the_documented_steps():
    doc = (REPO / "docs" / "SELF-HOST.md").read_text().split("## Removing Neo", 1)[1]
    documented = _commands("".join(re.findall(r"```bash\n(.*?)```", doc, re.S)))
    ran = [c for c in _commands(_step("install-as-a-stranger", "Remove Neo")) if c not in ("set +e", "true")]
    assert ran == documented


def test_the_removal_can_be_pasted_into_any_shell():
    """zsh takes a # outside quotes for a word, so rm would be given the words after it."""
    for block in _removal():
        for line in block.splitlines():
            outside = re.sub(r"'[^']*'|\"[^\"]*\"", "", line)
            assert "#" not in outside and not re.search("['\"]", outside), line


def test_ci_checks_that_everything_it_removes_is_gone():
    left = _step("install-as-a-stranger", "Nothing is left")
    named = {w.strip("'") for c in _commands(_step("install-as-a-stranger", "Remove Neo")) if re.match("sudo (sh -c ')?rm ", c)
             for w in c.split() if w.startswith("/") and "*" not in w}
    looked = set(re.search(r"for p in (.*?); do", left).group(1).split())
    assert "/var/lib/neo" in named and named <= looked, named - looked  # install-path-ok: the documented install layout
    for pattern in ("/etc/systemd/system/neo-*", "/run/neo-app-*-cred", "/run/neo-app-*-netrelay",
                    "/run/private/neo-app-*-netrelay",
                    "/var/lib/neo-app-*", "/var/lib/private/neo-app-*"):  # install-path-ok: the documented removal list
        assert pattern in left, pattern
    pat = re.search(r"left \"service accounts\".*?grep -E '(\^neo[^']*)'", left).group(1)
    running = re.search(r"left \"running programs\".*?grep -E '(\^[^']*)'", left).group(1)
    for user in ("neo", "neo-apps", "neo-apps-1", "neo-turn-01"):
        assert re.search(pat, user) and re.search(running, f"{user} 77 sleep"), user
    assert re.search(running, "998 77 sleep")   # the account is gone, its program is not
    assert not re.search(running, "root 77 sleep") and not re.search(running, "neon 77 sleep")


@pytest.mark.parametrize("left,ok", [
    ("", True), ("link", False), ("file", False), ("app data", False), ("nginx", False), ("units", False), ("files", False),
    ("account", False), ("group", False), ("port", False), ("cron", False), ("program", False), ("running", False),
    ("not neo's", True)])
def test_ci_leftover_check_fails_for_each_leftover(tmp_path, left, ok):
    """The real step; stand-ins for the commands that look at the machine."""
    stubs = {
        "sudo": """case "$1 $2" in
  "test -e") [ "$LEFT" = file ] && [ "$3" = /etc/neo ] ;;  # install-path-ok: a stand-in, nothing is read
  "test -L") [ "$LEFT" = link ] && [ "$3" = /etc/nginx/sites-enabled/neo ] ;;
  "nginx -t") [ "$LEFT" != nginx ] ;;
  "sh -c") [ "$LEFT" = "app data" ] && echo neo-app-x ;;
  "ls /var/spool/cron/crontabs") echo root; [ "$LEFT" = cron ] && echo neo ;;
  *) echo "unexpected: $*" >&2; exit 99 ;;
esac""",
        "ls": """[ "$LEFT" = "not neo's" ] && echo /etc/systemd/system/neo-ci-own.service
[ "$LEFT" = files ] && echo /etc/systemd/system/neo-web.service; exit 2""",
        "systemctl": """[ "$LEFT" = "not neo's" ] && echo "neo-ci-own.service enabled"
[ "$1 $LEFT" = "list-unit-files units" ] && echo neo-web.service
[ "$1 $LEFT" = "list-units running" ] && echo neo-engine-1.service; exit 0""",
        "ps": 'echo "root 1 init"; [ "$LEFT" = program ] && echo "neo 77 sleep"; exit 0',
        "getent": """case "$1" in
  passwd) echo root:x:0; [ "$LEFT" = account ] && echo neo-apps-1:x:999
    [ "$LEFT" = "not neo's" ] && echo neo-apps-99:x:998; exit 0 ;;
  group) [ "$LEFT" = group ] && echo neo-turns:x:999 ;;
esac""",
        "ss": '[ "$LEFT" = port ] && echo "LISTEN 0 1 127.0.0.1:8443 0.0.0.0:*"; exit 0'}
    for name, body in stubs.items():
        (tmp_path / name).write_text("#!/bin/bash\n" + body + "\n")
        (tmp_path / name).chmod(0o755)
    r = subprocess.run(["bash", "-e", "-c", _step("install-as-a-stranger", "Nothing is left")],
                       env={"PATH": f"{tmp_path}:/usr/bin:/bin", "LEFT": left}, capture_output=True, text=True)
    assert "unexpected" not in r.stderr
    assert (r.returncode == 0) is ok and ("LEFT:" in r.stdout) is not ok, r.stdout + r.stderr


def _removal():
    """The documented steps: look, stop, back up, remove."""
    doc = (REPO / "docs" / "SELF-HOST.md").read_text().split("## Removing Neo", 1)[1]
    parts = re.findall(r"```bash\n(.*?)```", doc, re.S)
    assert len(parts) == 4
    return parts


@pytest.fixture
def machine(tmp_path):
    """Runs the documented steps on a stand-in machine: its folders are in tmp_path, and
    sudo, systemctl and the account commands only write down what they were asked."""
    root = tmp_path / "machine"
    for d in ("etc/systemd/system", "etc/nginx/sites-enabled", "etc/nginx/sites-available", "etc/nginx/conf.d",
              "etc/neo", "opt/neo", "var/lib/neo", "var/lib/private", "run/private", "root", "usr/local/bin", "cron"):
        (root / d).mkdir(parents=True)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    note = f'printf "%s\\n" "${{0##*/}} $*" >> "{tmp_path}/did"\n'
    for name, body in {
            "sudo": 'exec "$@"', "systemctl": note + f"""if [ "$1" = list-unit-files ]; then
  cd "{root}/etc/systemd/system" && for f in $2; do [ -e "$f" ] && echo "$f enabled"; done; fi
if [ "$1" = list-units ] && [ -e "{tmp_path}/running" ]; then cat "{tmp_path}/running"; fi; exit 0""",
            "getent": f'cat "{tmp_path}/passwd"', "findmnt": "exit 0", "nginx": note,
            # never a real path, whatever the rewriting below may have missed
            "rm": f"""for a in "$@"; do case "$a" in -*|"{root}"/*) ;; *) echo "rm $a" >> "{tmp_path}/outside"; exit 1 ;; esac; done
exec /bin/rm "$@" """,
            # the account's jobs are the file cron/<account>; -u comes before or after -l and -r
            "crontab": note + f"""for u; do :; done
case " $* " in *" -l "*) cat "{root}/cron/$u" ;; *" -r "*) rm -f "{root}/cron/$u" ;; esac""",
            **{n: note for n in ("pkill", "sleep", "userdel", "groupdel")}}.items():
        (bin_ / name).write_text("#!/bin/bash\n" + body + "\n")
        (bin_ / name).chmod(0o755)
    # these and nothing else can be reached: a step with no stand-in fails, it does not run
    for name in ("awk", "bash", "cat", "cp", "date", "du", "grep", "ls", "mkdir", "sh"):
        (bin_ / name).symlink_to(shutil.which(name))
    (tmp_path / "passwd").write_text("root:x:0:0:root:/root:/bin/bash\n")

    def run(*steps):
        text = "\n".join(_removal()[i] for i in steps)
        text = re.sub(r"(?<![\w}*/])/(etc|opt|var|run|root|usr)/", rf"{root}/\1/", text)
        assert not re.search(r"/(etc|opt|var|run|root|usr)/", text.replace(f"{root}/", ""))
        r = subprocess.run([str(bin_ / "bash"), "-c", text], capture_output=True, text=True, timeout=60,
                           env={"PATH": str(bin_)}, cwd=tmp_path)
        assert "command not found" not in r.stderr, r.stderr
        assert not (tmp_path / "outside").exists(), (tmp_path / "outside").read_text()
        did = tmp_path / "did"
        return r, did.read_text().splitlines() if did.exists() else []
    run.root, run.passwd = root, tmp_path / "passwd"
    return run


def test_removal_deletes_only_accounts_the_installer_made(machine):
    """A login called neo may be a person's: the installer uses one that is there already."""
    launcher = (REPO / "tools" / "app_launcher_install.py").read_text()
    assert re.search(r'^MARK = "Neo app sandbox"', launcher, re.M)
    assert '--comment "Neo turn sandbox $i"' in (REPO / "tools" / "turn_users_provision.sh").read_text()
    installer = (REPO / "neo" / "install" / "install.sh").read_text()
    assert '--comment "Neo service"' in installer and '--comment "Neo app sandbox"' in installer

    ours = [("neo", "Neo service"), ("neo-apps", "Neo app sandbox"), ("neo-apps-1", "Neo app sandbox"),
            ("neo-turn-01", "Neo turn sandbox 01")]
    theirs = [("neo", "Neo Anderson"), ("neo", ""), ("neo-apps-7", "Someone"), ("neo-turn-02", ""),
              ("neo-apps-team", "Neo app sandbox"), ("neo-turn-anna", "Neo turn sandbox 01"),
              ("neo-1", "Neo service"), ("neon", "Neo service"), ("anna", "Neo service"),
              ("neo-turn-03", "Neo turn sandbox 01, Anna")]
    for users, gone in ((ours, [u for u, _ in ours]), (theirs, [])):
        machine.passwd.write_text("root:x:0:0:root:/root:/bin/bash\n" + "".join(
            f"{u}:x:{500 + i}:500:{c}:/x:/bin/sh\n" for i, (u, c) in enumerate(users)))
        _, did = machine(1, 3)
        done = [x.split() for x in did if x.split()[0] in ("userdel", "pkill", "crontab")]
        assert {x[-1] for x in done} == set(gone)
        assert [x[1] for x in done if x[0] == "userdel"] == gone
        (machine.passwd.parent / "did").unlink()


def test_removal_takes_only_neos_services(machine):
    units = machine.root / "etc/systemd/system"
    shipped = [p.name for p in (REPO / "neo" / "install" / "units").rglob("neo-*")]
    by_app = (REPO / "neo" / "domain" / "app_service.py").read_text()
    look = re.search(r'^_CHECK_UNIT = "(neo-[a-z-]+\.service)"', by_app, re.M).group(1)
    ours = [*shipped, look, "neo-app-notes.service", "neo-app-notes-egress.service", "neo-app-notes-cred.service"]
    theirs = ["neo-backup.service", "neo-data.mount", "neo4j.service", "neo-webshop.service", "neo-web.service.d",
              "neo-app-disk.mount", "neo-app-box.scope", "neo-app-own.slice", "neo-engine-room.timer"]
    assert len(shipped) > 20
    for n in ours + theirs:
        (units / n).write_text("")
    _, did = machine(1, 3)
    assert sorted(p.name for p in units.iterdir()) == sorted(theirs)
    asked = [x for x in did if re.match(r"systemctl (stop|disable) ", x)]
    assert asked and not any(t in x.split() for x in asked for t in theirs)
    for x in asked:
        for pat in (w for w in x.split() if "*" in w):
            assert re.fullmatch(r"neo-(app|engine|promote)-\*\.service", pat), x
    stopped = {w for x in asked if " stop " in x for w in x.split()}
    assert {*shipped, look} <= stopped
    assert all("--now" in x.split() for x in asked if " disable " in x)   # nothing started again meanwhile


def test_removal_keeps_a_copy_of_the_scheduled_jobs_it_takes_out(machine):
    root = machine.root
    machine.passwd.write_text("neo:x:500:500:Neo service:/x:/bin/sh\nneo-apps:x:501:501:Neo app sandbox:/x:/bin/sh\n"
                              "neo-turn-01:x:502:502:Neo turn sandbox 01:/x:/bin/sh\nanna:x:503:503::/x:/bin/sh\n")
    jobs = {u: f"0 0 1 1 * {u}\n" for u in ("neo", "neo-turn-01", "anna")}
    for u, text in jobs.items():
        (root / "cron" / u).write_text(text)
    machine(1)
    kept = {p.name: p for p in (root / "root").iterdir()}
    assert {n: p.read_text() for n, p in kept.items()} == {
        f"neo-cron-{u}": jobs[u] for u in ("neo", "neo-turn-01")}
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in kept.values())
    assert [p.name for p in (root / "cron").iterdir()] == ["anna"]
    machine(1)                                        # done twice: the copy is still there
    assert kept["neo-cron-neo"].read_text() == jobs["neo"]
    (root / "cron" / "neo").write_text("new\n")
    kept["neo-cron-neo"].unlink()
    kept["neo-cron-neo"].mkdir()                      # no copy can be written: the jobs stay
    machine(1)
    assert (root / "cron" / "neo").read_text() == "new\n"


def test_removal_leaves_the_programs_of_containers_alone(machine):
    """A program in a container can have the same user number and is not Neo's."""
    machine.passwd.write_text("neo:x:500:500:Neo service:/x:/bin/sh\n")
    _, did = machine(1, 3)
    kills = [i for i, x in enumerate(did) if x.startswith("pkill ")]
    assert len(kills) == 2
    for i in kills:
        assert "--ns 1 --nslist pid" in did[i]
        assert re.match(r"sleep \d+$", did[i + 1]), did[i + 1]   # time to end before the next step
    # the same words with the real tool: this test's own program is found by them
    p = subprocess.Popen(["sleep", "60"])
    try:
        r = subprocess.run(["pgrep", "--ns", str(p.pid), "--nslist", "pid", "-P", str(os.getpid()), "sleep"],
                           capture_output=True, text=True)
        assert str(p.pid) in r.stdout.split(), r.stderr
    finally:
        p.kill()
        p.wait()


def test_removal_copies_nothing_while_neo_still_runs(machine):
    """A database copied while Neo writes to it can be broken, and step 4 deletes the original."""
    running = machine.passwd.parent / "running"
    names = re.search(r"^for u in (.*?); do", _removal()[1]).group(1).split()
    assert names == re.search(r"^for u in (.*?); do", _removal()[3]).group(1).split()
    assert names[0] == "updater"                      # an update that is under way starts the others again
    for unit in [f"neo-{n}.service" for n in names] + [f"neo-{k}-x.service" for k in ("app", "engine", "promote")]:
        running.write_text(f"{unit} loaded active running Neo\n")
        r, did = machine(2)
        assert r.returncode and "STILL RUNNING" in r.stdout and "COPIED" not in r.stdout, unit
        assert not list((machine.root / "root").iterdir())
    assert "activating" in did[-1] and "neo-*.service" in did[-1]     # one that is just coming back counts
    running.write_text("neo-webshop.service loaded active running Mine\nneo-backup.service loaded active running Mine\n")
    r, _ = machine(2)                                 # somebody's own service does not hold it up
    assert r.returncode == 0 and "COPIED to" in r.stdout, r.stdout + r.stderr


def test_removal_copies_nothing_when_it_cannot_tell_what_runs(machine):
    ctl = machine.passwd.parent / "bin/systemctl"
    ctl.write_text('#!/bin/bash\necho "Failed to connect to bus" >&2\nexit 1\n')
    r, _ = machine(2)
    assert r.returncode and "COPIED" not in r.stdout and not list((machine.root / "root").iterdir())


@pytest.mark.parametrize("missing", ["", "app data", "jobs", "settings", "database"])
def test_ci_notices_each_thing_the_backup_lost(tmp_path, missing):
    root = tmp_path / "root"
    files = {"app data": ("neo-backup-1/private-apps/neo-app-ci/data.txt", "kept"), "jobs": ("neo-cron-neo", "0 0 1 1 * true"),
             "settings": ("neo-backup-1/etc/neo.env", ""), "database": ("neo-backup-1/data/state.db", "")}  # install-path-ok: a folder of the backup
    for what, (name, text) in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        if what != missing:
            (root / name).write_text(text)
    step = _step("install-as-a-stranger", "What is not Neo's").replace("/root/", f"{root}/")
    r = subprocess.run(["bash", "-e", "-c", 'sudo() { "$@"; }; systemctl() { :; }; getent() { :; }\n' + step],
                       env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    assert (r.returncode == 0) is (not missing), r.stdout + r.stderr


def test_removal_backs_up_before_it_deletes_and_says_when_it_could_not(machine):
    root = machine.root
    (root / "etc/neo/neo.env").write_text("A=1\n")
    (root / "var/lib/neo").rmdir()                    # the data is on another disk
    (root / "disk").mkdir()
    (root / "disk/state.db").write_text("rows")
    (root / "var/lib/neo").symlink_to(root / "disk")
    (root / "var/lib/private/neo-app-notes").mkdir()
    (root / "var/lib/private/neo-app-notes/n.db").write_text("notes")
    (root / "var/lib/neo-app-notes").symlink_to("private/neo-app-notes")
    (root / "var/lib/neo-app-plain").mkdir()
    (root / "var/lib/neo-app-plain/p.db").write_text("plain")
    (root / "var/lib/private/neo-app-plain").mkdir()  # the same name in both places
    (root / "var/lib/private/neo-app-plain/p.db").write_text("the other")
    (root / "var/lib/neo-app-file").write_text("a file")
    r, _ = machine(2)
    got, = (root / "root").glob("neo-backup-*")
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == f"COPIED to {got}", r.stderr
    assert {p.relative_to(got).as_posix(): p.read_text() for p in got.rglob("*") if p.is_file()} == {
        "etc/neo.env": "A=1\n", "data/state.db": "rows", "private-apps/neo-app-notes/n.db": "notes",
        "apps/neo-app-plain/p.db": "plain", "private-apps/neo-app-plain/p.db": "the other", "apps/neo-app-file": "a file"}
    assert got.stat().st_mode & 0o777 == 0o700
    machine(3)
    left = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    assert all(x.startswith(("root/", "disk/")) for x in left), left
    shutil.rmtree(got)
    (root / "etc/neo").mkdir()                        # and now nothing to copy the data from
    r, _ = machine(2)
    assert r.returncode and "COPIED" not in r.stdout


@pytest.mark.parametrize("where,free,deletes", [
    ("github-hosted", 10, True), ("github-hosted", 90, False), ("self-hosted", 10, False), (None, 10, False)])
def test_ci_makes_room_only_on_githubs_own_machines(tmp_path, where, free, deletes):
    for name, body in {"df": f"echo Avail; echo {free}G", "sudo": f'echo "$*" >> "{tmp_path}/did"'}.items():
        (tmp_path / name).write_text("#!/bin/bash\n" + body + "\n")
        (tmp_path / name).chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"} | ({"RUNNER_ENVIRONMENT": where} if where else {})
    subprocess.run(["bash", "-e", "-c", _step("install-as-a-stranger", "Room for the install")], env=env,
                   check=True, capture_output=True)
    assert (tmp_path / "did").exists() is deletes


def test_ci_fetches_a_private_repository_without_storing_or_showing_the_token(tmp_path):
    """Runs the real first step against a git server that wants the token."""
    import base64
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*a, cwd):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a],
                              cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()

    src = tmp_path / "srv" / "o" / "r"
    src.mkdir(parents=True)
    git("init", "-q", cwd=src)
    git("commit", "-q", "--allow-empty", "-m", "one", cwd=src)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=src)   # as GitHub does
    sha = git("rev-parse", "HEAD", cwd=src)
    git("commit", "-q", "--allow-empty", "-m", "a later push", cwd=src)
    token = "not-a-real-token"
    want = "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()

    class H(BaseHTTPRequestHandler):
        def _do(self):
            if self.headers.get("Authorization") != want:
                self.send_response(401)
                self.send_header("WWW-Authenticate", "Basic")
                self.end_headers()
                return
            path, _, query = self.path.partition("?")
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            r = subprocess.run(["git", "http-backend"], input=body, capture_output=True, env={
                **env, "GIT_PROJECT_ROOT": str(tmp_path / "srv"), "GIT_HTTP_EXPORT_ALL": "1",
                "PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": self.command,
                "CONTENT_TYPE": self.headers.get("Content-Type") or "",
                "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding") or "",
                "GIT_PROTOCOL": self.headers.get("Git-Protocol") or ""})
            head, _, out = r.stdout.partition(b"\r\n\r\n")
            self.send_response(200)
            for ln in head.decode().splitlines():
                k, _, v = ln.partition(": ")
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(out)

        do_GET = do_POST = _do

        def log_message(self, *a):
            pass

    wf = _workflow()
    for job in wf["jobs"].values():
        first = job["steps"][0]
        assert first["run"] == 'eval "$CHECKOUT"'
        assert first["env"] == {"READ_TOKEN": "${{ github.token }}"}
        assert all("github.token" not in str(s) for s in job["steps"][1:])
    # a git that notes its arguments: any user on the machine can read a command line
    (tmp_path / "bin").mkdir()
    spy = tmp_path / "bin" / "git"
    spy.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{tmp_path}/args"\nexec "{shutil.which("git")}" "$@"\n')
    spy.chmod(0o755)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for tok, ok in ((token, True), ("wrong", False)):
            work = tmp_path / f"work-{ok}"
            work.mkdir()
            r = subprocess.run(["bash", "-e", "-c", 'eval "$CHECKOUT"'], cwd=work, capture_output=True, text=True,
                               timeout=60, env={**env, "CHECKOUT": wf["env"]["CHECKOUT"], "READ_TOKEN": tok,
                                                "PATH": f"{tmp_path / 'bin'}:{env['PATH']}",
                                                "GIT_TERMINAL_PROMPT": "0", "GITHUB_SHA": sha,
                                                "GITHUB_SERVER_URL": f"http://127.0.0.1:{srv.server_port}",
                                                "GITHUB_REPOSITORY": "o/r"})
            assert (r.returncode == 0) is ok, r.stderr
            args = (tmp_path / "args").read_text()
            assert "fetch" in args
            seen = args + r.stdout + r.stderr + "".join(p.read_text(errors="replace")
                                                 for p in (work / ".git").rglob("*") if p.is_file())
            assert tok not in seen and want.split()[1] not in seen and "extraheader" not in seen.lower()
        assert git("rev-parse", "HEAD", cwd=tmp_path / "work-True") == sha
    finally:
        srv.shutdown()
        shutil.rmtree(tmp_path / "srv")


def test_ci_web_parts_run_every_test_file_exactly_once(tmp_path):
    """The real step, once per part, with a stand-in python that only notes its files."""
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    py = tmp_path / ".venv" / "bin" / "python"
    py.write_text('#!/bin/sh\n[ "$1 $2 $3" = "-m pytest -q" ] || exit 9\nshift 3\nprintf "%s\\n" "$@" >> ran\n')
    py.chmod(0o755)
    (tmp_path / "neo").symlink_to(REPO / "neo")
    ran = []
    for part in _workflow()["jobs"]["web-python"]["strategy"]["matrix"]["part"]:
        subprocess.run(["bash", "-e", "-c", _step("web-python", "Web app and engine")], cwd=tmp_path, check=True,
                       env={"PATH": "/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path), "PART": str(part)})
        files = (tmp_path / "ran").read_text().split()
        assert files, f"part {part} is empty"
        (tmp_path / "ran").unlink()
        ran += files
    want = [p.relative_to(REPO).as_posix() for p in (REPO / "neo" / "web" / "tests").rglob("test_*.py")]
    assert sorted(ran) == sorted(want)
    py.write_text("#!/bin/sh\nexit 1\n")   # a failing suite must fail the step
    r = subprocess.run(["bash", "-e", "-c", _step("web-python", "Web app and engine")], cwd=tmp_path,
                       capture_output=True, env={"PATH": "/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path), "PART": "1"})
    assert r.returncode != 0


def test_ci_gives_node_the_desktop_test_files_not_the_folder():
    """Node 22 (on GitHub's machines) takes a folder for a module and fails; Node 20 did not."""
    args = _step("js", "Desktop bridge").split()
    assert args[:2] == ["node", "--test"]
    named = {f for a in args[2:] for f in REPO.glob(a) if f.is_file()}
    assert named and named == set((REPO / "desktop" / "test").rglob("*.test.js"))


def test_ci_scripts_parse_and_documented_paths_exist():
    wf = _workflow()
    for j in wf["jobs"].values():
        for s in j["steps"]:
            subprocess.run(["bash", "-n"], input=s["run"].encode(), check=True)
    for rel in ("requirements.txt", "neo/install/source_install.py", "web/package-lock.json",
                "desktop/test", "neo/install/neo-setup"):
        assert (REPO / rel).exists(), rel
