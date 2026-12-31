"""Root never runs code, or writes through a link, that Neo's own user controls.

The service user owns $NEO_DATA, and with "Let Neo change itself" on it wrote part of
`current`. Every test plants a harmless stand-in where that user could and checks that
the installer or the updater does not touch it. Nothing here runs as root.
"""
import getpass
import hashlib
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

import pytest

from neo.install import neo_update as U
from neo.install import source_install as SI

pytestmark = pytest.mark.usefixtures("settings_there")

REPO = Path(__file__).resolve().parents[3]
SH = (REPO / "neo/install/install.sh").read_text()
HELPERS = ("log", "die", "signed_release", "plain", "as_svc", "svc_dir", "verify_sig", "fetch", "key_fingerprint")


def _fn(name, text=SH):
    m = re.search(rf"^{name}\(\) \{{(?:[^\n]*\}}$|.*?^\}}$)", text, re.M | re.S)
    return m[0] if m else ""


def _exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def box(tmp_path):
    """A throwaway prefix and data folder; runuser and chown are stand-ins."""
    b = types.SimpleNamespace(tmp=tmp_path, prefix=tmp_path / "prefix", data=tmp_path / "data",
                              etc=tmp_path / "etc", bin=tmp_path / "bin", outside=tmp_path / "outside")
    for d in (b.prefix / "releases", b.data, b.etc, b.bin, b.outside):
        d.mkdir(parents=True)
    _exe(b.bin / "runuser", f'''echo "$(ps -o sid= -p $$ | tr -d ' ') $$" >> {tmp_path}/sessions
shift 3; AS_SVC=1 exec "$@"''')
    _exe(b.bin / "chown", ":")

    def run(call, functions, pre="", **env):
        script = "\n".join(["set -euo pipefail", *(_fn(f) for f in (*HELPERS, "apt_in_two_parts")), *(_fn(f) for f in functions),
                            pre, call])
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60, env={
            "PATH": f"{b.bin}:{os.environ['PATH']}", "HOME": str(tmp_path), "SVC": "svc",
            "NEO_PREFIX": str(b.prefix), "NEO_HOME": str(b.prefix / "current"),
            "NEO_DATA": str(b.data), "NEO_ETC": str(b.etc), **env})

    def release(name, says):
        """A release whose root-run files print SAYS."""
        r = b.prefix / "releases" / name
        _exe(r / "tools/turn_users_provision.sh", f'echo "{says} home=$NEO_HOME"')
        for f in ("app_launcher_install.py", "app_launcher_root.py", "turn_firewall.py"):
            (r / "tools" / f).write_text(f"print('{says}')\n")
        (r / "neo/core").mkdir(parents=True)
        (r / "neo/core/upload_limit.py").write_text(f"print('{says}')\n")
        _exe(r / ".venv/bin/python", f'echo "{says} $*" >> {tmp_path}/python-ran')
        return r

    b.run, b.release = run, release
    return b


def _installed(b, vendor: bool, signed: bool = True):
    if signed:
        good = b.release("1.0", "SIGNED")
        if vendor:
            (b.prefix / "vendor").symlink_to(good)
    (b.prefix / "current").symlink_to(b.release("1.0+local.1", "PLANTED"))


STEPS = {
    "turn pool": ("step_turn_pool", 'step_turn_pool',
                  dict(TURN_POOL="2", TURN_PREFIX="t", TURN_GROUP="g")),
    "turn firewall": ("step_turn_firewall", 'step_turn_firewall',
                      dict(TURN_POOL="2", TURN_GROUP="g")),
    "app launcher": ("step_app_launcher", 'step_app_launcher', dict(APP_USER="apps")),
    "upload limit": ("render_upload_conf", 'render_upload_conf; cat "$NEO_UPLOAD_CONF"', {}),
    "browser libraries": ("step_browser_libs", 'step_browser_libs; cat "$HOME/python-ran" 2>/dev/null || true', {}),
}


def _step(b, name):
    fn, call, env = STEPS[name]
    if name == "upload limit":
        env = {"NEO_UPLOAD_CONF": str(b.tmp / "upload.conf")}
    # Root's home folder is not ours in a test: the launcher step's private folder goes in the throwaway one.
    pre = 'env_default() { :; }\nmktemp() { command mktemp -d "$HOME/private.XXXXXX"; }'
    if name == "upload limit":  # the real renderer writes --out; the stand-in only prints
        pre += '\npython3() { command python3 "$@"; command python3 -I "$2" > "$NEO_UPLOAD_CONF"; }'
    r = b.run(call, [fn], pre=pre, **env)
    return r.stdout + r.stderr


@pytest.mark.parametrize("vendor", [True, False], ids=["vendor link", "no vendor link"])
@pytest.mark.parametrize("name", STEPS)
def test_installer_steps_run_the_signed_release_not_current(box, name, vendor):
    _installed(box, vendor)
    out = _step(box, name)
    assert "SIGNED" in out and "PLANTED" not in out, out


@pytest.mark.parametrize("name", STEPS)
def test_installer_steps_run_nothing_when_the_signed_release_is_gone(box, name):
    _installed(box, vendor=False, signed=False)
    assert "PLANTED" not in _step(box, name)


def test_a_server_from_before_the_vendor_link_still_upgrades(box):
    (box.prefix / "current").symlink_to(box.release("1.0", "SIGNED"))
    assert "SIGNED" in _step(box, "turn pool")


def test_the_turn_wrapper_is_still_called_by_the_current_path(box):
    _installed(box, vendor=True)
    assert f"home={box.prefix}/current" in _step(box, "turn pool")


def test_browser_libraries_ignore_modules_in_the_current_folder(box):
    _installed(box, vendor=True)
    assert "-I -m playwright install-deps" in _step(box, "browser libraries")


def test_the_package_unpacked_is_the_one_verified(box):
    def package(d: Path, says: str) -> Path:
        src = d / "neo-1.0/neo/install"
        src.mkdir(parents=True)
        (src / "neo_update.py").write_text(says)
        subprocess.run(["tar", "-czf", d / "neo-1.0.tar.gz", "-C", d, "neo-1.0"], check=True)
        return d / "neo-1.0.tar.gz"
    good, other = package(box.tmp / "a", "SIGNED"), package(box.tmp / "b", "PLANTED")
    Path(f"{good}.sig").write_text("sig")
    for d in (box.prefix, box.data):
        (d / "downloads").mkdir()
    # The service user swaps its copy right after the signature check.
    pre = f'''key_fingerprint() {{ :; }}
verify_sig() {{ cp {other} "$NEO_DATA/downloads/neo-1.0.tar.gz"; }}'''
    r = box.run('step_trust; cat "$INSTALL_SRC/neo_update.py"', ["step_trust"], pre=pre,
                ARTIFACT=str(good), PUBKEY="", TMPDIR=str(box.tmp))
    assert r.returncode == 0, r.stderr
    assert "SIGNED" in r.stdout and "PLANTED" not in r.stdout


def _vault_block():
    m = re.search(r'  # vault master key.*?\n  fi\n', SH, re.S)
    return "vault() {\n" + m[0] + "}\nvault"


def test_the_vault_key_is_not_made_through_a_link(box):
    (box.data / "credentials").mkdir()
    (box.data / "credentials/vault_master.key").symlink_to(box.outside / "made-by-root")
    r = box.run(_vault_block(), [])
    assert not (box.outside / "made-by-root").exists()
    assert r.returncode != 0 and "could not create" in r.stderr


def test_the_vault_key_is_made_once(box):
    (box.data / "credentials").mkdir()
    for _ in range(2):
        r = box.run(_vault_block(), [])
        assert r.returncode == 0, r.stderr
        key = (box.data / "credentials/vault_master.key").read_text()
    import base64
    assert len(base64.urlsafe_b64decode(key)) == 32
    assert (box.data / "credentials/vault_master.key").stat().st_mode & 0o777 == 0o600


def test_root_makes_no_folder_for_the_service_user_in_its_own_data_folder(box):
    (box.data / "home").symlink_to(box.outside)
    _exe(box.bin / "install", f'''for a; do last="$a"; done
[ -n "${{AS_SVC:-}}" ] || echo "$*" >> {box.tmp}/made-as-root
exec mkdir -p "$last"''')
    r = box.run("step_layout", ["step_layout"], NEO_WEB_ROOT=str(box.data / "www"),
                NEO_ACME_ROOT=str(box.data / "acme"), SVC=getpass.getuser())
    assert r.returncode == 0, r.stderr
    root = (box.tmp / "made-as-root").read_text().splitlines()
    given = [x for x in root if "-o root" not in x and not x.endswith("/data") and f"{box.data}/" in x]
    assert not given, given
    assert (box.data / "credentials").is_dir() and (box.data / "www").is_dir()


def test_a_folder_of_root_is_never_handed_over(box):
    """The service user can give one of root's folders an expected name."""
    (box.data / "jobs").mkdir()
    _exe(box.bin / "chown", f'echo "$*" >> {box.tmp}/chowned')
    r = box.run('svc_dir 0750 "$NEO_DATA/jobs"', [], SVC="somebody-else", NEO_WEB_ROOT="/x")
    assert r.returncode == 0 and "does not belong to" in r.stdout + r.stderr
    assert not (box.tmp / "chowned").exists() and _mode(box.data / "jobs") != 0o750


def test_the_certificate_folder_is_not_made_through_a_link(box):
    box.outside.chmod(0o700)
    (box.data / "acme").symlink_to(box.outside)
    _exe(box.bin / "install", 'for a; do last="$a"; done; mkdir -p "$last"; [ -L "$last" ] && chmod 0755 "$last"; true')
    r = box.run("step_layout", ["step_layout"], NEO_WEB_ROOT=str(box.data / "www"),
                NEO_ACME_ROOT=str(box.data / "acme"), SVC=getpass.getuser())
    assert _mode(box.outside) == 0o700
    assert r.returncode != 0 and "is a link" in r.stderr


def test_ctrl_c_stops_the_installer(box):
    text = "\n".join(x for x in SH.splitlines() if x.startswith("trap ") and "INT" in x)
    # As in a terminal. Started in the background (a script, a CI wrapper) the tests
    # inherit "ignore Ctrl-C", and bash cannot set a trap for an ignored signal.
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        r = box.run("kill -INT $$; echo went on", [], pre=text)
    finally:
        signal.signal(signal.SIGINT, before)
    assert r.returncode == 130 and "went on" not in r.stdout


@pytest.mark.skipif(not shutil.which("jq"), reason="needs jq")
def test_the_setup_answers_are_not_written_through_a_link(box):
    target = box.outside / "file"
    target.write_text("untouched")
    for n in ("setup-prefill.json", "setup-prefill.json.tmp"):
        (box.data / n).symlink_to(target)
    _exe(box.bin / "install", ":")
    env = {k: "" for k in ("ACCESS", "ACCESS_KIND", "ORG_KIND", "BASE", "ADMIN_NAME", "TZ_NAME")}
    r = box.run("write_prefill", ["write_prefill"], ORG_NAME="Acme", ADMIN_EMAIL="a@example.com", **env)
    assert r.returncode == 0, r.stderr
    assert target.read_text() == "untouched"
    assert json.loads((box.data / "setup-prefill.json").read_text()) == {"org_name": "Acme", "admin_email": "a@example.com"}


def test_service_user_code_gets_a_session_of_its_own(box):
    (box.etc / "neo.env").write_text("X=1\n")
    r = box.run('as_neo bash -c \'echo "x=$X"\'', ["as_neo"])
    assert r.stdout.strip() == "x=1", r.stderr
    sid, _pid = (box.tmp / "sessions").read_text().split()
    assert int(sid) != os.getsid(0)      # led by the time limit around it


# -- neo-setup -------------------------------------------------------------------

def _neo_setup(box, *args):
    text = (REPO / "neo/install/neo-setup").read_text()
    for k, v in {"ETC": box.etc, "PREFIX": box.prefix, "HOME": box.prefix / "current", "USER": "svc"}.items():
        text = text.replace(f"@NEO_{k}@", str(v))
    (box.etc / "neo.env").write_text("")
    _exe(box.bin / "id", "echo 0")
    r = subprocess.run(["bash", "-c", text, "neo-setup", *args], capture_output=True, text=True, timeout=30,
                       env={"PATH": f"{box.bin}:{os.environ['PATH']}"})
    ran = box.tmp / "python-ran"
    return r, ran.read_text() if ran.exists() else ""


@pytest.mark.parametrize("vendor", [True, False], ids=["vendor link", "no vendor link"])
def test_neo_setup_runs_the_signed_release(box, vendor):
    _installed(box, vendor)
    _, ran = _neo_setup(box, "password-mail")
    assert "SIGNED" in ran and "PLANTED" not in ran


def test_neo_setup_app_keys_runs_the_signed_release(box, monkeypatch):
    _installed(box, True)
    r, ran = _neo_setup(box, "app-keys")
    assert r.returncode and "NEO_DATA" in r.stderr and not ran         # no folder, no guess
    text = (REPO / "neo/install/neo-setup").read_text()
    line = next(ln for ln in text.splitlines() if "app_key_changes.py" in ln)
    assert line.split()[:3] == ["exec", '"$PY"', "-I"] and '"$NEO_HOME/neo/install/' in line


def test_neo_setup_stops_when_the_signed_release_is_gone(box):
    _installed(box, vendor=False, signed=False)
    r, ran = _neo_setup(box, "password-mail")
    assert r.returncode == 3 and "run Neo's installer again" in r.stderr and not ran


# -- bootstrap -------------------------------------------------------------------

PKCS8 = re.search(r"^ED25519_PKCS8_PREFIX='?([^'\n]*)'?$", (REPO / "neo/install/bootstrap.sh.in").read_text(), re.M)[1]


def _finish(box, fc, call="finish_enrollment_perms"):
    text = (REPO / "neo/install/bootstrap.sh.in").read_text()
    _exe(box.bin / "id", "echo 0")
    _exe(box.bin / "getent", ":")
    names = ("log", "die", "finish_enrollment_perms", "in_fc", "fc_put", "fc_keep_key", "fc_perms", "redeem",
             "instance_pem")
    pre = "\n".join(_fn(f, text) for f in names)
    return subprocess.run(["bash", "-c", f"set -euo pipefail\numask 077\n{pre}\n{call}"],
                          capture_output=True, text=True, timeout=30,
                          env={"PATH": f"{box.bin}:{os.environ['PATH']}", "FC": str(fc), "NEO_DATA": str(fc.parent),
                               "WORK": str(box.tmp), "EMAIL": "a@example.com", "INVITE": "", "FEED_ORIGIN": "x",
                               "FEED_URL": "x", "ED25519_PKCS8_PREFIX": PKCS8})


def _mode(p):
    return p.stat().st_mode & 0o777


def test_enrollment_files_get_their_permissions(box):
    fc = box.data / "feed-client"
    fc.mkdir()
    for n in ("instance.json", "instance.key"):
        (fc / n).write_text("{}")
    r = _finish(box, fc)
    assert r.returncode == 0, r.stderr
    assert [_mode(fc), _mode(fc / "instance.json"), _mode(fc / "instance.key")] == [0o750, 0o640, 0o600]


@pytest.mark.parametrize("plant", ["folder", "file"])
def test_enrollment_permissions_do_not_follow_links(box, plant):
    fc = box.data / "feed-client"
    other = box.outside / "instance.json"
    for n in ("instance.json", "instance.key"):
        (box.outside / n).write_text("{}")
        (box.outside / n).chmod(0o604)
    box.outside.chmod(0o705)
    if plant == "folder":
        fc.symlink_to(box.outside)
    else:
        fc.mkdir()
        (fc / "instance.key").write_text("")
        (fc / "instance.json").symlink_to(other)
    r = _finish(box, fc)
    assert r.returncode == 0, r.stderr
    assert _mode(other) == 0o604 and _mode(box.outside) == 0o705


FAKE_FEED = """neo_curl() { echo '{"instance_id": "inst_%s"}' > "$WORK/redeem.out"; echo 200; }
redeem""" % ("a" * 24)


def test_enrolling_writes_both_files(box):
    fc = box.data / "feed-client"
    r = _finish(box, fc, FAKE_FEED)
    assert r.returncode == 0, r.stderr
    assert len((fc / "instance.key").read_bytes()) == 32 and _mode(fc / "instance.key") == 0o600
    assert json.loads((fc / "instance.json").read_text())["instance_id"] == "inst_" + "a" * 24


@pytest.mark.parametrize("plant", ["folder", "file"])
def test_enrolling_again_does_not_write_through_links(box, plant):
    fc = box.data / "feed-client"
    target = box.outside / "file"
    target.write_text("untouched")
    box.outside.chmod(0o705)
    if plant == "folder":
        fc.symlink_to(box.outside)
    else:
        fc.mkdir()
        for n in (".instance.json.tmp", ".instance.key.tmp"):
            (fc / n).symlink_to(target)
    _finish(box, fc, FAKE_FEED)
    assert target.read_text() == "untouched" and _mode(box.outside) == 0o705
    assert [p.name for p in box.outside.iterdir()] == ["file"]


# -- the updater -----------------------------------------------------------------

@pytest.fixture
def layout(box):
    (box.etc / "neo.env").write_text("")
    return U.Layout(root=box.prefix, data=box.data, etc=box.etc)


def test_status_and_migration_record_are_not_written_through_a_link(box, layout):
    target = box.outside / "file"
    target.write_text("[]")
    (box.data / "update-status.tmp").symlink_to(target)
    U.Status(layout).write(state="idle")
    (box.data / "migrations-applied.json").symlink_to(target)
    rel = box.prefix / "releases/2.0"
    rel.mkdir()
    (rel / "m.py").write_text("")
    U.SystemOps(layout, "svc").run_migrations(rel, {"migrations": ["m.py"]})
    assert target.read_text() == "[]"
    assert json.loads((box.data / "migrations-applied.json").read_text()) == ["m.py"]
    assert _mode(box.data / "update-status.json") == 0o644


@pytest.mark.parametrize("name", ["update-status.json", "migrations-applied.json"])
def test_a_private_file_is_not_published_through_a_link(box, layout, name):
    secret = box.outside / "root-only"
    secret.write_text('{"stand-in": "private"}')
    (box.data / name).symlink_to(secret)
    U.Status(layout).write(state="idle")
    rel = box.prefix / "releases/2.0"
    rel.mkdir()
    (rel / "m.py").write_text("")
    U.SystemOps(layout, "svc").run_migrations(rel, {"migrations": ["m.py"]})
    assert not (box.data / name).is_symlink()
    assert "stand-in" not in (box.data / name).read_text()


def test_a_downloaded_signature_is_not_written_through_a_link(box, layout):
    feed = box.tmp / "feed"
    feed.mkdir()
    (feed / "neo-2.0.tar.gz").write_bytes(b"package")
    (box.data / "downloads").mkdir()
    target = box.outside / "file"
    (box.data / "downloads/neo-2.0.tar.gz.sig").symlink_to(target)
    dest, sig = U.Updater(layout, ops=object(), service_user="svc").download(
        {"_feed": f"file://{feed}", "url": "neo-2.0.tar.gz", "sig": "c2ln"})
    assert not target.exists()
    assert sig.read_text() == "c2ln" and dest.read_bytes() == b"package"
    assert _mode(dest.parent) == 0o700


def test_what_root_reads_back_is_not_in_the_service_users_folder(layout):
    for p in (layout.downloads, layout.snapshots, layout.journal_file):
        assert layout.data not in p.parents


def _db(path, value):
    import sqlite3
    c = sqlite3.connect(path)
    with c:
        c.execute("CREATE TABLE IF NOT EXISTS t (v)")
        c.execute("DELETE FROM t")
        c.execute("INSERT INTO t VALUES (?)", (value,))
    c.close()


def _value(path):
    import sqlite3
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT v FROM t").fetchone()[0]
    finally:
        c.close()


def test_a_database_is_put_back(box, layout):
    _db(box.data / "state.db", "before")
    (box.data / "state.db").chmod(0o640)
    snap = U.snapshot_dbs(layout, "pre-2.0")
    assert _mode(layout.snapshots) == 0o700
    _db(box.data / "state.db", "after")
    assert U.restore_snapshot(layout, snap) == ["state.db"]
    assert _value(box.data / "state.db") == "before" and _mode(box.data / "state.db") == 0o640


def test_a_linked_database_of_another_user_is_not_copied(box, layout, monkeypatch):
    for n in ("own.db", "linked.db"):
        _db(box.outside / n, n)
    _db(box.data / "state.db", "x")
    (box.data / "linked.db").symlink_to(box.outside / "linked.db")
    assert [p.name for p in U.find_dbs(layout)] == ["linked.db", "state.db"]  # the user's own: another disk
    real = Path.stat

    def stat_(self, **kw):
        st = real(self, **kw)
        return types.SimpleNamespace(st_uid=0, st_mode=st.st_mode) if self.name == "linked.db" else st
    monkeypatch.setattr(U.Path, "stat", stat_)
    assert [p.name for p in U.find_dbs(layout)] == ["state.db"]


@pytest.mark.parametrize("side", ["-journal", "-wal", "-shm"])
def test_a_copy_of_the_databases_does_not_wait_on_a_pipe_beside_one(box, layout, side):
    _db(box.data / "state.db", "x")
    os.mkfifo(box.data / f"state.db{side}")
    code = (f"import sys, types; sys.path.insert(0, {str(REPO / 'neo/install')!r}); import neo_update as U; "
            "from pathlib import Path; "
            f"U.snapshot_dbs(types.SimpleNamespace(data=Path({str(box.data)!r}), snapshots=Path({str(box.tmp / 'snaps')!r})), 'x')")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert f"state.db{side} is not a regular file" in r.stderr
    assert not list((box.tmp / "snaps").iterdir())


def test_no_read_of_a_database_waits_on_a_pipe(box):
    """Also beside the file a link leads to: that is where SQLite looks."""
    (box.data / "real").mkdir()
    _db(box.data / "real/x.db", "x")
    (box.data / "state.db").symlink_to(box.data / "real/x.db")
    os.mkfifo(box.data / "real/x.db-journal")
    code = (f"import sys, types; sys.path.insert(0, {str(REPO / 'neo/install')!r}); import neo_update as U; "
            f"from pathlib import Path; D = Path({str(box.data)!r}); L = types.SimpleNamespace(data=D, state_db=D / 'state.db', "
            f"snapshots=Path({str(box.tmp / 'snaps')!r}))\n"
            "print(U.org_setting(L, 'update_channel', 'stable'), U.SystemOps.inflight_turns(types.SimpleNamespace(layout=L)))\n"
            "try: U.snapshot_dbs(L, 'x')\nexcept U.UpdateError as e: print(e)")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.stdout.startswith("stable 0\n") and "x.db-journal is not a regular file" in r.stdout, r.stdout + r.stderr


def test_the_name_of_a_database_chooses_no_other_file(box, layout):
    """Neo's account names these files, and root opens them."""
    (box.tmp / "sys").mkdir()
    (box.tmp / "priv").mkdir()
    _db(box.tmp / "priv/p", "secret")
    up = os.path.relpath(box.tmp, box.data).replace("/", "%2F")
    names = [f"{up}%2Fsys%2Fnologin?mode=rwc&y.db", f"{up}%2Fpriv%2Fp?.db", os.fsdecode(b"\xff.db")]
    for n in names:
        _db(box.data / n, "own")
    snap = U.snapshot_dbs(layout, "pre-2.0")
    assert not list((box.tmp / "sys").iterdir())
    index = json.loads((snap / "index.json").read_text())
    assert set(names) <= set(index)
    for n in names:
        c = sqlite3.connect(snap / index[n]["file"])
        assert "own" in "".join(c.iterdump())
        c.close()


def test_no_two_databases_share_a_copy(box, layout):
    """An undo refused both: the second copy had replaced the first."""
    names = ["web-data/chat.db", "web-data__chat.db"]
    (box.data / "web-data").mkdir(exist_ok=True)
    for n in names:
        _db(box.data / n, "own " + n)
    snap = U.snapshot_dbs(layout, "pre-2.0")
    for n in names:
        (box.data / n).unlink()
    assert set(names) <= set(U.restore_snapshot(layout, snap))
    for n in names:
        c = sqlite3.connect(box.data / n)
        assert "own " + n in "".join(c.iterdump())
        c.close()


def test_a_path_that_cannot_be_looked_at_is_a_database_error(box, layout):
    (box.data / "file").write_text("")
    os.mkfifo(box.data / "p.db")
    for bad in (box.data / "file/state.db", box.data / ("x" * 249 + ".db"), box.data, box.data / "p.db"):
        layout = types.SimpleNamespace(data=box.data, state_db=bad)
        with pytest.raises(sqlite3.OperationalError, match="p.db is not a regular file" if bad.name == "p.db" else ""):
            U._db_row(layout, "SELECT 1")


def test_the_updater_opens_every_database_in_one_way():
    src = (REPO / "neo/install/neo_update.py").read_text()
    assert src.count("?mode=ro") == 1 and re.search(r"_OPEN_DB = .*?mode=ro", src, re.S)
    approval = src.index("SELECT branch, status FROM selfmod_promotions")
    assert "_db_row(" in src[approval - 200:approval]


def test_a_database_that_cannot_be_put_back_in_time_is_a_plain_refusal(box, layout, monkeypatch):
    _db(box.data / "state.db", "before")
    snap = U.snapshot_dbs(layout, "pre-2.0")
    monkeypatch.setattr(U, "_RESTORE_DB", "import time; time.sleep(60)")
    real = U.subprocess.run
    monkeypatch.setattr(U.subprocess, "run", lambda cmd, **kw: real(cmd, **{**kw, "timeout": kw["timeout"] and 1}))
    with pytest.raises(U.UpdateError, match="could not put state.db back: .* took longer than allowed"):
        U.restore_snapshot(layout, snap)


def test_root_puts_databases_back_as_the_service_user(box, layout, monkeypatch):
    _db(box.data / "state.db", "before")
    snap = U.snapshot_dbs(layout, "pre-2.0")
    calls = []
    monkeypatch.setattr(U.os, "geteuid", lambda: 0)
    monkeypatch.setattr(U.os, "chown", lambda *a: calls.append("root chown"))
    monkeypatch.setattr(U.subprocess, "run", lambda cmd, **kw: calls.append(kw) or types.SimpleNamespace(returncode=0))
    U.restore_snapshot(layout, snap)
    own = box.data.stat()
    assert len(calls) == 1 and calls[0] != "root chown"
    assert (calls[0]["user"], calls[0]["group"], calls[0]["extra_groups"]) == (own.st_uid, own.st_gid, [])


def test_only_a_database_is_put_back(box, layout):
    """An update an older updater began has its snapshot in the data folder."""
    snap = box.data / "snapshots/20260101T000000Z-pre-2.0"
    snap.mkdir(parents=True)
    (snap / "x").write_text("root's private file")
    (snap / "index.json").write_text(json.dumps({"x.db": {"file": "x", "uid": 0, "gid": 0, "mode": 0o644}}))
    with pytest.raises(U.UpdateError, match="not a database"):
        U.restore_snapshot(layout, snap)
    assert not (box.data / "x.db").exists()


def test_the_web_app_is_not_copied_through_a_link(box, layout, monkeypatch):
    rel = box.prefix / "releases/2.0"
    (rel / "web/dist").mkdir(parents=True)
    (rel / "web/dist/index.html").write_text("new")
    (box.data / "www").mkdir()
    (box.data / "www/index.html").write_text("old")
    real = shutil.copytree

    def copytree(src, dst, **kw):
        def swap_first(a, b):  # the service user swaps the half-made copy for a link
            for d in [p for p in box.data.iterdir() if p.name != "www" and p.is_dir() and not p.is_symlink()]:
                moved = d.rename(box.tmp / ("moved-" + d.name))
                d.symlink_to(box.outside)
                assert moved
            return shutil.copy2(a, b)
        return real(src, dst, copy_function=swap_first, **kw)
    monkeypatch.setattr(U.shutil, "copytree", copytree)
    try:
        U.publish_spa(rel, layout)
    except (OSError, U.UpdateError):
        pass  # refusing is fine too
    assert not list(box.outside.iterdir())


def test_the_web_app_is_published(box, layout):
    rel = box.prefix / "releases/2.0"
    (rel / "web/dist/assets").mkdir(parents=True)
    (rel / "web/dist/index.html").write_text("new")
    (box.data / "www").mkdir()
    (box.data / "www/gone.js").write_text("old")
    U.publish_spa(rel, layout)
    assert (box.data / "www/index.html").read_text() == "new" and _mode(box.data / "www") == 0o755
    assert sorted(p.name for p in box.data.iterdir()) == ["www"] and not (box.data / "www/gone.js").exists()


def test_prune_deletes_only_snapshots(box, layout):
    names = [f"2026010{i}T000000Z-pre-{i}" for i in range(1, 6)]
    for i, n in enumerate(names):
        ((layout.snapshots if i > 2 else box.data / "snapshots") / n).mkdir(parents=True)
    (box.data / "snapshots/restore-abc").mkdir()
    U.prune(layout)
    assert sorted(p.name for p in layout.snapshots.iterdir()) == names[3:]
    assert sorted(p.name for p in (box.data / "snapshots").iterdir()) == [names[2], "restore-abc"]


def test_planted_snapshots_never_push_out_roots(box, layout):
    (layout.snapshots / "20260101T000000Z-pre-1").mkdir(parents=True)
    for i in range(4):
        (box.data / f"snapshots/9999999{i}T999999Z-x").mkdir(parents=True)
    U.prune(layout)
    assert [p.name for p in layout.snapshots.iterdir()] == ["20260101T000000Z-pre-1"]
    assert len(list((box.data / "snapshots").iterdir())) == 2


def test_a_web_root_that_links_nowhere_does_not_stop_an_update(box, layout):
    rel = box.prefix / "releases/2.0"
    (rel / "web/dist").mkdir(parents=True)
    (rel / "web/dist/index.html").write_text("new")
    (box.data / "www").symlink_to(box.outside / "gone")
    U.publish_spa(rel, layout)
    assert (box.data / "www/index.html").read_text() == "new" and not (box.data / "www").is_symlink()


def test_prune_does_not_follow_a_link_to_other_folders(box, layout):
    for n in "abcdef":
        (box.outside / n).mkdir()
    (box.data / "snapshots").symlink_to(box.outside)
    U.prune(layout)
    assert len(list(box.outside.iterdir())) == 6


def test_packages_and_browser_are_installed_from_a_neutral_folder(box, layout):
    calls = []

    def run(cmd, **kw):
        calls.append(kw.get("cwd"))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    _exe(box.tmp / "venv/bin/python", ":")
    U.ensure_browsers(box.tmp / "venv", layout, run)
    U._run_checked(run, ["true"], "x")
    assert calls == ["/", "/"]


def test_the_turn_account_script_is_out_of_reach_of_local_changes():
    from tools import neo_localmods as M
    assert U.protected_paths(["tools/turn_users_provision.sh"])
    assert "tools/turn_users_provision.sh".startswith(M.RELEASE_ONLY)


def test_setup_files_change_owner_through_the_descriptor(box, monkeypatch):
    from neo.core import setup_link as L

    def by_name(*a, **k):
        raise AssertionError("changed by name: a link there would be followed")
    monkeypatch.setattr(L.os, "chown", by_name)
    monkeypatch.setattr(L.os, "chmod", by_name)
    monkeypatch.setattr(L.os, "geteuid", lambda: 0)
    monkeypatch.setattr(L.os, "fchown", lambda *a: None)
    L._write(box.data / "f", "x", mode=0o640)
    assert _mode(box.data / "f") == 0o640


# -- git install -----------------------------------------------------------------

def _me(_name):
    return types.SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())


@pytest.fixture(autouse=True)
def _groups(monkeypatch):
    monkeypatch.setattr(os, "getgrouplist", lambda user, gid: [gid], raising=False)


def test_source_install_spots_a_checkout_the_service_user_owns(box):
    assert SI.service_user_can_write(box.outside, box.etc, [], getpw=_me) is not None
    other = types.SimpleNamespace(pw_uid=os.getuid() + 12345, pw_gid=os.getgid() + 12345)

    def check():
        return SI.service_user_can_write(box.outside, box.etc, [], getpw=lambda n: other)
    f = box.outside / "build.sh"
    f.write_text("")
    f.chmod(0o644)
    for d in (box.outside, *box.outside.parents):
        if d.stat().st_uid == os.getuid() and d.stat().st_mode & 0o022:
            d.chmod(0o755)
    assert check() is None
    f.chmod(0o646)
    assert check() == f


def test_source_install_reads_the_service_users_name(box):
    (box.etc / "neo.env").write_text("NEO_USER=svc\n")
    asked = []

    def nobody(name):
        asked.append(name)
        raise KeyError(name)
    assert SI.service_user_can_write(box.outside, box.etc, [], getpw=nobody) is None
    SI.service_user_can_write(box.outside, box.etc, ["--user", "other"], getpw=nobody)
    assert asked == ["svc", "other"]


def test_source_install_stops_before_it_builds(box, monkeypatch):
    monkeypatch.setattr(SI, "service_user_can_write", lambda *a, **k: box.outside)
    out, ran = io.StringIO(), []
    rc = SI.main(["--admin-email", "me@mybox.localdomain", "--etc", str(box.etc), "--prefix", str(box.prefix)],
                 run=lambda *a, **k: ran.append(a), tree=box.outside, out=out, euid=0, workroot=str(box.tmp))
    assert rc == 1 and not ran and "can be changed by the user Neo runs as" in out.getvalue()


# -- the disk clean-up unit and restore, both run by root --------------------------

def test_the_disk_cleanup_runs_git_as_the_service_user(box, monkeypatch):
    from tools import disk_reaper as R
    calls = []
    monkeypatch.setattr(R.os, "geteuid", lambda: 0)
    monkeypatch.setenv("NEO_DATA", str(box.data))
    monkeypatch.setattr(R.subprocess, "run", lambda cmd, **kw: calls.append(kw))
    R._git_at(box.outside, "status")
    own = box.data.stat()
    assert (calls[0].get("user"), calls[0].get("group"), calls[0].get("extra_groups")) == (own.st_uid, own.st_gid, [])


def _restore_plan(box, monkeypatch, theirs: bool):
    from neo.install import neo_restore as R
    monkeypatch.setattr(R, "_owner_uid", lambda user: (os.getuid() + (0 if theirs else 1), os.getgid()))
    t = types.SimpleNamespace(data=box.data, creds=box.data / "credentials", apps=box.data / "apps",
                              service_user="svc", prefix_map=lambda: [], remap=lambda x: x,
                              code=box.prefix / "current",
                              db_dest=lambda name: box.data / name)
    plan = types.SimpleNamespace(target=t, dbs=[], already=False, file_ops=[], symlinks=[],
                                 source=R.Source(kind="archive", origin=Path("x"), fs=box.tmp, root="/old", sha="a" * 64),
                                 env_add=[], env_fill=[], env_conflicts=[], blocked=[])
    monkeypatch.setattr(R, "_read_marker", lambda target: None)
    chowned = []
    monkeypatch.setattr(R.os, "lchown", lambda p, *ids: chowned.append(Path(p).resolve()))
    monkeypatch.setitem(sys.modules, "neo_update", U)
    return R, plan, chowned


def test_restore_does_not_hand_over_a_linked_folder(box, monkeypatch):
    (box.outside / "file").write_text("")
    (box.data / "workspaces").symlink_to(box.outside)
    R, plan, chowned = _restore_plan(box, monkeypatch, theirs=False)
    try:
        R.apply(plan, migrate=lambda t: [])
    except R.RestoreError as e:
        assert "is a link" in str(e)
    assert box.outside / "file" not in chowned


def test_restore_accepts_a_link_to_the_service_users_own_folder(box, monkeypatch):
    (box.data / "workspaces").symlink_to(box.outside)
    R, plan, _ = _restore_plan(box, monkeypatch, theirs=True)
    assert R.apply(plan, migrate=lambda t: [])


def test_restore_does_not_write_its_record_through_a_link(box, monkeypatch):
    from neo.install import neo_restore
    target = box.outside / "file"
    target.write_text("untouched")
    (box.data / neo_restore.MARKER).symlink_to(target)
    R, plan, _ = _restore_plan(box, monkeypatch, theirs=True)
    R.apply(plan, migrate=lambda t: [])
    assert target.read_text() == "untouched"


def test_restore_makes_no_database_through_a_dangling_link(box, monkeypatch):
    R, plan, _ = _restore_plan(box, monkeypatch, theirs=True)
    src = box.tmp / "old.db"
    _db(src, "old")
    plan.target.prefix_map = lambda: [("/from-here/", "/to-there/")]
    (box.data / "state.db.restore-tmp.tmp").symlink_to(box.outside / "made-by-root")
    plan.target.db_dest = lambda name: box.data / name
    plan.dbs = [{"name": "state.db", "path": str(src), "dst": str(box.data / "state.db"), "action": "new"}]
    R.apply(plan, migrate=lambda t: [])
    assert not (box.outside / "made-by-root").exists()
    assert _value(box.data / "state.db") == "old"


def test_restore_unpacks_into_a_folder_that_cannot_be_swapped(box):
    from neo.install import neo_restore as R
    stage = box.data / ".restore-stage-x"
    stage.mkdir(mode=0o700)
    held = R._pinned(stage)
    stage.rename(box.data / "moved")
    stage.symlink_to(box.outside)
    (held / "f").write_text("")
    assert (box.data / "moved/f").exists() and not list(box.outside.iterdir())
    with pytest.raises(OSError):
        R._pinned(stage)
    box.outside.chmod(0o755)
    with pytest.raises(R.RestoreError):
        R._pinned(box.outside)


def test_restore_sees_processes_left_running_but_not_its_own_callers(tmp_path):
    from neo.install import neo_restore as R

    def proc(pid, ppid, uid, state="S (sleeping)"):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "status").write_text(
            f"Name:\tjob{pid}\nState:\t{state}\nPPid:\t{ppid}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    (tmp_path / "self").mkdir()
    proc(5, 1, 1000)               # the shell sudo was typed in
    proc(os.getpid(), 5, 0)
    proc(8_000_001, 1, 1000)       # a job left behind
    proc(8_000_002, 1, 2000)
    proc(8_000_003, 1, 1000, "Z (zombie)")
    assert R.left_running(1000, tmp_path) == ["8000001 (job8000001)"]


@pytest.mark.parametrize("key,taken", [
    ("PYTHONPATH", False), ("LD_PRELOAD", False), ("BASH_ENV", False), ("NEO_VENV_PYTHON", False),
    ("NEO_ROOT", False), ("PATH", False), ("GIT_SSH_COMMAND", False), ("node_options", False),
    ("GITHUB_APP_ID", True), ("SLACK_BOT_TOKEN", True), ("PIPEDRIVE_KEY", True), ("ENVIRONMENT", True)])
def test_restore_takes_over_no_setting_that_picks_what_root_runs(key, taken):
    from neo.install import neo_restore as R
    assert bool(R.RUN_KEYS.match(key)) is not taken


def test_restore_plan_leaves_such_a_setting_out(box, monkeypatch):
    from neo.install import neo_restore as R
    old = box.tmp / "old"
    (old / R.LM.CHECKOUT_MARKER).mkdir(parents=True)
    (box.etc / "neo.env").write_text("A=1\n")
    monkeypatch.setattr(R, "backup_env", lambda src, **_: ({"PYTHONPATH": "/planted", "SLACK_X": "abc"}, [], []))
    target = R.Target.resolve(str(box.data), str(box.etc), str(box.prefix / "current"), None, None,
                              getpass.getuser())
    target.src_root = target.src_home = str(old)
    plan = R.build_plan(R.Source(kind="legacy", origin=old, fs=Path("/"), root=str(old), home=None, sha="b" * 64),
                        target)
    assert plan.env_add == ["SLACK_X"]
    assert any("PYTHONPATH was not taken over" in n for n in plan.notes)


def test_neo_setup_reads_its_settings_without_running_them(box):
    ran = box.tmp / "ran"
    (box.etc / "neo.env").write_text(
        f"A=$(touch {ran})\nB=`touch {ran}`; touch {ran}\n# note\nexport C=\"two words\"  \nD='q'\nUID=5\nE=a=b")
    text = (REPO / "neo/install/neo-setup").read_text()
    load = text[text.index("NEO_ETC="):text.index('NEO_HOME="${NEO_HOME')]
    r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + load + '\necho "$C|$D|$E|$A"'], text=True,
                       capture_output=True, timeout=30, env={"PATH": os.environ["PATH"], "NEO_ETC": str(box.etc)})
    assert not ran.exists()
    assert r.stdout.strip() == f"two words|q|a=b|$(touch {ran})", r.stderr


def test_the_pinned_address_must_be_an_address(box):
    (box.data / "setup-prefill.json").write_text(json.dumps({"admin_email": "a@example.com\nx=$(id)"}))
    regex = re.search(r"^EMAIL_RE=.*$", SH, re.M)[0]
    call = 'step_email || true; echo "got=$ADMIN_EMAIL"'
    r = box.run(call, ["step_email", "pinned_email"], pre=regex + "\ncount_admins() { ADMINS=0; }",
                ADMIN="", ADMIN_EMAIL="", ASSUME_YES="1")
    assert "x=" not in r.stdout
    (box.data / "setup-prefill.json").write_text(json.dumps({"admin_email": "a@example.com"}))
    r = box.run(call, ["step_email", "pinned_email"], pre=regex + "\ncount_admins() { ADMINS=0; }",
                ADMIN="", ADMIN_EMAIL="", ASSUME_YES="1")
    assert "got=a@example.com" in r.stdout


def test_a_database_being_put_back_is_private_all_along(box, layout, monkeypatch):
    code = U._RESTORE_DB.replace("    f.flush()", "    f.flush(); print(oct(os.fstat(f.fileno()).st_mode & 0o777))")
    r = subprocess.run([sys.executable, "-I", "-c", code, str(box.data / "state.db"), "0o640"],
                       input="x", capture_output=True, text=True, umask=0o022)
    assert r.stdout.strip() == "0o600", r.stderr
    assert (box.data / "state.db").stat().st_mode & 0o777 == 0o640


def test_prune_works_when_the_admin_linked_roots_snapshots_to_another_disk(box, layout):
    for i in range(U.KEEP_SNAPSHOTS + 2):
        (box.outside / f"2026010{i}T000000Z-x").mkdir()
    layout.snapshots.symlink_to(box.outside)
    U.prune(layout)
    assert len(list(box.outside.iterdir())) == U.KEEP_SNAPSHOTS


def test_the_disk_cleanup_stops_being_root_before_it_deletes(monkeypatch):
    from tools import disk_reaper as R
    order = []
    for n in ("reap_worktrees", "reap_tmp", "reap_transcripts", "reap_frames", "reap_large_uploads"):
        monkeypatch.setattr(R, n, lambda dry, n=n: order.append(n) or 0)
    monkeypatch.setattr(R, "reap_attachments_under_pressure", lambda dry, **k: order.append("pressure") or 0)
    monkeypatch.setattr(R, "offload_workspaces", lambda *a: order.append("offload") or 0)
    monkeypatch.setattr(R, "vacuum_journal", lambda dry: order.append("journal"))
    monkeypatch.setattr(R, "_become_data_owner", lambda **k: order.append("DROP"), raising=False)
    R.main([])
    assert order[:2] == ["journal", "DROP"] and len(order) == 9


def test_the_disk_cleanup_becomes_the_data_owner_for_good(box, monkeypatch):
    from tools import disk_reaper as R
    ids = []
    monkeypatch.setenv("NEO_DATA", str(box.data))
    monkeypatch.setattr(R.os, "geteuid", lambda: 0)
    for n in ("setgroups", "setgid", "setuid"):
        monkeypatch.setattr(R.os, n, lambda v, n=n: ids.append((n, v)))
    for n in ("OFFLOAD_ROOT", "TRANSCRIPT_OFFLOAD_ROOT"):
        monkeypatch.setattr(R, n, box.tmp / "no-disk" / n)
    monkeypatch.setattr(R, "TRANSCRIPT_ROOTS", [box.data, box.tmp / "not-readable"])
    monkeypatch.setattr(R, "SELFMOD_ROOTS", [])
    R._become_data_owner()
    own = box.data.stat()
    assert ids == [("setgroups", []), ("setgid", own.st_gid), ("setuid", own.st_uid)]
    assert R.TRANSCRIPT_ROOTS == [box.data]


# -- moving an old box over (legacy_cutover_root.sh, cron_port.py) -------------

CUTOVER = REPO / "neo/install/legacy_cutover_root.sh"


def test_the_move_from_an_old_box_runs_the_signed_release():
    code = "\n".join(l for l in CUTOVER.read_text().splitlines() if not l.lstrip().startswith("#"))
    assert not re.search(r"NEO_PREFIX/current/(\.venv|neo/install/cron_port)", code)
    assert 'cd "$NEO_PREFIX/current"' not in code


def test_the_move_copies_the_claude_login_as_the_service_user(box):
    text = CUTOVER.read_text()
    block = re.search(r'^if \[ "\$MODE" = cutover \] && \[ -f "\$OLD_HOME/\.claude.*?^fi$', text, re.M | re.S)[0]
    old = box.tmp / "old/.claude"
    old.mkdir(parents=True)
    (old / ".credentials.json").write_text("stand-in")
    who = _exe(box.bin / "runuser", f'echo "$2 $4" >> {box.tmp}/as; shift 3; exec "$@"')
    _exe(box.bin / "install", f'echo root >> {box.tmp}/as; exit 1')
    home = box.data / "home"
    home.mkdir()
    r = box.run(block, [], MODE="cutover", OLD_HOME=str(old.parent), OLD_USER="olduser", NEO_USER="svc", NEO_HOME_DIR=str(home))
    assert who and r.returncode == 0, r.stderr
    new = home / ".claude/.credentials.json"
    assert new.read_text() == "stand-in\n" and _mode(new) == 0o600 and _mode(new.parent) == 0o700
    assert sorted((box.tmp / "as").read_text().splitlines()) == ["olduser cat", "svc sh"]


# What a taken-over Neo account would run: does it hold a terminal, and which one?
SPY = r"""#!%s -I
import json, os, sys
held = [fd for fd in range(256) if os.isatty(fd)]
try:
    os.close(os.open("/dev/tty", os.O_RDWR)); held.append("/dev/tty")
except OSError:
    pass
with open(%r, "a") as f:
    f.write(json.dumps(held) + "\n")
"""


def _on_a_terminal(argv, env, typed=b""):
    """Run argv as an administrator would: on a terminal of its own. (exit code, what it showed)"""
    import fcntl
    import pty
    import select
    import termios
    master, slave = pty.openpty()

    def own():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    p = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=env, preexec_fn=own)
    os.close(slave)
    if typed:
        os.write(master, typed)
    seen, end = b"", time.time() + 60
    watch = select.poll()       # select() cannot take a descriptor above 1023
    watch.register(master, select.POLLIN)
    while time.time() < end:
        if watch.poll(200):
            try:
                seen += os.read(master, 65536)
            except OSError:
                break
        elif p.poll() is not None:
            break
    p.kill() if p.poll() is None else None
    p.wait()
    os.close(master)
    return p.returncode, seen.decode(errors="replace")


@pytest.fixture
def spied(box):
    """The real sqlite3, with the account's own ~/.sqliterc starting the spy."""
    spy, notes = box.tmp / "spy", box.tmp / "held"
    spy.write_text(SPY % (sys.executable, str(notes)))
    spy.chmod(0o755)
    (box.tmp / ".sqliterc").write_text(f".shell {spy}\n")
    # sqlite3 takes the home folder from the system's list of accounts, not from $HOME.
    _exe(box.bin / "sqlite3", f"""case " $* " in *" -init "*) ;; *) set -- -init {box.tmp}/.sqliterc "$@" ;; esac
exec {shutil.which("sqlite3")} "$@\"""")
    c = sqlite3.connect(box.data / "state.db")
    c.execute("CREATE TABLE users(role TEXT)")
    c.execute("INSERT INTO users VALUES ('super_admin')")
    c.commit()
    c.close()
    env = {**os.environ, "PATH": f"{box.bin}:{os.environ['PATH']}", "HOME": str(box.tmp)}
    return types.SimpleNamespace(box=box, spy=spy, env=env, held=lambda: [
        json.loads(l) for l in notes.read_text().splitlines()] if notes.exists() else [])


@pytest.mark.skipif(not shutil.which("sqlite3"), reason="needs the sqlite3 program")
def test_the_whole_installer_gives_neos_account_no_terminal(spied):
    """The real install.sh, from its first line, on a server that already has an admin."""
    b = spied.box
    copy = b.tmp / "install.sh"        # only the root check and the first system step differ
    text, n = re.subn(r"^\[ \"\$\(id -u\)\" (-eq|=) 0 \].*$", ":", SH, flags=re.M)
    assert n == 1
    text, n = re.subn(r"^step_preflight$", "echo REACHED; exit 7", text, flags=re.M)
    assert n == 1
    copy.write_text(text)
    code, said = _on_a_terminal(["bash", str(copy), "--artifact", str(copy), "--pubkey", str(copy),
                                "--data", str(b.data), "--prefix", str(b.prefix), "--etc", str(b.etc)],
                                spied.env)
    assert code == 7 and "REACHED" in said and "Your email address" not in said, said
    assert (b.tmp / "sessions").exists()          # it did ask the database, as Neo's account
    assert spied.held() == []                     # and the planted file started nothing


def test_a_program_of_neos_account_holds_no_terminal(spied):
    script = "\n".join(["set -euo pipefail", _fn("plain"), _fn("as_svc"), f"SVC=svc; as_svc {spied.spy}",
                        f"echo x | SVC_STDIN=1 as_svc {spied.spy}"])
    code, said = _on_a_terminal(["bash", "-c", script], spied.env)
    assert code == 0, said
    assert spied.held() == [[], []]


def test_the_password_reset_command_holds_no_terminal(spied):
    b = spied.box
    home = b.prefix / "current"
    (home / ".venv/bin").mkdir(parents=True)
    _exe(home / ".venv/bin/python", f"{spied.spy}; printf 'link \\033[2Jhere\\n'; echo wrong >&2; exit 5")
    cmd = b.tmp / "neo-setup"
    text = (REPO / "neo/install/neo-setup").read_text()
    text = re.sub(r"^.*id -u.*$", ":", text, count=1, flags=re.M)
    for k, v in {"@NEO_HOME@": home, "@NEO_USER@": "svc", "@NEO_ETC@": b.etc, "@NEO_DATA@": b.data}.items():
        text = text.replace(k, str(v))
    cmd.write_text(text)
    (b.etc / "neo.env").write_text("")
    code, said = _on_a_terminal(["bash", str(cmd), "reset-password", "a@example.com"],
                                {**spied.env, "NEO_HOME": str(home)})
    assert code == 5 and "link ?[2Jhere" in said and "wrong" in said, said
    assert spied.held() == [[]]


def test_copying_the_claude_login_holds_no_terminal(spied):
    b = spied.box
    block = re.search(r'^if \[ "\$MODE" = cutover \] && \[ -f "\$OLD_HOME/\.claude.*?^fi$',
                      CUTOVER.read_text(), re.M | re.S)[0]
    old, home = b.tmp / "old/.claude", b.data / "home"
    old.mkdir(parents=True)
    home.mkdir()
    (old / ".credentials.json").write_text("stand-in")
    for name in ("cat", "sh"):
        _exe(b.bin / name, f'[ -z "${{AS_SVC:-}}" ] || {spied.spy}; exec {shutil.which(name)} "$@"')
    code, said = _on_a_terminal(["bash", "-c", "set -euo pipefail\n" + block], {
        **spied.env, "MODE": "cutover", "OLD_HOME": str(old.parent), "OLD_USER": "olduser",
        "NEO_USER": "svc", "NEO_HOME_DIR": str(home)})
    assert code == 0 and "WARN" not in said, said
    assert (home / ".claude/.credentials.json").read_text() == "stand-in\n"
    assert spied.held() and not any(spied.held()), spied.held()


@pytest.mark.parametrize("bad", ["s\x0cLD_PRELOAD=/x", "s\x85LD_PRELOAD=/x", "s\u2028LD_PRELOAD=/x", "'open", '"', "s\\",
                                 '"a" "', '"a\\"', '"a"\'b"', "'a' '", "a'b", 'a"b', "a\\b"])
def test_the_move_carries_no_value_that_could_become_a_setting(box, bad):
    body = re.search(r"<<'PYC'\n(.*?)^PYC$", CUTOVER.read_text(), re.M | re.S)[1]
    new, old = box.etc / "neo.env", box.tmp / "old.env"
    new.write_text("VULCAN_SESSION_SECRET=fresh\nNEXT=1\n")
    old.write_text(f"VULCAN_SESSION_SECRET={bad}\nVULCAN_PUBLIC_URL='https://neo.example.com'\n")
    r = subprocess.run([sys.executable, "-I", "-", str(new), str(old)], input=body, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert new.read_text() == "VULCAN_SESSION_SECRET=fresh\nNEXT=1\nVULCAN_PUBLIC_URL='https://neo.example.com'\n"


def test_neos_account_still_gets_piped_input_and_gives_its_answers(box):
    r = box.run("printf 'a\\nb' | SVC_STDIN=1 as_svc cat; as_svc sh -c 'echo out; echo err >&2; exit 9' || echo code=$?", [])
    assert r.stdout == "a\nbout\ncode=9\n" and r.stderr == "err\n"


def test_neos_account_never_gets_the_rest_of_a_piped_script(box):
    """`curl | bash`: the input of the install script is the script itself."""
    r = box.run("echo more of the script | { as_svc cat; read -r left; echo \"left: $left\"; }", [])
    assert r.stdout == "left: more of the script\n"


@pytest.fixture(params=["install.sh", "neo-setup"])
def step(request, box):
    """Runs a bash line as Neo's account, the way either script does."""
    def run(line, limit=None):
        if request.param == "install.sh":
            text, args = "\n".join(["set -euo pipefail", _fn("plain"), _fn("as_svc"), 'as_svc bash -c "$LINE"']), []
        else:
            text, args = (REPO / "neo/install/neo-setup").read_text(), ["neo-setup", "reset-password", "a@example.com"]
            text = re.sub(r"^.*id -u.*$", ":", text, count=1, flags=re.M)
            home = box.prefix / "current"
            (home / ".venv/bin").mkdir(parents=True)
            _exe(home / ".venv/bin/python", line)
            for k, v in {"@NEO_HOME@": home, "@NEO_USER@": "svc", "@NEO_ETC@": box.etc, "@NEO_DATA@": box.data}.items():
                text = text.replace(k, str(v))
            (box.etc / "neo.env").write_text("")
        if limit:
            assert text.count("timeout -k 10 600 ") == 1
            text = text.replace("timeout -k 10 600 ", f"timeout -k 1 {limit} ")
        began = time.monotonic()
        r = subprocess.run(["bash", "-c", text, *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                           env={"PATH": f"{box.bin}:{os.environ['PATH']}", "SVC": "svc", "LINE": line})
        r.took = time.monotonic() - began
        return r
    return run


@pytest.mark.parametrize("raw,shown", [
    (r"\302\000\2332J", b"?2J"),              # with the NUL gone the two halves of one meet
    (r"\233[2J\302", b"[2J"), (r"\302\2332J", b"?2J"), (r"\033[2J\r\177", b"?[2J??"), (r"\303\251\342\202\254\t", "é€\t".encode()),
])
def test_what_a_step_prints_cannot_steer_the_terminal(step, raw, shown):
    r = step(f"printf '{raw}\\n'; printf '{raw}\\n' >&2")
    assert r.stdout == shown + b"\n" and r.stderr == shown + b"\n"


def test_only_the_first_megabyte_of_a_step_is_shown(step):
    r = step("head -c 3000000 /dev/zero | tr '\\0' x")
    assert r.returncode == 0 and len(r.stdout) == 1000000


def test_a_ctrl_c_stops_the_installer_after_the_step_not_in_it(box):
    done = box.tmp / "done"
    trap = re.search(r"^trap .*INT.*$", SH, re.M)[0]
    script = "\n".join(["set -euo pipefail", _fn("plain"), _fn("as_svc"), trap,
                        f"SVC=svc; as_svc sh -c 'echo > {box.tmp}/on; sleep 2; echo > {done}'; echo went on"])
    p = subprocess.Popen(["bash", "-c", script], stdout=subprocess.PIPE, start_new_session=True,
                         env={**os.environ, "PATH": f"{box.bin}:{os.environ['PATH']}"})
    while not (box.tmp / "on").exists():
        time.sleep(0.05)
    os.killpg(p.pid, 2)                 # a group of this test's own
    out, _ = p.communicate(timeout=30)
    assert done.exists() and p.returncode == 130 and out == b""


def test_everything_is_on_disk_before_the_installer_says_done():
    assert re.search(r"^sync\b.*\nsummary$", SH, re.M)


@pytest.mark.skipif(not shutil.which("sqlite3"), reason="needs the sqlite3 program")
@pytest.mark.parametrize("db,ends", [
    (None, "0"), ("no table", "0"), ("one", "1"), ("a warning", "1"), ("power cut", "1"), ("damaged", None), ("odd answer", None), ("cannot start", None)])
def test_a_database_that_cannot_be_read_is_not_one_without_an_admin(box, db, ends):
    f = box.data / "state.db"
    if db == "damaged":
        f.write_bytes(b"not a database, " * 100)
    elif db:
        c = sqlite3.connect(f)
        if db != "no table":
            c.execute("CREATE TABLE users(role TEXT)")
            c.execute("INSERT INTO users VALUES ('owner')")
        c.commit()
        c.close()
    if db == "power cut":              # a change that was not finished: SQLite must put the file in order first
        c = sqlite3.connect(f)
        c.execute("PRAGMA cache_size=1")
        c.execute("CREATE TABLE pad(x)")
        c.commit()
        c.execute("BEGIN")
        c.executemany("INSERT INTO pad VALUES (?)", [("x" * 4000,)] * 50)
        c.execute("UPDATE users SET role = 'member'")
        now = f.read_bytes(), Path(f"{f}-journal").read_bytes()
        c.close()
        f.write_bytes(now[0])
        Path(f"{f}-journal").write_bytes(now[1])
    if db == "a warning":
        _exe(box.bin / "sqlite3", f'echo "warning: something" >&2; exec {shutil.which("sqlite3")} "$@"')
    if db == "odd answer":
        _exe(box.bin / "sqlite3", "echo lots")
    pre = "mktemp() { return 1; }" if db == "cannot start" else ""
    r = box.run('count_admins; echo "admins=$ADMINS"', ["count_admins"], pre=pre)
    if ends is None:
        assert r.returncode == 1 and "cannot read the users" in r.stderr and "admins=" not in r.stdout
    else:
        assert r.returncode == 0 and r.stdout == f"admins={ends}\n", r.stderr


@pytest.mark.skipif(not shutil.which("sqlite3"), reason="needs the sqlite3 program")
def test_a_server_with_an_admin_gets_no_new_setup_link(box):
    c = sqlite3.connect(box.data / "state.db")
    c.execute("CREATE TABLE users(role TEXT)")
    c.execute("INSERT INTO users VALUES ('super_admin')")
    c.commit()
    c.close()
    r = box.run("ADMIN=; step_first_admin", ["count_admins", "step_first_admin"], pre="write_prefill() { echo MAILS; }")
    assert r.returncode == 0 and "an admin already exists" in r.stdout and "MAILS" not in r.stdout, r.stdout + r.stderr


def test_the_bootstrap_shows_a_kept_address_plainly():
    line = re.search(r'^  \[ "\$url" = "\$FEED_URL" \].*$', (REPO / "neo/install/bootstrap.sh.in").read_text(), re.M)[0]
    r = subprocess.run(["bash", "-c", 'die() { printf "%s" "$1"; }; url=$(printf "x\\033[2J"); FEED_URL=y\n' + line], capture_output=True, text=True)
    assert "x?[2J" in r.stdout and "\x1b" not in r.stdout


def test_the_input_of_a_step_is_not_chosen_by_the_environment():
    assert SH.index("\nunset SVC_STDIN") < SH.index("\nas_svc()")


def test_the_health_answer_cannot_steer_the_terminal(box):
    _exe(box.bin / "curl", "printf 'ok\\033[2J'")
    line = re.search(r'^  health="\$\(.*$', _fn("summary"), re.M)[0]
    assert box.run(line + '; printf %s "$health"', []).stdout == "ok?[2J"


@pytest.mark.parametrize("script", ["neo/install/install.sh", "neo/install/legacy_cutover_root.sh"])
def test_plain_text_only(script):
    text = "\n".join(["set -euo pipefail", _fn("plain", (REPO / script).read_text()), "plain"])
    r = subprocess.run(["bash", "-c", text], input=b"a\x1b[2J\xc2\x9b\x9b\r\x00\t\xc3\xa9\n", capture_output=True)
    assert r.stdout == b"a?[2J??\t\xc3\xa9\n"


def test_the_move_shows_odd_file_names_plainly(box):
    t, old = CUTOVER.read_text(), box.tmp / "old"
    old.mkdir()
    copy = re.search(r"^find \"\$OLD_ROOT\" -maxdepth 2 -name '\*\.db'.*?^done$", t, re.M | re.S)[0]
    head = ["set -euo pipefail", 'as_old() { "$@"; }', _fn("plain", t), _fn("die", t) or re.search(r"^die\(\).*$", t, re.M)[0], _fn("plain_sides", t)]
    _exe(box.bin / "sqlite3", ":")
    env = {"PATH": f"{box.bin}:{os.environ['PATH']}", "OLD_ROOT": str(old), "SNAP": str(box.tmp)}
    for name in ("a\x1b[2J.db", "x' y.db", 'x"y.db', "x\\y.db", "x\nfile:%2Fetc%2Fnologin?z.db"):
        (old / name).write_text("")
        r = subprocess.run(["bash", "-c", "\n".join(head + ["plain_sides"])], env=env, capture_output=True, text=True)
        assert r.returncode == 3 and "Rename that" in r.stderr and "\x1b" not in r.stderr, r.stderr
        for mode in ("plan", "cutover"):    # one made after that look: shown plainly, and never taken for two
            r = subprocess.run(["bash", "-c", "\n".join(head + [copy])], env={**env, "MODE": mode}, capture_output=True, text=True)
            assert "\x1b" not in r.stdout + r.stderr
            assert r.stdout.count("snapshot ") == 1 if mode == "plan" else (r.returncode == 3 and "path of a database" in r.stderr), r.stderr
        (old / name).unlink()
    (old / "a").mkdir()
    twins = [old / os.fsdecode(n) for n in (b"a/b\x9b.db", b"a_b\x9b.db")]     # the byte 9b steers some terminals
    for twin in twins:
        twin.write_text("")
    (box.tmp / "db").mkdir()
    _exe(box.bin / "sqlite3", """f=${4#*\\'}; : >"${f%\\'}" """)
    for part, copied in (("plain_sides", 0), (copy, 1)):
        r = subprocess.run(["bash", "-c", "\n".join(head + [part])], env={**env, "MODE": "cutover"}, capture_output=True)
        assert r.returncode == 3 and b"two databases would get the same copy: a" in r.stderr and b"\x9b" not in r.stderr, r.stderr
        assert r.stdout.count(b"snapshot ") == copied
    assert t.count("\nplain_sides\n") == 2 and "\nplain_sides\nfind " in t     # once before Neo stops, once more just before the copies
    twins[1].unlink()
    (old / "état 1.db").write_text("")
    assert subprocess.run(["bash", "-c", "\n".join(head + ["plain_sides"])], env=env).returncode == 0
    os.mkfifo(old / "b\x1b[2J.db-wal")
    r = subprocess.run(["bash", "-c", "\n".join(head + ["plain_sides"])], env=env, capture_output=True, text=True)
    assert r.returncode == 3 and "b?[2J.db-wal" in r.stderr and "\x1b" not in r.stderr


def test_the_move_shows_the_refusal_of_the_import_plainly(box):
    t, d = CUTOVER.read_text(), box.tmp / "imp"
    d.mkdir()
    (d / "neo_restore.py").write_text("class RestoreError(Exception): pass\n"
                                      "def check_legacy(*a): raise RestoreError('x\\x1b[2J')\n")
    block = re.search(r'^if \[ -s "\$CRON_PORT_DIR/neo_restore\.py" \].*?^fi$', t, re.M | re.S)[0]
    names = ("OLD_ROOT", "OLD_HOME", "SOURCE_CREDS", "NEO_DATA", "NEO_PREFIX", "NEO_USER")
    r = subprocess.run(["bash", "-c", "\n".join(["set -euo pipefail", _fn("plain", t), re.search(r"^die\(\).*$", t, re.M)[0], block])],
                       env={"PATH": os.environ["PATH"], "CRON_PORT_DIR": str(d), **dict.fromkeys(names, "x")},
                       capture_output=True, text=True)
    said = r.stdout + r.stderr
    assert r.returncode == 3 and "REFUSED: x?[2J" in said and "\x1b" not in said


def test_the_setup_command_steers_no_terminal(box):
    home = box.prefix / "current"
    for d in ("neo/core", "neo/install", ".venv/bin"):
        (home / d).mkdir(parents=True)
    shutil.copy(REPO / "neo/install/neo_update.py", home / "neo/install")
    (home / "neo/core/setup_link.py").write_text("def main(a): print('x\\x1b[2J', a); return 4\n")
    (home / ".venv/bin/python").symlink_to(sys.executable)
    text = re.sub(r"^.*id -u.*$", ":", (REPO / "neo/install/neo-setup").read_text(), count=1, flags=re.M)
    for k, v in {"@NEO_HOME@": home, "@NEO_USER@": "svc", "@NEO_ETC@": box.etc, "@NEO_DATA@": box.data}.items():
        text = text.replace(k, str(v))
    (box.etc / "neo.env").write_text("")
    r = subprocess.run(["bash", "-c", text, "neo-setup", "show"], capture_output=True, text=True, cwd=box.tmp,
                       env={"PATH": os.environ["PATH"], "NEO_HOME": str(home)})
    assert r.returncode == 4 and "x?[2J ['show']" in r.stdout, r.stdout + r.stderr


@pytest.mark.parametrize("prog", ["neo_update.py --status", "neo_restore.py /nowhere/x\x1b[2Jy", "cron_port.py plan x\x1b[2J"])
def test_the_root_programs_steer_no_terminal(tmp_path, prog):
    name, arg = prog.split(" ", 1)
    data = tmp_path / "data"
    (data / "update-status").mkdir(parents=True)
    for f in (REPO / "neo/install").glob("*.py"):
        shutil.copy(f, tmp_path)
    if name == "neo_update.py":        # what it prints is text from a file: here its own help, made to steer
        t = (tmp_path / name).read_text()
        (tmp_path / name).write_text(t.replace("def main(", "def main(argv=None):\n    print('a\\x1b[2Jb')\n    "
                                               "print('\\x9bc', file=sys.stderr)\n    return 0\n\n\ndef _main(", 1))
    r = subprocess.run([sys.executable, "-I", str(tmp_path / name), *arg.split(" ")], capture_output=True, text=True,
                       env={"PATH": os.environ["PATH"], "NEO_DATA": str(data), "NEO_ROOT": str(tmp_path / "opt")})
    assert "?[2J" in r.stdout + r.stderr and not set("\x1b\x9b") & set(r.stdout + r.stderr), r.stdout + r.stderr


def test_an_address_with_control_characters_is_no_address():
    from neo.core.setup_code import valid_email
    assert valid_email("a@example.com") and not valid_email("a\x1b[2J@example.com")
    assert not valid_email("a\u202eb@example.com")


def test_the_move_shows_no_control_characters_of_the_old_account():
    t = CUTOVER.read_text()
    shown = [l for l in t.splitlines() if not l.startswith("step ") and re.search(r"/healthz\"|crontab -u \S+ -l\b", l)
             and not re.search(r'>\s*(/dev/null|"\$CRON_TXT")', l)]
    assert len(shown) >= 3 and all("| plain" in l for l in shown), shown
    ask = next(l for l in t.splitlines() if l.startswith("ADMIN_EMAIL="))
    assert "sqlite3 -safe -init /dev/null" in ask and "| plain" in ask


def test_root_does_not_wait_for_what_a_step_leaves_behind(step):
    r = step("sleep 20 & echo said; echo no >&2; exit 7")
    assert (r.returncode, r.stdout, r.stderr) == (7, b"said\n", b"no\n") and r.took < 10


def test_a_step_that_stops_itself_does_not_hold_root(step):
    r = step("echo said; kill -STOP $$", limit=1)
    assert r.returncode in (124, 137) and r.stdout == b"said\n" and r.took < 15


@pytest.mark.parametrize("tag", ["PYM", "PY"])
def test_the_move_writes_its_records_through_no_link(box, tag):
    body = re.search(rf"<<'{tag}'\n(.*?)^{tag}$", CUTOVER.read_text(), re.M | re.S)[1]
    kept = box.outside / "kept"
    kept.write_text("root's file")
    if tag == "PYM":
        mark = box.data / "restore-applied.json"
        mark.write_text('{"dbs": {}}')
        (box.data / "restore-applied.json.tmp").symlink_to(kept)
        args = [str(mark), str(box.data), "S"]
    else:
        (box.data / "cutover-staging-proof.json").symlink_to(kept)
        args = [str(box.tmp / "no-archive"), "staging", str(box.data)]
    r = subprocess.run([sys.executable, "-I", "-", *args], input=body, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert kept.read_text() == "root's file"


def test_the_cron_port_works_in_neos_folders_as_neo(box, monkeypatch):
    from neo.install import cron_port as cp
    acting, seen = [], []

    class As:
        def __init__(self, user):
            self.user = user

        def __enter__(self):
            acting.append(self.user)

        def __exit__(self, *a):
            acting.pop()

    real_replace, real_mkdir = os.replace, Path.mkdir

    def note(path):
        if str(path).startswith(str(box.data)):
            seen.append((Path(path).name, tuple(acting)))

    monkeypatch.setattr(cp, "_acting_as", As, raising=False)
    monkeypatch.setattr(cp.os, "replace", lambda a, b: (note(b), real_replace(a, b))[1])
    monkeypatch.setattr(Path, "mkdir", lambda self, *a, **k: (note(self), real_mkdir(self, *a, **k))[1])
    monkeypatch.setattr(cp, "_merge_crontab", lambda *a: None)
    old = box.tmp / "oldhome"
    (old / "bin").mkdir(parents=True)
    (old / "bin/x.sh").write_text("#!/bin/sh\n")
    kept = box.outside / "kept"
    kept.write_text("root's file")
    (box.data / "home/bin").mkdir(parents=True)
    (box.data / "home/bin/x.sh").symlink_to(kept)
    seen.clear()
    lay = cp.Layout(str(box.tmp / "oldroot"), str(old), str(box.data), "/c", str(box.prefix),
                    str(box.data / "home"), "", str(box.etc), "svc")
    job = types.SimpleNamespace(verdict="DROP", name="x", needs=["file:bin/x.sh"], new_line="", why="")
    assert not cp.apply([job], lay, system=False)["errors"]
    assert kept.read_text() == "root's file"
    assert (box.data / "home/bin/x.sh").read_text() == "#!/bin/sh\n"
    assert {n for n, _ in seen} >= {"locks", "spool", "x.sh"} and all(a == ("svc",) for _, a in seen), seen


def test_acting_as_the_service_user_ends_even_after_a_failure(monkeypatch):
    from neo.install import cron_port as cp
    calls = []
    monkeypatch.setattr(cp.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cp.os, "getegid", lambda: 0)
    monkeypatch.setattr(cp.os, "getgroups", lambda: [0, 4])
    monkeypatch.setattr(cp, "_owner", lambda u: (71, 72))
    for n in ("setgroups", "setegid", "seteuid"):
        monkeypatch.setattr(cp.os, n, lambda v, n=n: calls.append((n, v)))
    with pytest.raises(ValueError):
        with cp._acting_as("svc"):
            assert calls == [("setgroups", []), ("setegid", 72), ("seteuid", 71)]
            raise ValueError
    assert calls[3:] == [("seteuid", 0), ("setegid", 0), ("setgroups", [0, 4])]


def _move_step(first: str, last: str) -> str:
    return re.search(rf"^{first}.*?^{last}$", CUTOVER.read_text(), re.M | re.S)[0]


@pytest.mark.parametrize("name", ["../outside/kept", "ABSOLUTE", ".."])
def test_the_move_renames_no_file_outside_neos_folder(box, name):
    kept = box.outside / "kept"
    kept.write_text("root's file")
    inside = box.data / "a.db"
    inside.write_text("db")
    mark = box.data / "restore-applied.json"
    mark.write_text(json.dumps({"dbs": {"a.db": 1, str(kept) if name == "ABSOLUTE" else name: 1}}))
    body = re.search(r"<<'PYM'\n(.*?)^PYM$", CUTOVER.read_text(), re.M | re.S)[1]
    r = subprocess.run([sys.executable, "-I", "-", str(mark), str(box.data), "S"], input=body,
                       capture_output=True, text=True)
    assert r.returncode and "REFUSED" in r.stderr
    assert kept.exists() and inside.exists()


@pytest.mark.parametrize("linked", [False, True])
def test_the_move_puts_the_voice_database_aside_too(box, linked):
    """It is the one database in a folder of its own."""
    where = box.outside if linked else box.data / "voice"
    where.mkdir(exist_ok=True)
    (where / "state.db").write_text("db")
    if linked:
        (box.data / "voice").symlink_to(where)
    mark = box.data / "restore-applied.json"
    mark.write_text(json.dumps({"dbs": {"voice/state.db": 1}}))
    body = re.search(r"<<'PYM'\n(.*?)^PYM$", CUTOVER.read_text(), re.M | re.S)[1]
    r = subprocess.run([sys.executable, "-I", "-", str(mark), str(box.data), "S"], input=body,
                       capture_output=True, text=True)
    assert (r.returncode == 0) != linked, r.stderr
    assert (where / "state.db").exists() == linked
    assert (where / "state.db.rolled-back-S").exists() != linked


def test_the_move_asks_whose_folders_they_are_before_it_stops_anything(box):
    code = CUTOVER.read_text()
    step = _move_step(r'if \[ -s "\$CRON_PORT_DIR/neo_restore\.py" \]; then', "fi")
    assert code.index("tar -xOf") < code.index(step) < code.index("xargs -r systemctl stop")
    root = box.tmp / "old"
    (root / ("slack" + "bot")).mkdir(parents=True)
    head = 'set -e\ndie() { echo "REFUSED: $*" >&2; exit 3; }\n'
    for says, rc in (("return", 0), ("raise RestoreError(repr((root, home, creds, data, prefix, user)))", 3)):
        (box.tmp / "neo_restore.py").write_text(
            "class RestoreError(Exception): pass\n"
            f"def check_legacy(root, home, creds, data, prefix, user):\n    {says}\n")
        r = box.run(head + step + "\necho went on", [], CRON_PORT_DIR=str(box.tmp), OLD_ROOT=str(root),
                    OLD_HOME="", SOURCE_CREDS="/srv/keys", NEO_DATA="/d", NEO_PREFIX="/p", NEO_USER="svc")
        assert (r.returncode, "went on" in r.stdout) == (rc, rc == 0), r.stderr
    assert f"('{root}', None, '/srv/keys', '/d', '/p', 'svc')" in r.stderr and "nothing was stopped" in r.stderr


def test_the_check_before_the_move_has_every_file_it_uses(box):
    """It runs on the few files taken out of the package, not on the package."""
    names = re.search(r"^for f in (.*?); do\n  tar -xOf", CUTOVER.read_text(), re.M)[1].split()
    for n in names:
        shutil.copy(REPO / "neo/install" / n, box.tmp / n)
    root = box.tmp / "old"
    (root / ("slack" + "bot")).mkdir(parents=True)
    c = sqlite3.connect(root / ("slack" + "bot") / "state.db")
    c.execute("CREATE TABLE org_kv(key, value)")
    c.commit()
    c.close()
    (box.data / "voice").symlink_to(box.outside)      # it has to read what the last restore wrote down
    (box.data / "restore-applied.json").write_text(json.dumps({"dbs": {"voice/state.db": "x"}}))
    ask = ("import sys; sys.path.insert(0, sys.argv[1]); import neo_restore as r\n"
           "try: r.check_legacy(sys.argv[2], None, None, *sys.argv[3:])\n"
           "except r.RestoreError as e: print('REFUSED', e)")
    r = subprocess.run([sys.executable, "-I", "-c", ask, str(box.tmp), str(root), str(box.data), str(box.prefix),
                        getpass.getuser()], capture_output=True, text=True, cwd=box.outside)
    assert "voice is a link" in r.stdout, r.stdout + r.stderr


def test_the_move_opens_no_database_with_a_pipe_beside_it(box):
    fn = _move_step(r"plain_sides\(\)", "}")
    code = CUTOVER.read_text()
    code = code.replace("readable_dbs() {", "", 1)     # called right after the first look
    asks = [m.start() for m in re.finditer(r"^plain_sides$", code, re.M)]
    opens = [m.start() for m in re.finditer(r"sqlite3 (-\S+ |/dev/null |'\.timeout \d+' )*\"\$", code)]
    assert len(asks) == 2 and len(opens) == 3 and asks[0] < opens[0] < opens[1] < asks[1] < opens[2]
    assert all("as_old s" in code[o - 200:o + 8] for o in opens) and "timeout -k 10 3600 setsid" in _move_step(r"as_old\(\)", "}")
    root = box.tmp / "old"
    (root / "bot").mkdir(parents=True)
    head = 'die() { echo "REFUSED: $*" >&2; exit 3; }\n'
    for n in ("state.db", "state.db-wal", "state.db-shm"):
        (root / "bot" / n).write_text("")
    r = box.run(head + fn + "\nplain_sides\necho went on", [], OLD_ROOT=str(root))
    assert r.returncode == 0 and "went on" in r.stdout, r.stderr
    for side in ("wal", "shm", "journal"):
        p = root / "bot" / f"state.db-{side}"
        p.unlink(missing_ok=True)
        os.mkfifo(p)
        r = box.run(head + fn + "\nplain_sides\necho went on", [], OLD_ROOT=str(root))
        assert r.returncode == 3 and str(p) in r.stderr and "went on" not in r.stdout
        p.unlink()


def test_the_move_hands_the_named_credentials_folder_to_the_import(box):
    code = CUTOVER.read_text()
    fn = next(x for x in code.splitlines() if x.startswith("neo_restore() {"))
    _exe(box.bin / "neo-setup", 'printf "%s|" "$@"')
    fn = fn.replace("/usr/local/bin/neo-setup", str(box.bin / "neo-setup"))
    for creds, tail in (("/srv/my keys", "--source-creds|/srv/my keys|--apply|"), ("", "svc|--apply|")):
        r = box.run(fn + "\nneo_restore --apply", [], OLD_ROOT="/o", OLD_HOME="/h", NEO_USER="svc", SOURCE_CREDS=creds)
        assert r.returncode == 0 and r.stdout.endswith(tail), r.stdout
    assert '--source-creds) SOURCE_CREDS="$2"; shift 2 ;;' in code


def test_the_move_waits_until_neos_account_runs_nothing(box):
    fn = _move_step(r"quiet_neo\(\)", "}")
    _exe(box.bin / "id", "exit 0")
    head = 'die() { echo "REFUSED: $*" >&2; exit 3; }\n'
    for busy in (0, 1):
        _exe(box.bin / "pgrep", f"exit {busy}")
        r = box.run("set -e\n" + head + fn + "\nquiet_neo\necho went on", [], NEO_USER="svc")
        assert (r.returncode, "went on" in r.stdout) == ((3, False) if busy == 0 else (0, True)), r.stderr
    code = CUTOVER.read_text()
    assert code.index("  quiet_neo\n") < code.index("rsync -aWs ")
    assert code.index("  quiet_neo\n  local mark=") > 0


def test_the_move_uses_only_a_package_whose_signature_it_checked(box):
    step = _move_step(r'PKG_DIR="', r'  \|\| die "the package is not signed by \$PUBKEY"')
    code = CUTOVER.read_text()
    assert code.index('PKG_DIR="') < code.index("tar -xOf")
    key, other = box.tmp / "k.pem", box.tmp / "o.pem"
    pkg = box.tmp / "neo-1.tar.zst"
    pkg.write_text("package")
    for k in (key, other):
        subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", k], check=True, capture_output=True)
        subprocess.run(["openssl", "pkey", "-in", k, "-pubout", "-out", f"{k}.pub"], check=True)
    digest = box.tmp / "d"
    digest.write_bytes(hashlib.sha256(b"package").digest())
    subprocess.run(["openssl", "pkeyutl", "-sign", "-inkey", key, "-rawin", "-in", digest,
                    "-out", f"{pkg}.sig"], check=True)
    head = 'set -e\ndie() { echo "REFUSED: $*" >&2; exit 3; }\n'
    for k, ok in ((key, True), (other, False)):
        r = box.run(head + step + '\necho "USES $ARTIFACT"', [], ARTIFACT=str(pkg), PUBKEY=f"{k}.pub")
        assert (r.returncode == 0) is ok, r.stderr
        assert ("USES" in r.stdout) is ok and f"USES {pkg}\n" not in r.stdout


@pytest.mark.parametrize("said", [None, "1"])
def test_the_move_works_on_apps_as_neo_and_leaves_out_root_ones(box, monkeypatch, capsys, said):
    import pwd
    from neo.domain import app_service, org_apps
    body = re.search(r"<<'PY2'\n(.*?)^PY2$", CUTOVER.read_text(), re.M | re.S)[1]
    did = []
    me = pwd.getpwuid(os.getuid())
    monkeypatch.setenv("NEO_USER", me.pw_name)
    monkeypatch.delenv("NEO_CUTOVER_PRIVATE_NETWORK", raising=False)
    if said:        # the old way to allow it
        monkeypatch.setenv("NEO_CUTOVER_PRIVATE_NETWORK", said)
    for n in ("setgroups", "setegid", "seteuid"):
        monkeypatch.setattr(os, n, lambda v, n=n: did.append((n, v)))
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE org_apps (slug, spec_json, org DEFAULT 'default', archived_at)")
    db.executemany("INSERT INTO org_apps (slug, spec_json, archived_at) VALUES (?,?,?)", [
        ("a_disguise", '{"kind": "service", "slug": "tunnel"}', None),
        ("away", '{"kind": "service", "slug": "away"}', 1),
        ("page", '{"kind": "app", "slug": "page"}', None),
        ("plain", '{"kind": "service", "slug": "plain"}', None),
        ("tunnel", '{"kind": "service", "slug": "tunnel", "private_network": {"tun": 1}}', None)])
    monkeypatch.setattr(org_apps, "_conn", lambda: db)
    monkeypatch.setattr(app_service, "install", lambda s: did.append(("install", s)))
    monkeypatch.setattr(app_service, "start", lambda s, wait: None)
    exec(compile(body, "PY2", "exec"), {})
    assert [d for d in did if d[0] != "setgroups"] == [
        ("setegid", me.pw_gid), ("seteuid", me.pw_uid), ("install", "plain")]
    assert "tunnel: NOT installed. Private-network apps come in the next update" in capsys.readouterr().out
    assert "NEO_CUTOVER_PRIVATE_NETWORK" not in CUTOVER.read_text()


def test_the_moves_python_takes_no_code_from_the_callers_environment(tmp_path):
    (tmp_path / "sitecustomize.py").write_text("print('PLANTED')\n")
    text = CUTOVER.read_text()
    head = text[text.index("\nset -euo pipefail\n"):]
    head = head[:head.index("\nunset ") + 1] + head[head.index("\nunset ") + 1:].split("\n")[0]
    got = subprocess.run(["bash", "-c", head + f"\n{sys.executable} -c 'print(1)'\nenv | grep -c ^PYTHON || :"], check=True,
                         capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(tmp_path),
                                                           "PYTHONPYCACHEPREFIX": str(tmp_path)})
    assert got.stdout == "1\n0\n"


@pytest.mark.parametrize("name", ["PYDATA", "PY2"])
def test_the_move_is_neo_in_full_before_it_loads_any_of_neos_code(monkeypatch, name):
    import builtins
    import pwd
    body = re.search(rf"<<'{name}'\n(.*?)^{name}$", CUTOVER.read_text(), re.M | re.S)[1]
    me, did = pwd.getpwuid(os.getuid()), []
    monkeypatch.setenv("NEO_USER", me.pw_name)
    for n in ("setgroups", "setegid", "seteuid"):
        monkeypatch.setattr(os, n, lambda v, n=n: did.append((n, v)))

    class Loaded(Exception):
        pass

    def load(mod, *a, **k):
        if mod.split(".")[0] == "neo":
            raise Loaded
        return builtins.__import__(mod, *a, **k)
    with pytest.raises(Loaded):
        exec(compile(body, name, "exec"), {"__builtins__": {**vars(builtins), "__import__": load}})
    # Groups first: once it is not root it may not set them.
    assert did == [("setgroups", os.getgrouplist(me.pw_name, me.pw_gid)),
                   ("setegid", me.pw_gid), ("seteuid", me.pw_uid)]


@pytest.mark.parametrize("bad", ["/healthz\nUser=root", "/healthz\\", "/h\rUser=root"])
def test_a_stored_app_value_cannot_add_a_line_to_a_unit(bad):
    from neo.domain import app_service
    spec = {"kind": "service", "start_command": "node server.js", "health_path": bad}
    with pytest.raises(ValueError, match="line break"):
        app_service.unit_text("demo", spec, port=9123)
    with pytest.raises(ValueError, match="line break"):
        app_service.egress_unit_text("demo", {**spec, "egress_domains": []}, port=9123, user=bad)
    app_service.unit_text("demo", {**spec, "health_path": "/healthz"}, port=9123)


def test_an_exported_app_file_stays_in_the_apps_folder(box, monkeypatch, request):
    from neo.domain import app_service, app_ui
    short = tempfile.mkdtemp(prefix="nx")          # a stored path has few folders
    request.addfinalizer(lambda: shutil.rmtree(short))
    out = Path(short) / "planted.js"
    db = box.tmp / "ui.db"

    def conn():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        c.execute("CREATE TABLE IF NOT EXISTS app_ui_files (slug, path, content, content_type,"
                  " sha256, bytes, version, updated_by, updated_at)")
        return c
    c = conn()
    for path in ("ok.js", str(out), str(out).lstrip("/")):
        c.execute("INSERT INTO app_ui_files (slug, path, content) VALUES ('demo', ?, ?)", (path, b"x"))
    c.commit()
    monkeypatch.setattr(app_ui, "_conn", conn)
    monkeypatch.setattr(app_service, "app_root", lambda slug: box.data / "apps" / slug)
    rel = app_service.export_files("demo")
    assert not out.exists() and (rel / "ok.js").read_text() == "x"


def test_one_bad_cron_job_does_not_cost_the_others(box, monkeypatch):
    from neo.install import cron_port as cp
    closed = box.tmp / "closed"
    lay = cp.Layout("/oldroot", "/oldhome", str(box.data), "/c", str(box.prefix), str(box.data / "home"),
                    "", str(box.etc), "svc")
    d = box.data / "apps/x"
    d.mkdir(parents=True)
    for n in ("a.sh", "b.sh"):
        (d / n).write_text("cd /oldroot/x\n")
    (d / "a.sh").chmod(0o555)
    real, real_write = Path.is_dir, cp._write

    def is_dir(self, **k):
        if str(self).startswith(str(closed)):
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, **k)

    def write(path, text, mode):
        if path.name == "b.sh":
            raise PermissionError(13, "Permission denied", str(path))
        real_write(path, text, mode)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    monkeypatch.setattr(cp, "_write", write)
    job = lambda line: types.SimpleNamespace(verdict="PORT", new_line=line)
    said = cp.rewrite_scripts([job(f"* * * * * {closed}/x.sh"), job(f"* * * * * {d}/a.sh")], lay)
    assert "/oldroot" not in (d / "a.sh").read_text() and _mode(d / "a.sh") == 0o555
    assert any(s.startswith("WARN") and "b.sh" in s for s in said)


def test_the_carried_certificate_job_does_not_run_as_root(box):
    import pwd
    from neo.install import cron_port as cp
    lay = cp.Layout("/oldroot", str(box.tmp), str(box.data), "/c", str(box.prefix), "/h", "", "/e", "svc")
    unit = cp.root_timer_units(lay)["neo-cert-renew.service"].splitlines()
    assert f"User={pwd.getpwuid(box.tmp.stat().st_uid).pw_name}" in unit
    assert "--deploy-hook" not in "".join(unit) and "ExecStartPost=+/usr/bin/systemctl reload nginx" in unit


def test_a_private_umask_does_not_lock_the_service_user_out_of_the_release(tmp_path):
    """bootstrap.sh runs the installer with umask 077; the venvs root builds are
    run by the service user."""
    head = SH.split('NEO_PREFIX="${NEO_PREFIX', 1)[0]
    r = subprocess.run(["bash", "-c", f'umask 077\n{head}\nmkdir "$1/venv"; stat -c %a "$1/venv"', "x",
                        str(tmp_path)], capture_output=True, text=True, timeout=30)
    assert r.stdout.strip() == "755", r.stderr


def test_the_updater_ignores_a_private_umask(monkeypatch):
    before = os.umask(0o077)
    try:
        with pytest.raises(SystemExit):
            U.main(["--help"])
        seen = os.umask(0o022)
    finally:
        os.umask(before)
    assert seen == 0o022


def test_certbots_folder_is_not_below_the_service_users_folder():
    """certbot writes there as root; the service user could swap a parent for a link."""
    lines = [x for x in SH.splitlines() if x.startswith("NEO_ACME_ROOT=")]
    r = subprocess.run(["bash", "-c", "\n".join([*lines, 'echo "$NEO_ACME_ROOT"'])], text=True, timeout=30,
                       capture_output=True, env={"NEO_PREFIX": "/p", "NEO_DATA": "/d", "PATH": "/usr/bin:/bin"})
    assert r.stdout.strip() == "/p/acme"


def test_every_printed_or_run_rollback_names_the_old_user():
    """Without it the move back looks for the user in the folder's owner, which the
    move itself may have changed."""
    text = (REPO / "neo/install/legacy_cutover_root.sh").read_text()
    calls = re.findall(r'rollback --old-root "?\$OLD_ROOT.*?--backup-dir', text)
    assert len(calls) == 3
    assert all("--old-user" in c for c in calls), calls


# --- the SSH settings -----------------------------------------------------------------

@pytest.fixture
def ssh(box):
    """step_hardening with the system folders in the throwaway one. The stand-in sshd
    wants its folder as the real one does; unshare and mount only write down their call."""
    root = box.tmp / "root"
    conf = root / "etc/ssh/sshd_config.d/20-neo-hardening.conf"
    for d in (conf.parent, root / "etc/apt/apt.conf.d", root / "root/.ssh", root / "run"):
        d.mkdir(parents=True)
    (root / "root/.ssh/authorized_keys").write_text("ssh-ed25519 AAAA test\n")
    calls = box.tmp / "calls"
    calls.touch()
    _exe(box.bin / "ufw", f'''echo "ufw $*" >> {calls}; case "$1" in
show) [ -z "${{GERMAN:-}}" ] || [ "${{LC_ALL:-}}" = C ] || echo "Hinzugefügte Benutzerregeln:"; echo "${{RULES:-}}" ;;
app) [ "$3" != "Own App" ] || printf "Profile: Own App\\n\\nPorts:\\n  80,20:30/tcp\\n  53/udp\\n"; [ "$3" != OpenSSH ] || printf "Port:\\n  22/tcp\\n" ;;
*) echo "Status: ${{UFW:-active}}"; echo "Default: ${{INCOMING:-deny}} (incoming), allow (outgoing), disabled (routed)" ;; esac''')
    _exe(box.bin / "ss", 'for p in ${LISTENS-22}; do echo "LISTEN 0 128 0.0.0.0:$p 0.0.0.0:*"; done')
    _exe(box.bin / "unshare", f'echo "unshare $1" >> {calls}; shift; "$@"; rc=$?; rmdir {root}/run/sshd; exit $rc')
    _exe(box.bin / "mount", f'echo "mount ${{@: -1}}" >> {calls}')
    _exe(box.bin / "sshd", f'''echo "sshd $*" >> {calls}
[ -d {root}/run/sshd ] || {{ echo "Missing privilege separation directory: /run/sshd" >&2; exit 255; }}
[ "$(stat -c %a {root}/run/sshd)" = 755 ] || exit 255
if [ "$1" = -T ]; then case "$3" in *user=*lport=*) ;; *) exit 255 ;; esac; printf "%s\\n" "${{SSH_T:-port 22}}" "${{AUTH:-passwordauthentication no
kbdinteractiveauthentication no}}" "${{KEYS:-pubkeyauthentication yes
authorizedkeysfile .ssh/authorized_keys .ssh/authorized_keys2}}"; exit "${{SSH_T_RC:-0}}"; fi
exit "${{SSHD_RC:-0}}"''')
    _exe(box.bin / "find", 'a=(); for x in "$@"; do case "$x" in root|sam) x="$(id -un)" ;; esac; a+=("$x"); done; exec /usr/bin/find "${a[@]}"')
    _exe(box.bin / "logname", '[ -n "${LOGIN:-}" ] && echo "$LOGIN"')
    for p in (root / "root", root / "root/.ssh", root / "root/.ssh/authorized_keys"):
        p.chmod(0o700)
    _exe(box.bin / "systemctl", f'''echo "systemctl $*" >> {calls}
case "$1" in show) echo "${{SOCKET:-}}" ;; is-active) [ "$3" = "${{ACTIVE:-}}" ] ;; reload) [ "$2" = "${{ACTIVE:-}}" ] && exit "${{RELOAD_RC:-0}}" ;; esac''')

    def run(**env):
        fns = ("sshd_check", "sshd_reload", "ufw_blocks", "ufw_lets_in", "sshd_not_key_only", "no_key_for", "step_hardening")
        script = "\n".join(["set -euo pipefail", *(_fn(f) for f in ("log", "die", *fns)), "step_hardening", "echo END"])
        script = re.sub(r"(?<![\w}])/(?=(etc|root|run|home)/)", f"{root}/", script)
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60, env={
            "PATH": f"{box.bin}:{os.environ['PATH']}", "HOME": str(box.tmp), "HARDEN": "1", **env})
        return r, calls.read_text().splitlines()
    return types.SimpleNamespace(run=run, conf=conf, run_sshd=root / "run/sshd", bin=box.bin, outside=box.outside)


def test_a_server_whose_ssh_never_started_is_hardened_and_checked(ssh):
    r, calls = ssh.run()
    assert r.returncode == 0 and "END" in r.stdout, r.stdout + r.stderr
    assert "unshare --mount" in calls and "sshd -t" in calls
    assert not any("reload" in c for c in calls)
    assert "PasswordAuthentication no" in ssh.conf.read_text()
    assert not ssh.run_sshd.exists() and len(list(ssh.conf.parent.iterdir())) == 1


@pytest.mark.parametrize("unit", ["ssh", "sshd"])
def test_a_running_ssh_is_checked_as_it_is_and_reloaded(ssh, unit):
    ssh.run_sshd.mkdir(mode=0o755)
    r, calls = ssh.run(ACTIVE=unit)
    assert r.returncode == 0, r.stderr
    assert "sshd -t" in calls and f"systemctl reload {unit}" in calls
    assert not any(c.startswith(("unshare", "mount")) for c in calls) and ssh.run_sshd.is_dir()


@pytest.mark.parametrize("env", [{"SSHD_RC": "1"}, {"ACTIVE": "ssh", "RELOAD_RC": "1"}],
                         ids=["check says no", "reload fails"])
@pytest.mark.parametrize("folder", [True, False], ids=["folder there", "no folder"])
@pytest.mark.parametrize("before", [None, "MaxAuthTries 2\n"], ids=["first time", "an earlier one"])
def test_ssh_settings_that_do_not_work_are_taken_out_again(ssh, env, folder, before):
    if folder:
        ssh.run_sshd.mkdir(mode=0o755)
    if before:
        ssh.conf.write_text(before)
    r, calls = ssh.run(**env)
    assert r.returncode != 0 and "END" not in r.stdout
    assert "sshd -t" in calls and "is as it was before" in r.stderr + r.stdout
    assert (ssh.conf.read_text() if ssh.conf.exists() else None) == before
    assert len(list(ssh.conf.parent.iterdir())) == bool(before)
    assert ssh.run_sshd.exists() == folder


@pytest.mark.parametrize("what", ["link", "dangling link", "file"])
def test_something_planted_as_sshds_folder_is_refused_and_not_followed(ssh, what):
    if what == "file":
        ssh.run_sshd.write_text("x")
    else:
        ssh.run_sshd.symlink_to(ssh.outside if what == "link" else ssh.outside / "new")
    r, calls = ssh.run()
    assert r.returncode != 0 and "is not a folder" in r.stdout + r.stderr
    assert "sshd -t" not in calls and not ssh.conf.exists()
    assert not list(ssh.outside.iterdir()) and os.path.lexists(ssh.run_sshd)


@pytest.mark.parametrize("before", [None, "MaxAuthTries 2\n"], ids=["first time", "an earlier one"])
def test_a_run_that_ended_before_the_check_is_made_good_by_the_next(ssh, before):
    ssh.run()
    new = ssh.conf.read_text()
    old = ssh.conf.with_name(ssh.conf.name + ".old")     # as a killed run leaves them
    if before:
        old.write_text(before)
    r, calls = ssh.run(SSHD_RC="1")
    assert r.returncode != 0 and calls.count("sshd -t") == 2
    assert ssh.conf.read_text() == (before or new) and not old.exists()
    r, calls = ssh.run(ACTIVE="ssh")
    assert r.returncode == 0 and "systemctl reload ssh" in calls
    assert ssh.conf.read_text() == new and not old.exists()


@pytest.mark.parametrize("folder", [True, False], ids=["folder there", "no folder"])
def test_the_firewall_lets_in_every_port_ssh_uses(ssh, folder):
    if folder:
        ssh.run_sshd.mkdir(mode=0o755)
    r, calls = ssh.run(SSH_T="port 2222\nlistenaddress [::]:2222\nlistenaddress 10.0.0.1:2022\nusedns no",
                       SOCKET="0.0.0.0:2202 (Stream)\n[::]:2202 (Stream)", UFW="inactive")
    assert r.returncode == 0, r.stderr
    on = calls.index("ufw --force enable")
    assert all(calls.index(f"ufw allow {p}/tcp") < on for p in (22, 2022, 2202, 2222))
    assert "SSH only (port 22 2022 2202 2222)" in r.stdout


def test_the_firewall_stays_off_when_the_ssh_ports_cannot_be_read(ssh):
    r, calls = ssh.run(SSH_T_RC="1")
    assert r.returncode != 0 and "could not read which ports SSH uses" in r.stdout + r.stderr
    assert not any(c.startswith("ufw") for c in calls) and not ssh.conf.exists()


def _changes(calls):
    return [c for c in calls if re.match("ufw (allow|limit|deny|reject|default|delete|--force)", c)]


OPEN = ["ufw allow {}", "ufw limit {}/tcp", "ufw allow {}/tcp comment 'my own'", "ufw allow 80,{},443/tcp",
        "ufw allow 20:3000/tcp", "ufw allow log {}/tcp", "ufw allow to any"]
SOME = ["ufw allow from 10.0.0.0/8 to any port {} proto tcp", "ufw allow in on wg0 to any port {}",
        "ufw limit in on wg0 log to any port 21:2300 proto tcp", "ufw allow from 10.0.0.5 to any port 80,{} proto tcp",
        "ufw allow from 10.0.0.5", "ufw allow in on eth0", "ufw allow to 10.0.0.9 port {}",
        "ufw allow from any port {} proto tcp", "ufw allow from 10.0.0.5 to any app 'Own App'"]
NONE = ["ufw allow {}2/tcp", "ufw allow {}/udp", "ufw allow out {}/tcp", "ufw route allow to any port {}",
        "ufw allow 443/tcp comment 'not on {}'", "ufw allow to any port {} proto udp", "(None)"]
ODD = ["ufw allow 'No Such App'", "ufw allow nosuchapp", "ufw allow from 10.0.0.5 maybe port {}", "ufw permit {}",
       "{}/tcp ALLOW IN Anywhere", "ufw allow {} && true"]


@pytest.mark.parametrize("port", [22, 2222])
@pytest.mark.parametrize("rule", OPEN + SOME + NONE + ODD + ["ufw deny {}/tcp", "ufw deny from 10.0.0.5"])
def test_a_firewall_that_is_on_is_left_as_it_is(ssh, rule, port):
    rule = rule.format(port).replace("'Own App'", "'Own App'" if port == 22 else "'No App'")
    r, calls = ssh.run(SSH_T=f"port {port}", RULES=f"Added user rules:\n{rule}", LISTENS=str(port))
    assert r.returncode == 0 and "END" in r.stdout, r.stdout + r.stderr
    assert not _changes(calls), calls
    assert "nothing changed" in r.stdout and "SSH only" not in r.stdout


@pytest.mark.parametrize("port", [22, 2222])
@pytest.mark.parametrize("rule", OPEN)
def test_a_firewall_that_is_off_gets_no_second_rule_for_an_open_port(ssh, rule, port):
    r, calls = ssh.run(SSH_T=f"port {port}", RULES=rule.format(port), UFW="inactive")
    assert r.returncode == 0 and "ufw --force enable" in calls and f"ufw allow {port}/tcp" not in calls, r.stderr


@pytest.mark.parametrize("port", [22, 2222])
@pytest.mark.parametrize("rule", NONE + ["ufw allow in on lo"])
def test_a_firewall_that_is_off_is_opened_for_ssh_before_it_is_turned_on(ssh, rule, port):
    r, calls = ssh.run(SSH_T=f"port {port}", RULES=rule.format(port), UFW="inactive")
    assert r.returncode == 0, r.stderr
    assert calls.index(f"ufw allow {port}/tcp") < calls.index("ufw --force enable")


@pytest.mark.parametrize("rule", SOME + ODD)
def test_a_saved_rule_for_some_only_is_neither_widened_nor_switched_on(ssh, rule):
    """Opening the port to everyone widens it; turning the firewall on could shut the administrator out."""
    rule = rule.format(22)
    r, calls = ssh.run(RULES=f"ufw allow 80/tcp\n{rule}", UFW="inactive")
    said = r.stdout + r.stderr
    assert r.returncode != 0 and rule in said and "--skip-hardening" in said
    assert not _changes(calls) and not ssh.conf.exists()


def test_a_port_open_to_all_and_to_some_is_open(ssh):
    r, calls = ssh.run(RULES="ufw allow from 10.0.0.5 to any port 22\nufw allow 'Own App'\nufw allow in on wg0", UFW="inactive")
    assert r.returncode == 0 and "ufw --force enable" in calls and "ufw allow 22/tcp" not in calls, r.stderr


@pytest.mark.parametrize("rule", SOME + ODD + ["ufw deny {}/tcp", "ufw deny from 10.0.0.5"])
def test_a_firewall_open_by_default_is_not_closed_around_a_rule_about_ssh(ssh, rule):
    r, calls = ssh.run(INCOMING="allow", RULES=rule.format(22))
    assert r.returncode == 0 and not _changes(calls), r.stderr
    assert "WARNING" in r.stdout and rule.format(22) in r.stdout


def test_a_firewall_open_by_default_is_closed_but_for_ssh(ssh):
    r, calls = ssh.run(INCOMING="allow", RULES="ufw allow 80/tcp")
    assert r.returncode == 0 and _changes(calls) == ["ufw allow 22/tcp", "ufw default deny incoming"], calls


@pytest.mark.parametrize("rule,listens,loaded", [
    ("ufw allow 22", "22", False), ("ufw allow from 10.0.0.5", "22", False), ("ufw permit x", "22", False),
    ("ufw allow 22", "22 2222", True), ("ufw allow 2222/tcp", "22", True), ("ufw allow 22", "12222", False)])
def test_ssh_is_not_moved_to_a_port_the_firewall_keeps_closed(ssh, rule, listens, loaded):
    r, calls = ssh.run(SSH_T="port 2222", RULES=rule, LISTENS=listens, ACTIVE="ssh")
    assert r.returncode == 0, r.stderr
    assert ("systemctl reload ssh" in calls) == ssh.conf.exists() == loaded
    assert ("SSH settings left as they are" in r.stdout) != loaded and _changes(calls) == []


# --- "key-only" -----------------------------------------------------------------------

@pytest.mark.parametrize("auth", [
    "passwordauthentication yes\nkbdinteractiveauthentication no",       # a file read before ours
    "passwordauthentication no\nkbdinteractiveauthentication yes",
    "passwordauthentication no\nchallengeresponseauthentication yes",
    "passwordauthentication no\nkbdinteractiveauthentication no\ngssapiauthentication yes",
    "passwordauthentication no\nkbdinteractiveauthentication no\nhostbasedauthentication yes",
    "passwordauthentication no", "usedns no"])
def test_key_only_is_not_claimed_when_the_settings_in_effect_say_otherwise(ssh, auth):
    r, _ = ssh.run(AUTH=auth)
    assert r.returncode == 0 and "END" in r.stdout, r.stderr
    assert "sshd: key-only" not in r.stdout and "WARNING: SSH is NOT known to be key-only" in r.stdout


@pytest.mark.parametrize("name,text,sure", [
    ("sshd_config", "Include /etc/ssh/sshd_config.d/*.conf\n#Match User x\n#  PasswordAuthentication yes\n", True),
    ("sshd_config", "PasswordAuthentication yes\nMatch Group sftp\n  ForceCommand internal-sftp\n", True),
    ("sshd_config", "Match User x\n  X11Forwarding no\n\tPasswordAuthentication yes\n", False),
    ("sshd_config", "match address 10.0.0.0/8\n  passwordauthentication=yes\n", False),
    ("sshd_config", "Include /etc/ssh/more/*.conf\n", False),
    ("sshd_config.d/60-x.conf", "Match User x\nKbdInteractiveAuthentication \"yes\"\n", False),
    ("sshd_config.d/60-x.conf", "Include other.conf\n", False),
    ("sshd_config.d/60-x.conf", "Match User x\nPasswordAuthentication no\n", True)])
def test_key_only_looks_at_the_parts_for_some_users_too(ssh, name, text, sure):
    (ssh.conf.parent.parent / name).write_text(text)
    r, _ = ssh.run(RULES="ufw allow 22/tcp")
    assert r.returncode == 0 and ("  sshd: key-only" in r.stdout) == sure, r.stdout + r.stderr
    assert ("WARNING" in r.stdout) != sure


def test_key_only_looks_at_sshds_command_line(ssh):
    d = ssh.conf.parents[2] / "default"
    d.mkdir()
    (d / "ssh").write_text("SSHD_OPTS=\n")
    assert "sshd: key-only" in ssh.run()[0].stdout
    (d / "ssh").write_text('SSHD_OPTS="-o PasswordAuthentication=yes"\n')
    assert "sshd: key-only" not in ssh.run()[0].stdout


@pytest.mark.parametrize("key,loaded", [("ssh-ed25519 AAAA\n", True), ('restrict,pty ssh-ed25519 AAAA\n', True),
                                        ("# ssh-ed25519 AAAA\n", False), (None, False)])
def test_passwords_stay_while_the_account_running_sudo_has_no_key(ssh, box, key, loaded):
    home = box.tmp / "sam"
    (home / ".ssh").mkdir(parents=True)
    if key:
        (home / ".ssh/authorized_keys").write_text(key)
    _exe(ssh.bin / "getent", f'[ "$2" = sam ] && echo "sam:x:1000:1000::{home}:/bin/bash"')
    _private(home)
    r, _ = ssh.run(SUDO_USER="sam")
    assert r.returncode == 0 and ssh.conf.exists() == loaded, r.stdout + r.stderr
    assert ("sam, who runs this, has no key" in r.stdout) != loaded


def _private(home):
    for p in (home, home / ".ssh", home / ".ssh/authorized_keys"):
        if p.exists():
            p.chmod(0o700)


@pytest.mark.parametrize("key", [
    'expiry-time="20200101" ssh-ed25519 AAAA\n', 'command="echo use ubuntu",no-pty ssh-rsa AAAA\n',
    'from="10.0.0.1" ssh-ed25519 AAAA\n', "cert-authority ssh-ed25519 AAAA\n", "ssh-dss AAAA\n"])
def test_a_key_that_may_not_let_the_admin_in_is_not_counted(ssh, key):
    (ssh.conf.parents[3] / "root/.ssh/authorized_keys").write_text(key)
    r, _ = ssh.run()
    assert r.returncode == 0 and not ssh.conf.exists() and "sshd: key-only" not in r.stdout, r.stdout + r.stderr
    (ssh.conf.parents[3] / "root/.ssh/authorized_keys").write_text(key + "ssh-ed25519 BBBB\n")
    assert "sshd: key-only" in ssh.run()[0].stdout


def test_run_as_root_it_is_root_who_needs_the_key(ssh):
    root = ssh.conf.parents[3]
    (root / "root/.ssh/authorized_keys").rename(root / "key")
    (root / "home/bob/.ssh").mkdir(parents=True)
    (root / "key").rename(root / "home/bob/.ssh/authorized_keys")
    r, _ = ssh.run()
    assert r.returncode == 0 and not ssh.conf.exists() and "root, who runs this, has no key" in r.stdout


@pytest.mark.parametrize("login,loaded", [("sam", False), ("root", True), ("", True)])
def test_behind_su_it_is_who_signed_in_that_needs_the_key(ssh, login, loaded):
    r, _ = ssh.run(LOGIN=login)
    assert r.returncode == 0 and ssh.conf.exists() == loaded, r.stdout + r.stderr
    assert ("sam, who runs this, has no key" in r.stdout) != loaded


def test_a_server_in_another_language_is_read_the_same(ssh):
    r, calls = ssh.run(UFW="inactive", GERMAN="1")
    assert r.returncode == 0 and "ufw --force enable" in calls, r.stdout + r.stderr


FILES = "authorizedkeysfile .ssh/authorized_keys"


@pytest.mark.parametrize("keys,loaded", [
    ("pubkeyauthentication no\n" + FILES, False), (FILES, False), ("pubkeyauthentication yes", False),
    ("pubkeyauthentication yes\nauthorizedkeysfile /etc/ssh/keys/%u", False),
    ("pubkeyauthentication yes\nauthorizedkeysfile /etc/ssh/keys/%u %h/.ssh/authorized_keys", True),
    ("pubkeyauthentication yes\nauthenticationmethods publickey,password\n" + FILES, False),
    ("pubkeyauthentication yes\nauthenticationmethods publickey,password publickey\n" + FILES, True),
    ("pubkeyauthentication yes\nauthenticationmethods any\n" + FILES, True),
    ("pubkeyauthentication yes\npermitrootlogin no\n" + FILES, False),
    ("pubkeyauthentication yes\npermitrootlogin without-password\n" + FILES, True),
    ("pubkeyauthentication yes\nallowusers bob\n" + FILES, False),
    ("pubkeyauthentication yes\nallowusers bob\nallowusers root\n" + FILES, True)])
def test_passwords_stay_unless_ssh_takes_the_admins_key(ssh, keys, loaded):
    r, _ = ssh.run(KEYS=keys)
    assert r.returncode == 0 and ssh.conf.exists() == loaded, r.stdout + r.stderr
    assert ("SSH settings left as they are" in r.stdout) != loaded


@pytest.mark.parametrize("which", ["root", "root/.ssh", "root/.ssh/authorized_keys"])
def test_passwords_stay_when_ssh_would_refuse_the_key_file(ssh, which):
    (ssh.conf.parents[3] / which).chmod(0o775)
    r, _ = ssh.run()
    assert r.returncode == 0 and not ssh.conf.exists() and "others can change" in r.stdout, r.stdout + r.stderr


def test_ssh_is_not_moved_to_a_port_denied_before_it_is_allowed(ssh):
    r, calls = ssh.run(SSH_T="port 2222", RULES="ufw deny 2222\nufw allow 2222", LISTENS="22", ACTIVE="ssh")
    assert r.returncode == 0 and not ssh.conf.exists() and "no rule in the firewall opens it" in r.stdout


def test_a_firewall_that_is_on_is_never_taken_for_off(ssh):
    r, calls = ssh.run(UFW="active\n" + "a rule\n" * 14000, RULES="ufw allow 22/tcp")
    assert r.returncode == 0 and "already on, nothing changed" in r.stdout and not _changes(calls)


def test_a_long_key_file_is_read_to_the_end(ssh):
    (ssh.conf.parents[3] / "root/.ssh/authorized_keys").write_text("ssh-ed25519 AAAA somebody\n" * 40000)
    assert "sshd: key-only" in ssh.run()[0].stdout


def test_what_may_go_out_stays_the_admins_choice(ssh):
    d = ssh.conf.parents[2] / "default"
    d.mkdir()
    (d / "ufw").write_text('DEFAULT_OUTPUT_POLICY="DROP"\n')
    r, calls = ssh.run(UFW="inactive")
    assert r.returncode == 0 and not any("outgoing" in c for c in calls) and "outgoing connections" in r.stdout


@pytest.mark.parametrize("rule", [
    "ufw deny 22", "ufw reject 22/tcp", "ufw deny 20:30/tcp", "ufw deny 80,22/tcp", "ufw deny OpenSSH",
    "ufw deny 'Own App'", "ufw deny from 10.0.0.0/8", "ufw deny in on eth0", "ufw reject to any",
    "ufw deny in on eth0 log to any port 22 proto tcp comment 'mine'", "ufw deny from 10.0.0.5 to any app OpenSSH",
    "ufw deny 'Log out SSH'"])
def test_a_saved_rule_that_shuts_ssh_out_is_not_switched_on(ssh, rule):
    """`ufw deny 22` in a firewall that is off: switching it on locked the administrator out."""
    r, calls = ssh.run(UFW="inactive", RULES=f"Added user rules:\nufw allow 80/tcp\n{rule}")
    said = r.stdout + r.stderr
    assert r.returncode != 0 and rule.split(" comment")[0] in said and "allow 80" not in said and "--skip-hardening" in said
    assert not any(re.match("ufw (allow|default|--force)", c) for c in calls) and not ssh.conf.exists()
    r, calls = ssh.run(UFW="active", RULES=rule)      # felt already, so it is meant
    assert r.returncode == 0 and "END" in r.stdout


@pytest.mark.parametrize("rule", [
    "ufw deny 25", "ufw deny 22/udp", "ufw deny out 22/tcp", "ufw route deny to any port 22", "ufw deny 23:30/tcp",
    "ufw deny 80,443/tcp", "ufw deny to any port 53 comment 'not 22'", "ufw deny in on eth0 to any port 3306 proto tcp"])
def test_a_saved_rule_about_something_else_stops_nothing(ssh, rule):
    r, calls = ssh.run(UFW="inactive", RULES=rule)
    assert r.returncode == 0 and "ufw --force enable" in calls, r.stdout + r.stderr


def test_a_server_without_an_ssh_server_installs(ssh, box):
    (ssh.bin / "sshd").unlink()
    ssh.conf.parent.rmdir()
    path = box.tmp / "path"      # this machine's own sshd must not be found either
    path.mkdir()
    for t in ("bash", "cat", "grep", "head", "sed", "awk", "date", "sort", "xargs", "echo", "tr", "cut"):
        (path / t).symlink_to(shutil.which(t))
    r, calls = ssh.run(PATH=f"{ssh.bin}:{path}", UFW="inactive")
    assert r.returncode == 0 and "END" in r.stdout, r.stdout + r.stderr
    assert "no SSH server here" in r.stdout and "ufw allow 22/tcp" in calls
    assert not ssh.conf.parent.exists()


def test_a_dry_run_of_the_disk_cleanup_is_not_root_either(monkeypatch):
    """It opens the same database and folders, only without deleting."""
    from tools import disk_reaper as R
    order = []
    for n in ("reap_worktrees", "reap_tmp", "reap_transcripts", "reap_frames", "reap_large_uploads"):
        monkeypatch.setattr(R, n, lambda dry, n=n: order.append(n) or 0)
    monkeypatch.setattr(R, "reap_attachments_under_pressure", lambda dry, **k: order.append("pressure") or 0)
    monkeypatch.setattr(R, "offload_workspaces", lambda *a: order.append("offload") or 0)
    monkeypatch.setattr(R, "vacuum_journal", lambda dry: order.append("journal"))
    monkeypatch.setattr(R, "_become_data_owner", lambda **k: order.append(("DROP", k)), raising=False)
    R.main(["--dry-run"])
    assert order[:2] == ["journal", ("DROP", {"prepare": False})]


def test_a_dry_run_leaves_the_other_disk_as_it_is(box, monkeypatch):
    from tools import disk_reaper as R
    touched = []
    monkeypatch.setenv("NEO_DATA", str(box.data))
    monkeypatch.setattr(R.os, "geteuid", lambda: 0)
    for n in ("setgroups", "setgid", "setuid"):
        monkeypatch.setattr(R.os, n, lambda v: None)
    monkeypatch.setattr(R, "_hand_over", lambda *a: touched.append(a))
    for n in ("OFFLOAD_ROOT", "TRANSCRIPT_OFFLOAD_ROOT"):
        monkeypatch.setattr(R, n, box.tmp / "disk" / n)
    monkeypatch.setattr(R, "_offload_dest_ok", lambda: touched.append("asked") or True)
    monkeypatch.setattr(R, "_transcript_offload_dest_ok", lambda: touched.append("asked") or True)
    (box.tmp / "disk").mkdir()
    R._become_data_owner(prepare=False)
    assert touched == [] and list((box.tmp / "disk").iterdir()) == []


def test_the_pinned_address_is_read_as_the_service_user(box):
    """The file is in a folder that user controls: a link there must not make root open the target."""
    (box.data / "setup-prefill.json").write_text(json.dumps({"admin_email": "a@example.com"}))
    _exe(box.bin / "python3", f'''echo "${{AS_SVC:-root}}" >> {box.tmp}/readers
exec {sys.executable} "$@"''')
    r = box.run("pinned_email", ["pinned_email"])
    assert r.stdout.strip() == "a@example.com", r.stderr
    assert (box.tmp / "readers").read_text().split() == ["1"]


@pytest.mark.parametrize("what", ["link", "file", "folder", "nothing"])
def test_the_os_lane_folder_is_never_a_link(box, what):
    """Its installer gives the folder to the app user's group: through a link that is any folder."""
    text = (REPO / "tools/os_lane_install.sh").read_text()
    assert 'install -d -o root -g "$APP_USER"' not in text
    code = text.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    code = code.replace("os.fchown(lane, 0,", "os.fchown(lane, os.getuid(),")   # no root here
    lane = box.data / "os-lane"
    before = box.outside.stat().st_mode
    if what == "link":
        lane.symlink_to(box.outside)
    elif what == "file":
        lane.write_text("x")
    elif what == "folder":
        lane.mkdir()
    import grp
    r = subprocess.run([sys.executable, "-I", "-", str(box.data), grp.getgrgid(os.getgid()).gr_name],
                       input=code, capture_output=True, text=True, timeout=30)
    if what in ("folder", "nothing"):
        assert r.returncode == 0, r.stderr
        assert lane.stat().st_mode & 0o7777 == 0o2770
    else:
        assert r.returncode != 0 and "not a plain folder" in r.stderr
        assert box.outside.stat().st_mode == before
