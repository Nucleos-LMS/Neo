"""What puts every turn, and every job a turn starts, under an account that holds no key:
the installer, the updater, the root-owned Claude settings, the change request for Neo's
own code, and the Claude credential a background job asks the service for.

Everything is invented and lives in tmp_path; nothing runs as root.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for _p in (str(ROOT), str(ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import managed_settings_install as M  # noqa: E402
import neo_localmods as L  # noqa: E402
from neo.core import service_send as S  # noqa: E402
from neo.core import spawn_options as so  # noqa: E402
from neo.core import turn_principal as tp  # noqa: E402
from neo.core import turn_user as tu  # noqa: E402
from neo.core.storage import Store  # noqa: E402
from neo.install import neo_update as U  # noqa: E402

ALEX, HARP = "alex@example.com", "harp@example.com"
SH = (ROOT / "neo/install/install.sh").read_text()


# --- root-owned Claude settings ------------------------------------------------

def _managed(tmp_path, *extra):
    d = tmp_path / "claude-code" / "managed-settings.d"
    return d, M.main(["--dir", str(d), *extra], owner=os.getuid())


def test_managed_settings_name_guards_that_exist_and_leave_others_alone(tmp_path):
    (tmp_path / "claude-code").mkdir(mode=0o755)
    admin = tmp_path / "claude-code" / "managed-settings.json"
    admin.write_text('{"mine": 1}')
    d, rc = _managed(tmp_path, "--code-dir", str(ROOT))
    f = d / M.NAME
    got = json.loads(f.read_text())
    assert rc == 0 and got["disableAllHooks"] is False
    cmds = [h["command"] for e in got["hooks"]["PreToolUse"] for h in e["hooks"]]
    assert len(cmds) == 2 and all("<code dir>" not in c and c.endswith("|| exit 2") for c in cmds)
    # root leaves before it runs a file the service could have changed
    root = '[ "$(/usr/bin/id -u)" = 0 ] && exit 0; '
    assert all(c.startswith(root) for c in cmds)
    assert all(os.access(re.match(r'"([^"]+)"', c[len(root):])[1], os.X_OK) for c in cmds)
    as_root = cmds[0].replace("/usr/bin/id -u", "echo 0")
    assert subprocess.run(["sh", "-c", as_root], input="not json", text=True).returncode == 0
    assert f.stat().st_mode & 0o777 == 0o644 and admin.read_text() == '{"mine": 1}'
    assert _managed(tmp_path, "--code-dir", str(ROOT))[1] == 0       # again is fine
    assert sorted(p.name for p in d.iterdir()) == [M.NAME]
    _managed(tmp_path, "--remove")
    assert not f.exists() and admin.exists()


def test_managed_settings_refuse_a_link_an_open_folder_and_a_trick_path(tmp_path):
    out = tmp_path / "elsewhere"
    out.mkdir()
    (tmp_path / "claude-code").symlink_to(out)
    with pytest.raises(SystemExit, match="link"):
        _managed(tmp_path, "--code-dir", str(ROOT))
    assert not list(out.iterdir())
    (tmp_path / "claude-code").unlink()
    (tmp_path / "claude-code").mkdir()
    (tmp_path / "claude-code").chmod(0o777)
    with pytest.raises(SystemExit, match="other than root"):
        _managed(tmp_path, "--code-dir", str(ROOT))
    with pytest.raises(SystemExit, match="full path"):
        _managed(tmp_path, "--code-dir", '/opt/"; true')
    with pytest.raises(SystemExit, match="run as root"):
        M.main(["--remove", "--dir", str(tmp_path)], owner=os.getuid() + 1)


# --- installer and updater -----------------------------------------------------

def _fn(name):
    return re.search(rf"^{name}\(\) \{{.*?^\}}$", SH, re.M | re.S)[0]


def _pool(tmp_path, provision_ok: bool, shared: int):
    rel = tmp_path / "rel" / "tools"
    rel.mkdir(parents=True)
    (rel / "turn_users_provision.sh").write_text(f"exit {0 if provision_ok else 1}\n")
    env = {k: v for k, v in dict(PATH="/usr/bin:/bin", TURN_POOL="16", TURN_PREFIX="neo-turn-",
           TURN_GROUP="neo-turns", NEO_HOME="/x", NEO_DATA="/x", SVC="svc", SHARED_OK=str(shared),
           NEO_PREFIX="/x").items()}
    script = "\n".join([
        "set -euo pipefail", 'log(){ echo "$*"; }', 'die(){ echo "DIE $*"; exit 1; }',
        'env_default(){ echo "SET $1=$2"; }', 'env_set(){ echo "SET $1=$2"; }',
        f'signed_release(){{ echo "{tmp_path}/rel"; }}', "id(){ return 0; }",
        _fn("step_turn_pool"), "step_turn_pool", "echo WENT-ON"])
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout + r.stderr


def test_an_install_without_turn_accounts_stops(tmp_path):
    rc, out = _pool(tmp_path, False, 0)
    assert rc == 1 and "DIE" in out and "WENT-ON" not in out and "NEO_ALLOW_SHARED_ACCOUNT" not in out


def test_an_install_goes_on_without_them_only_when_told_to(tmp_path):
    rc, out = _pool(tmp_path, False, 1)
    assert rc == 0 and "WARNING" in out
    assert "SET NEO_ALLOW_SHARED_ACCOUNT=1" in out and "SET VULCAN_MULTI_USER=0" in out


def test_a_normal_install_forces_the_accounts(tmp_path):
    rc, out = _pool(tmp_path, True, 0)
    assert rc == 0, out
    assert "SET NEO_TURN_USERS=1" in out and "NEO_ALLOW_SHARED_ACCOUNT" not in out


@pytest.fixture
def rel(tmp_path):
    r = tmp_path / "release"
    (r / "tools").mkdir(parents=True)
    sums = {}
    for n in ("turn_users_provision.sh", "turn_stop_root.py",
              "managed_settings_install.py", "turn_firewall.py"):
        (r / "tools" / n).write_text("# signed\n")
        sums[f"tools/{n}"] = hashlib.sha256(b"# signed\n").hexdigest()
    (r / "MANIFEST.json").write_text(json.dumps({"version": "1", "files_sha256": sums}))
    env = tmp_path / "neo.env"
    env.write_text("NEO_TURN_GROUP=sudo\nNEO_TURN_USER_PREFIX=acme-turn-\n")
    return r, types.SimpleNamespace(current=tmp_path / "current", data=tmp_path / "data", env_file=env)


def test_an_update_with_local_changes_says_it_checked_nothing(rel, capsys):
    r, layout = rel
    m = json.loads((r / "MANIFEST.json").read_text())
    (r / "MANIFEST.json").write_text(json.dumps({**m, "local": True}))
    calls = []
    assert U.secure_turns(r, layout, "svc", _runner(calls)) == [] and not calls
    assert "NOT CHECKED: the turn accounts" in capsys.readouterr().err


# --- temporary files -----------------------------------------------------------

@pytest.mark.parametrize("planted", ["nothing", "link", "open"])
def test_a_turns_temporary_files_are_its_own(tmp_path, planted):
    """Runs the inner stage of the real wrapper with /tmp moved into the test."""
    tmp, home, cli = tmp_path / "tmp", tmp_path / "home", tmp_path / "cli"
    tmp.mkdir()
    cli.write_text('#!/bin/sh\necho "$TMPDIR"; echo x > "$TMPDIR/f"\n')
    cli.chmod(0o755)
    want = tmp / ("neo-" + subprocess.check_output(["id", "-un"], text=True).strip())
    if planted == "link":
        (tmp_path / "theirs").mkdir()
        want.symlink_to(tmp_path / "theirs")
    if planted == "open":
        want.mkdir()
        want.chmod(0o777)
    sh = tmp_path / "turn_exec.sh"
    sh.write_text((ROOT / "tools/turn_exec.sh").read_text().replace("/tmp/neo-", f"{tmp}/neo-"))
    r = subprocess.run(["bash", str(sh), "--inner"], capture_output=True, text=True, timeout=30,
                       env={"PATH": "/usr/bin:/bin", "NEO_TURN_CLI": str(cli),
                            "NEO_TURN_HOME": str(home), "TMPDIR": "/tmp"})
    got = Path(r.stdout.strip())
    assert r.returncode == 0 and got.parent == tmp, r.stderr
    assert (got == want) == (planted != "link")
    # the folder lets nobody else in; a file's group bits are only the ACL mask
    assert got.stat().st_mode & 0o777 == 0o700 and (got / "f").stat().st_mode & 0o007 == 0


def test_the_service_can_read_a_file_moved_out_of_the_private_folder(tmp_path):
    """mv keeps the rights a file was made with; the wrapper's are 077."""
    import shutil
    if not shutil.which("setfacl"):
        pytest.skip("no setfacl")
    tmp, home, cli = tmp_path / "tmp", tmp_path / "ws" / ".home", tmp_path / "cli"
    tmp.mkdir()
    home.mkdir(parents=True)
    cli.write_text('#!/bin/sh\necho x > "$TMPDIR/f"; mv "$TMPDIR/f" "$HOME/../f"\n')
    cli.chmod(0o755)
    sh = tmp_path / "turn_exec.sh"
    sh.write_text((ROOT / "tools/turn_exec.sh").read_text().replace("/tmp/neo-", f"{tmp}/neo-"))
    r = subprocess.run(["bash", str(sh), "--inner"], capture_output=True, text=True, timeout=30,
                       env={"PATH": "/usr/bin:/bin", "NEO_TURN_CLI": str(cli),
                            "NEO_TURN_HOME": str(home), "TMPDIR": "/tmp"})
    assert r.returncode == 0, r.stderr
    acl = subprocess.check_output(["getfacl", "-cpE", str(home.parent / "f")], text=True)
    me = subprocess.check_output(["id", "-un"], text=True).strip()
    assert f"user:{me}:rw" in acl and "mask::rw" in acl and "other::---" in acl, acl


def _runner(calls, rc=0):
    def run(argv, **kw):
        calls.append((argv, kw["env"]))
        return subprocess.CompletedProcess(argv, rc, "", "no acl tool")
    return run


def test_an_update_sets_up_all_three_from_private_copies(rel):
    r, layout = rel
    calls = []
    layout.env_file.write_text("NEO_TURN_GROUP=acme-turns\n")
    assert U.secure_turns(r, layout, "svc", _runner(calls)) == [
        "turn_users_provision", "managed_settings_install", "turn_firewall"]
    fw = calls[2][0]
    assert fw[1] == "-I" and fw[3] == "install" and fw[-3:] == ["acme-turns", "--service-user", "svc"]
    assert not [a for argv, _ in calls for a in argv if str(r) in a]
    # Neo also reads the old name, so the rules must be for that group, not the default one
    layout.env_file.write_text("ECHO_TURN_GROUP=old-turns\n")
    U.secure_turns(r, layout, "svc", _runner(calls := []))
    assert calls[2][0][-3] == "old-turns"


def test_an_update_never_firewalls_another_group_than_the_one_named(rel, capsys):
    r, layout = rel
    calls = []
    assert U.secure_turns(r, layout, "svc", _runner(calls)) == [
        "turn_users_provision", "managed_settings_install"]
    assert "NOT SET UP: the firewall" in capsys.readouterr().err
    assert not [a for argv, _ in calls for a in argv if str(r) in a]
    env = calls[0][1]
    assert env["NEO_USER"] == "svc" and env["NEO_TURN_USER_PREFIX"] == "acme-turn-"
    assert "NEO_TURN_GROUP" not in env       # "sudo" out of a file the service can write


def test_an_update_never_runs_a_changed_script_and_says_what_failed(rel, capsys):
    r, layout = rel
    (r / "tools" / "turn_users_provision.sh").write_text("# planted\n")
    calls = []
    assert U.secure_turns(r, layout, "svc", _runner(calls)) == [
        "managed_settings_install"]
    assert len(calls) == 1 and "NOT SET UP: the turn accounts" in capsys.readouterr().err
    assert U.secure_turns(r, layout, "svc", _runner([], rc=1)) == []
    err = capsys.readouterr().err
    assert "no acl tool" in err and "As root, run: /bin/bash" in err
    for p in ("tools/managed_settings_install.py", "tools/turn_firewall.py"):
        assert U.protected_paths([p]) and p in L.RELEASE_ONLY


@pytest.mark.parametrize("changed", [False, True])
def test_the_accounts_script_gets_its_stop_helper_from_the_release(rel, changed):
    r, layout = rel
    if changed:
        (r / "tools/turn_stop_root.py").write_text("# planted\n")
    seen = []

    def run(argv, **kw):
        if argv[0] == "/bin/bash":
            helper = Path(argv[1]).with_name("turn_stop_root.py")
            seen.append(helper.read_text())
        return subprocess.CompletedProcess(argv, 0, "", "")
    done = U.secure_turns(r, layout, "svc", run)
    assert ("turn_users_provision" in done) is not changed
    assert seen == ([] if changed else ["# signed\n"])


# --- changing Neo's own code ---------------------------------------------------

@pytest.fixture
def change(monkeypatch, tmp_path):
    from neo.core import neo_change as C
    from neo.core import org_config, paths
    promote, mods = C._tools()
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.setattr(S, "_ask", lambda store, q: None)
    monkeypatch.setattr(promote, "_is_super_admin", lambda who, *a, **k: who == ALEX)
    monkeypatch.setattr(org_config, "neo_mods_allowed", lambda db=None: True)
    monkeypatch.setattr(paths, "data", lambda *a: tmp_path / "data")
    started = []
    from neo.web.routes import selfmod
    monkeypatch.setattr(selfmod, "_launch_engine", lambda argv, unit="": started.append(argv))
    store = Store(tmp_path / "c.db")
    n, _ = store.get_or_create_task(
        thread_ts="web-1", session_uuid="u1", conversation_id=None, local_task_id="web-1",
        user_message="x", now=1000, task_kind="dm_claude", owner_email=ALEX)
    return types.SimpleNamespace(C=C, store=store, n=n, started=started, tmp=tmp_path)


def _patch(path="docs/NOTE.md", text="hello"):
    return (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
            f"@@ -0,0 +1 @@\n+{text}\n")


def _req(**kw):
    return {"name": "a-note", "message": "Adds a note", "patch": _patch(), **kw}


def _hold(b, who=ALEX, **kw):
    return S.hold(S.Caller(b.store, who, b.n), "neo.change", _req(**kw), None)


def _repo(wt):
    git = ["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)


@pytest.mark.parametrize("patch,shown,why", [
    (_patch(), ["docs/OTHER.md"], "other files"),
    (_patch() + _patch("neo/x.py"), ["docs/NOTE.md"], "other files"),
    (_patch().replace("100644", "120000"), ["docs/NOTE.md"], "adds a link"),
])
def test_what_git_did_must_be_what_the_person_saw(tmp_path, patch, shown, why):
    """The second look: whatever the reading of the diff missed stops here."""
    from neo.core import neo_change as C
    wt = tmp_path / "wt"
    wt.mkdir()
    _repo(wt)
    (tmp_path / "c.patch").write_text(patch)
    (tmp_path / "c.sh").write_text(C._script(tmp_path / "c.patch", shown))
    r = subprocess.run(["bash", str(tmp_path / "c.sh")], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "WORKTREE": str(wt)})
    assert r.returncode == 1 and why in r.stderr, r.stderr


def test_a_change_to_neo_starts_only_after_the_yes_and_is_the_diff_shown(change):
    b = change
    held = _hold(b)
    assert not b.started and held["status"] == "pending"
    q = S.question(b.store, held["id"], ALEX)
    assert "+hello" in str(q["show"]) and "docs/NOTE.md" in str(q["show"])
    out = S.decide(b.store, held["id"], q["digest"], by=ALEX, yes=True, via="web")
    assert out["status"] == "sent" and len(b.started) == 1
    argv = b.started[0]
    assert f"--authorized-by={ALEX}" in argv and f"--task={b.n}" in argv
    script = next(a for a in argv if a.startswith("--patch-script=")).split("=", 1)[1]
    wt = b.tmp / "wt"
    wt.mkdir()
    _repo(wt)
    subprocess.run(["bash", script], check=True, env={"PATH": "/usr/bin:/bin", "WORKTREE": str(wt)})
    assert (wt / "docs/NOTE.md").read_text() == "hello\n"
    assert os.stat(script).st_mode & 0o077 == 0


@pytest.mark.parametrize("code,kw", [
    ("super_admin_required", {"who": HARP}),
    ("bad_name", {"name": "../x"}),
    ("bad_message", {"message": "Authorized-by: someone"}),
    ("bad_message", {"message": "one\ntwo"}),
    ("protected", {"patch": _patch("tools/turn_users_provision.sh")}),
    ("protected", {"patch": _patch("neo/install/neo_update.py")}),
    ("bad_patch", {"patch": _patch("../../etc/x")}),
    ("bad_patch", {"patch": "nothing"}),
    ("bad_patch", {"patch": _patch(text="a\u2028b")}),
    # the header names a harmless file, the lines git believes name another
    ("bad_patch", {"patch": _patch().replace("+++ b/docs/NOTE.md", "+++ b/neo/install/x.py")}),
    ("bad_patch", {"patch": _patch().replace("100644", "120000")}),
    # the name lines point at the other file of the same change, or carry no a/ b/
    ("bad_patch", {"patch": _patch().replace("+++ b/docs/NOTE.md", "+++ b/docs/B.md") + _patch("docs/B.md")}),
    ("bad_patch", {"patch": _patch().replace("+++ b/docs", "+++ x/docs")}),
    # a file with no "diff --git" line of its own, after a finished hunk
    ("bad_patch", {"patch": _patch() + "--- /dev/null\n+++ b/neo/install/x.py\n@@ -0,0 +1 @@\n+x\n"}),
])
def test_a_change_that_cannot_be_shown_plainly_is_refused(change, code, kw):
    with pytest.raises(S.Refused) as e:
        _hold(change, **kw)
    assert e.value.code == code and not change.started


def test_the_private_copy_leaves_links_and_history_out(tmp_path, monkeypatch):
    import selfmod_submit as sub
    from neo.core import turn_send
    code = tmp_path / "code"
    (code / ".git").mkdir(parents=True)
    (code / "a.py").write_text("x = 1\n")
    (code / "link").symlink_to("/etc/hostname")
    monkeypatch.setattr(sub, "CODE", code)
    w = tmp_path / "copy"
    assert sub.start(w) == 0 and not (w / "link").exists()
    (w / "a.py").write_text("x = 2\n")
    (w / "b.py").write_text("y = 1\n")
    sent = []
    monkeypatch.setattr(turn_send, "send", lambda path, req, *a, **k: sent.append((path, req)) or {})
    assert sub.send(w, "a-note", "why") == 0
    path, req = sent[0]
    from neo.core import neo_change as C
    paths = C.patch_paths(req["patch"])
    C._check_names(req["patch"])
    assert path == "neo.change" and paths == ["a.py", "b.py"]


# --- a background job's Claude credential --------------------------------------

@pytest.fixture
def host(monkeypatch, tmp_path):
    from neo.web.routes import turn_claude
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    store = Store(tmp_path / "h.db")
    n, _ = store.get_or_create_task(
        thread_ts="web-1", session_uuid="u1", conversation_id=None, local_task_id="web-1",
        user_message="x", now=1000, task_kind="dm_claude", owner_email=HARP)
    monkeypatch.setattr(so, "auth_env", lambda base, who, st, **k: types.SimpleNamespace(
        authorized=True, env={so.CREDENTIAL_ENV_NAMES[0]: f"invented-seat-of-{who}", "OTHER_KEY": "no"},
        meter=so.SEAT_METER, reason="seat", attempt_id="att-1"))
    booked = []
    monkeypatch.setattr(so, "_settle_ledger",
                        lambda st, task, res, **k: booked.append((task, res, k)) or (True, None))
    app = FastAPI()
    app.state.store = store
    turn_claude.register_router(app)
    with TestClient(app, base_url="http://127.0.0.1:8443", client=("127.0.0.1", 5)) as c:
        c.n, c.booked, c.app2 = n, booked, app
        yield c


URL = "/internal/turn/claude-auth"


def test_a_job_gets_its_own_persons_credential_and_nothing_else(host):
    tok = {tp.HEADER: tp.mint(host.n, HARP)}
    r = host.post(URL, json={"action": "auth", "requester": ALEX, "task_number": 1}, headers=tok).json()
    assert r["requester"] == HARP and r["task_number"] == host.n
    assert set(r["env"]) == set(so.CREDENTIAL_ENV_NAMES) and "OTHER_KEY" not in str(r)
    assert host.post(URL, json={"action": "auth"}).status_code in (401, 403)
    assert host.post(URL, json={"action": "auth"}, headers={tp.HEADER: "x"}).status_code in (401, 403)
    with TestClient(host.app2, client=("203.0.113.9", 5)) as far:
        assert far.post(URL, json={"action": "auth"}, headers=tok).status_code == 403


def test_a_job_books_its_cost_only_with_the_receipt(host):
    tok = {tp.HEADER: tp.mint(host.n, HARP)}
    a = host.post(URL, json={"action": "auth"}, headers=tok).json()
    body = {"action": "settle", "receipt": a["receipt"], "attempt_id": a["attempt_id"],
            "meter": a["meter"], "result": {"total_cost_usd": -5, "cost_known": True}}
    assert host.post(URL, json={**body, "meter": "org"}, headers=tok).status_code == 403
    assert host.post(URL, json={**body, "attempt_id": "att-2"}, headers=tok).status_code == 403
    assert not host.booked
    assert host.post(URL, json=body, headers=tok).json()["ok"]
    task, res, kw = host.booked[0]
    assert task == host.n and res["total_cost_usd"] == 0.0 and kw["payer"] == f"seat:{HARP}"


def test_detach_asks_the_service_and_only_takes_its_own_task(monkeypatch):
    import detach
    seen = []
    ans = {"ok": True, "env": {n: "" for n in so.CREDENTIAL_ENV_NAMES}, "meter": so.SEAT_METER,
           "attempt_id": "a", "receipt": "r", "requester": HARP, "task_number": 7}
    ans["env"][so.CREDENTIAL_ENV_NAMES[0]] = "invented"
    monkeypatch.setattr(detach, "_loopback_post",
                        lambda path, body, h, env=None, timeout=5: seen.append((path, body)) or (200, ans))
    monkeypatch.setattr(so, "service_env_value", lambda *a, **k: "")
    base = {"NEO_TURN_TOKEN": "t"}
    d = detach._host_auth(so, base, {"task_number": 7, "requester": HARP})
    assert d.authorized and d.env[so.CREDENTIAL_ENV_NAMES[0]] == "invented" and "invented" not in str(base)
    detach._host_settle(d, {"total_cost_usd": 1.0, "secret": "x"})
    assert seen[-1][1]["action"] == "settle" and "secret" not in seen[-1][1]["result"]
    assert detach._host_auth(so, base, {"task_number": 8}) is None
    assert detach._host_auth(so, base, {"task_number": 7, "requester": ALEX}) is None
    monkeypatch.setattr(so, "service_env_value", lambda *a, **k: "set")   # the service itself
    assert detach._host_auth(so, base, {"task_number": 7}) is None


# --- lanes and reviews ---------------------------------------------------------

def test_a_lane_never_starts_under_the_services_account(monkeypatch, tmp_path):
    import swarm_lanes
    (tmp_path / "cwd").write_text(str(tmp_path))
    ran = []
    monkeypatch.setattr(swarm_lanes.subprocess, "Popen",
                        lambda *a, **k: ran.append(a) or types.SimpleNamespace(pid=1))
    monkeypatch.setenv("NEO_TURN_USERS", "1")
    monkeypatch.delenv("NEO_ALLOW_SHARED_ACCOUNT", raising=False)
    assert swarm_lanes._default_launch(tmp_path, {"parent_task": 1, "requester": ALEX}) == 0
    assert not ran and "REFUSED" in (tmp_path / "run.log").read_text()


def test_a_review_runs_under_an_account_of_its_own_or_not_at_all(monkeypatch, tmp_path):
    import swarm_review
    from neo.core import paths
    ran = []
    monkeypatch.setattr(paths, "workspace_base", lambda *a: tmp_path)
    monkeypatch.setattr(so, "auth_env", lambda *a, **k: types.SimpleNamespace(
        authorized=True, env={}, meter="org", reason="", attempt_id="a", system_job=None))
    monkeypatch.setattr(swarm_review.subprocess, "run", lambda cmd, **k: ran.append(cmd) or
                        subprocess.CompletedProcess(cmd, 0, '{"result": "fine"}', ""))

    def no(*a, **k):
        raise tu.TurnUserUnavailable("no pool")
    monkeypatch.setattr(tu, "apply_cli", no)
    try:
        out = swarm_review._spawn_claude("diff", "sys")
    except tu.TurnUserUnavailable:
        out = "ERROR"
    assert not ran and "ERROR" in out
