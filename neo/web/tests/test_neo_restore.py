"""neo-setup restore: a source-checkout backup onto the packaged layout.

Builds a tiny fake Product11 backup (state.db with old source-checkout and old
service-home paths, a workspace, credentials with a vault key, an app record, .env
files with secret values) and restores it into a fake data dir + etc dir in
tmp. Never touches the real box: every path is under tmp_path and the
units check / migrations are injected.
"""
from __future__ import annotations

import getpass
import hashlib
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "neo" / "install"))
import legacy_map as lm  # noqa: E402
import neo_restore  # noqa: E402

# The old source-checkout layout is DATA here (what a backup carries). Every
# product name comes from legacy_map, the one module that spells it; the two
# folders are made up, so no test
# names the deployed tree (tests import the tree they live in; see
# test_no_test_hardcodes_the_deployed_tree).
OLD = "/srv/old-checkout"     # the old checkout root (made up)
M = OLD.lstrip("/")          # the same root as a tar member name
OLD_HOME = "/srv/old-home"   # the old service user's home (made up)
H = OLD_HOME.lstrip("/")
S, W, V = lm.SLACK_DIR, lm.WEB_DIR, lm.VOICE_DIR
APPS = lm.APPS_DIR
WEB_DATA = dict((o, n) for o, n, _ in lm.REPO_DIRS)[f"{W}/data"]
DROPIN = f"etc/systemd/system/{lm.DROPIN_UNIT_PREFIXES[0]}-{W}.service.d/token.conf"

SECRET = "slack-bot-token-value-for-test"
TWILIO = "AUTHTOKEN-9f8e7d6c5b4a"


def _add(t: tarfile.TarFile, name: str, data: bytes) -> None:
    ti = tarfile.TarInfo(name)
    ti.size = len(data)
    ti.mode = 0o600
    t.addfile(ti, io.BytesIO(data))


def _db_bytes(tmp: Path) -> bytes:
    p = tmp / "mk.db"
    c = sqlite3.connect(p)
    c.execute("PRAGMA journal_mode=WAL")   # every live Neo DB is WAL
    c.executescript("""
      CREATE TABLE task_rows(id INTEGER PRIMARY KEY, number INTEGER, workspace TEXT, meta TEXT, blob BLOB);
      CREATE TABLE attachments(id INTEGER PRIMARY KEY, path TEXT, size INTEGER);
      CREATE TABLE other(k, v);
      CREATE VIRTUAL TABLE fts USING fts5(body);
      CREATE TABLE org_kv(key TEXT PRIMARY KEY, value TEXT);
    """)
    # where the old box kept its credentials: deployment data, read from the backup
    c.execute("INSERT INTO org_kv VALUES ('paths_creds_dir', '\"/srv/old-box/credentials\"')")
    c.execute("INSERT INTO task_rows VALUES (1, 3695, "
              f"'{OLD}/{S}/workspaces/thread-web-abc', "
              f"'{{\"cwd\": \"{OLD}/{S}/workspaces/thread-web-abc\", "
              f"\"app\": \"/{H}/{APPS}/demo_app/git\"}}', ?)",
              (f"{OLD}/{S}/workspaces/raw-bytes".encode(),))
    c.execute(f"INSERT INTO task_rows VALUES (2, 4000, '{OLD}-selfmod/x', 'none', NULL)")
    c.execute("INSERT INTO attachments VALUES (1, "
              f"'{OLD}/{S}/workspaces/thread-web-abc/attachments/a.png', 10)")
    c.execute(f"INSERT INTO other VALUES ('repo', '{OLD}')")
    c.execute("INSERT INTO other VALUES ('bin', ?)", (f"{OLD}/untyped-blob".encode(),))
    c.execute("INSERT INTO other VALUES ('creds', '/srv/old-box/credentials/oauth_tokens.json')")
    c.execute(f"INSERT INTO fts VALUES ('{OLD}/in fts')")
    c.commit()
    c.close()
    return p.read_bytes()


@pytest.fixture()
def world(tmp_path):
    arch = tmp_path / "neo-backup-test.tar.gz"
    with tarfile.open(arch, "w:gz") as t:
        _add(t, f"{M}/{S}/state.db", _db_bytes(tmp_path))
        _add(t, f"{M}/{S}/workspaces/thread-web-abc/NOTES.md", b"notes\n")
        _add(t, f"{M}/{S}/workspaces/thread-web-abc/attachments/a.png", b"PNG")
        ln = tarfile.TarInfo(f"{M}/{S}/workspaces/thread-web-abc/repo")
        ln.type, ln.linkname = tarfile.SYMTYPE, f"{OLD}/neo"
        t.addfile(ln)
        _add(t, f"{M}/{W}/data/devices.json", b"{}")
        _add(t, f"{M}/{S}/.venv/bin/python", b"#!skip me")
        _add(t, f"{M}/neo/core/x.py", b"code")
        _add(t, f"{M}/{S}/.env",
             f"SLACK_BOT_TOKEN={SECRET}\nECHO_MAILBOX=neo@example.com\nAPPROVAL_TIMEOUT_SEC=180\n"
             f"WORKSPACE_BASE={OLD}/{S}/workspaces\n"
             f"VULCAN_SESSION_SECRET=old-session-secret-zzz\nNEO_SERVICE_USER=old-svc\n"
             f"ECHO_PROMOTE_GITHUB_CONTEXTS={','.join(lm.GATE_CONTEXT_RENAMES)}\n".encode())
        _add(t, f"{M}/{V}/.env", f'TWILIO_AUTH_TOKEN="{TWILIO}"\n'.encode())
        _add(t, DROPIN,
             b"[Service]\nEnvironment=CLAUDE_CODE_OAUTH_TOKEN=dropin-oauth-value-777\n")
        _add(t, "srv/old-box/credentials/vault_master.key", b"BACKUP-VAULT-KEY")
        _add(t, "srv/old-box/credentials/vault_store.enc", b"ciphertext")
        _add(t, f"{H}/{APPS}/demo_app/record.json", b'{"slug":"demo_app"}')
        _add(t, f"{H}/.bashrc", b"not restored")
    data, etc = tmp_path / "var-lib-neo", tmp_path / "etc-neo"
    (data / "workspaces").mkdir(parents=True)
    (data / "credentials").mkdir()
    (data / "credentials" / "vault_master.key").write_bytes(b"FRESH-INSTALL-KEY")
    (data / "home").mkdir()
    sqlite3.connect(data / "state.db").execute("CREATE TABLE users(email TEXT)").connection.commit()
    (data / "migrations-applied.json").write_text('["m1"]')
    etc.mkdir()
    (etc / "neo.env").write_text(
        f"NEO_DATA={data}\nNEO_HOME=/opt/packaged/current\nWORKSPACE_BASE={data}/workspaces\n"
        f"VULCAN_INTEGRATIONS_CREDS_DIR={data}/credentials\nNEO_APPS_ROOT={data}/apps\n"
        "ECHO_MAILBOX=echo@example.invalid\n"
        "VULCAN_SESSION_SECRET=fresh-box-secret\n")
    os.chmod(etc / "neo.env", 0o640)
    return arch, data, etc


def _snapshot(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.name == "update.lock":     # empty: what keeps an update from running meanwhile
            continue
        if p.is_symlink():
            out[str(p)] = ("L", os.readlink(p))
        elif p.is_file():
            out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
        else:
            out[str(p)] = "D"
    return out


def _run(world, *extra, migrate=None, units=lambda: []):
    arch, data, etc = world
    buf = io.StringIO()
    calls = []
    rc = neo_restore.main(
        [str(arch), "--data", str(data), "--etc", str(etc), "--code", "/opt/packaged/current",
         "--service-user", getpass.getuser(), *extra],
        units_active=units, migrate=migrate or (lambda t: calls.append(t) or ["fake-migration"]),
        out=buf)
    return rc, buf.getvalue(), calls


@pytest.fixture(autouse=True)
def _nonroot(monkeypatch):
    monkeypatch.setenv("NEO_RESTORE_ALLOW_NONROOT", "1")


def test_dry_run_is_default_and_changes_nothing(world, tmp_path):
    arch, data, etc = world
    before = _snapshot(tmp_path)
    rc, out, calls = _run(world)
    assert rc == 0, out
    assert _snapshot(tmp_path) == before
    assert calls == []
    assert "PLAN (dry run" in out
    assert f"{OLD}/{S}/workspaces -> " in out
    assert "task_rows.workspace: 1" in out and "task_rows.meta: 1" in out
    assert "attachments.path: 1" in out and "other.v: 2" in out
    assert "SLACK_BOT_TOKEN" in out  # key names are shown...
    assert "ECHO_MAILBOX" in out


def test_apply_remaps_paths_backs_up_and_merges(world):
    arch, data, etc = world
    rc, out, calls = _run(world, "--apply")
    assert rc == 0, out
    assert len(calls) == 1
    c = sqlite3.connect(data / "state.db")
    ws, meta, blob = c.execute("SELECT workspace, meta, blob FROM task_rows WHERE id=1").fetchone()
    assert ws == f"{data}/workspaces/thread-web-abc"
    assert f"{data}/workspaces/thread-web-abc" in meta
    assert f"{data}/apps/demo_app/git" in meta
    assert blob == f"{OLD}/{S}/workspaces/raw-bytes".encode()  # blobs untouched
    assert c.execute("SELECT workspace FROM task_rows WHERE id=2").fetchone()[0] == f"{OLD}-selfmod/x"
    assert c.execute("SELECT path FROM attachments").fetchone()[0] == \
        f"{data}/workspaces/thread-web-abc/attachments/a.png"
    assert dict(c.execute("SELECT k, v FROM other")) == {
        "bin": f"{OLD}/untyped-blob".encode(),
        "repo": "/opt/packaged/current", "creds": f"{data}/credentials/oauth_tokens.json"}
    # pre-restore copies
    snaps = list((data / "snapshots").glob("restore-*"))
    assert len(snaps) == 1
    pre = sqlite3.connect(snaps[0] / "state.db.pre-restore")
    assert pre.execute("SELECT name FROM sqlite_master").fetchall() == [("users",)]
    raw = sqlite3.connect(snaps[0] / "state.db.from-backup")
    assert raw.execute("SELECT v FROM other WHERE k='repo'").fetchone()[0] == OLD
    assert (snaps[0] / "migrations-applied.json.pre-restore").exists()
    assert not (data / "migrations-applied.json").exists()
    # files
    assert (data / "workspaces/thread-web-abc/NOTES.md").read_text() == "notes\n"
    assert os.readlink(data / "workspaces/thread-web-abc/repo") == "/opt/packaged/current/neo"
    assert (data / WEB_DATA / "devices.json").exists()
    assert (data / "credentials/vault_master.key").read_bytes() == b"BACKUP-VAULT-KEY"
    assert (data / "credentials/vault_master.key.pre-restore").read_bytes() == b"FRESH-INSTALL-KEY"
    assert oct((data / "credentials/vault_master.key").stat().st_mode & 0o777) == "0o600"
    assert (data / "apps/demo_app/record.json").exists()
    assert not list(data.rglob("python")) and not list(data.rglob(".bashrc"))
    # env: appended / filled / kept, layout never imported
    env = neo_restore.parse_env((etc / "neo.env").read_text())
    assert env["SLACK_BOT_TOKEN"] == SECRET and env["TWILIO_AUTH_TOKEN"] == TWILIO
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "dropin-oauth-value-777"
    assert env["ECHO_MAILBOX"] == "neo@example.com"          # placeholder filled
    assert env["APPROVAL_TIMEOUT_SEC"] == "180"  # how long a question before sending stays open
    assert env["VULCAN_SESSION_SECRET"] == "fresh-box-secret"  # real value kept
    assert env["WORKSPACE_BASE"] == f"{data}/workspaces"       # layout key kept
    assert "NEO_SERVICE_USER" not in env and "NEO_USER" not in env  # layout key never imported
    # the gate's CI contexts arrive under the names CI now publishes
    assert env["ECHO_PROMOTE_GITHUB_CONTEXTS"] == \
        "neo-gate/web,neo-gate/core,neo-gate/voice,neo-gate/spa"
    assert (etc / "neo.env.pre-restore").exists()
    assert oct((etc / "neo.env").stat().st_mode & 0o777) == "0o640"
    assert (data / "restore-applied.json").exists()
    # the rewrite's scratch copy leaves no -wal/-shm debris next to the live DB
    assert not list(data.rglob("*.restore-tmp*"))


def test_second_apply_is_a_noop(world, tmp_path):
    arch, data, etc = world
    assert _run(world, "--apply")[0] == 0
    before = _snapshot(tmp_path)
    rc, out, calls = _run(world, "--apply")
    assert rc == 0, out
    assert "NOTHING TO DO" in out
    assert calls == []
    assert _snapshot(tmp_path) == before


def test_db_changed_after_restore_is_never_overwritten(world):
    arch, data, etc = world
    assert _run(world, "--apply")[0] == 0
    c = sqlite3.connect(data / "state.db")
    c.execute("INSERT INTO other VALUES ('live', 'new row')")
    c.commit(); c.close()
    rc, out, _ = _run(world, "--apply")
    assert rc == 3
    assert sqlite3.connect(data / "state.db").execute(
        "SELECT v FROM other WHERE k='live'").fetchone()[0] == "new row"


def test_secret_values_never_printed(world, capsys):
    for args in ((), ("--apply",), ("--apply",)):
        rc, out, _ = _run(world, *args)
        err = capsys.readouterr()
        for s in (SECRET, TWILIO, "dropin-oauth-value-777", "old-session-secret-zzz",
                  "fresh-box-secret", "BACKUP-VAULT-KEY"):
            assert s not in out and s not in err.out and s not in err.err


def test_refuses_while_neo_units_active(world, tmp_path):
    before = _snapshot(tmp_path)
    rc, out, calls = _run(world, "--apply", units=lambda: ["neo-web.service"])
    assert rc == 3 and calls == []
    assert _snapshot(tmp_path) == before


def test_rejects_path_escape(tmp_path, world):
    arch, data, etc = world
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as t:
        _add(t, f"{M}/{S}/../../../../etc/evil", b"x")
    rc = neo_restore.main([str(bad), "--data", str(data), "--etc", str(etc)],
                          units_active=lambda: [], migrate=lambda t: [], out=io.StringIO())
    assert rc == 3
    assert not (tmp_path / "etc" / "evil").exists()


def test_neo_setup_dispatches_restore():
    src = (REPO / "neo" / "install" / "neo-setup").read_text()
    assert "restore)" in src and "neo_restore.py" in src
    # restore runs before the setup_link fallthrough, and as root
    assert src.index("restore)") < src.index("setup_link")


def test_real_schema_upgrade_runs_on_restored_db(world, monkeypatch, tmp_path):
    """The default migrate step (manifest migrations + Store schema) against
    THIS tree as the code root: the restored DB comes out with Neo's schema."""
    arch, data, etc = world
    # A neutral path to this tree: a checkout under the old service home (a
    # selfmod worktree) is itself a source prefix, which the restore rightly
    # refuses.
    code = tmp_path / "opt-neo-current"
    code.symlink_to(REPO, target_is_directory=True)
    for k in ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN", "PYTHONPATH"):
        monkeypatch.delenv(k, raising=False)
    buf = io.StringIO()
    rc = neo_restore.main(
        [str(arch), "--apply", "--data", str(data), "--etc", str(etc), "--code", str(code),
         "--service-user", getpass.getuser()],
        units_active=lambda: [], out=buf)
    assert rc == 0, buf.getvalue()
    assert "store-schema" in buf.getvalue()
    tables = {r[0] for r in sqlite3.connect(data / "state.db").execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"task_rows", "other", "tasks", "threads", "task_shares"} <= tables  # Store schema added
    c = sqlite3.connect(data / "state.db")
    assert c.execute("SELECT workspace FROM task_rows WHERE id=1").fetchone()[0] == \
        f"{data}/workspaces/thread-web-abc"


def test_credentials_folder_is_read_from_the_backup_never_guessed(world, tmp_path):
    """No env key and no org setting naming it: credentials are left alone and
    the plan says so; --source-creds names the folder explicitly."""
    arch, data, etc = world
    bare = tmp_path / "no-creds-name.tar.gz"
    with tarfile.open(arch) as src, tarfile.open(bare, "w:gz") as dst:
        for m in src.getmembers():
            f = src.extractfile(m) if m.isfile() else None
            if m.name.endswith(f"{S}/state.db"):
                p = tmp_path / "nk.db"
                p.write_bytes(f.read())
                k = sqlite3.connect(p); k.execute("DELETE FROM org_kv"); k.commit()
                k.close()   # WAL: the delete reaches the main file only on close
                _add(dst, m.name, p.read_bytes())
            else:
                dst.addfile(m, f)
    rc, out, _ = _run((bare, data, etc), "--apply")
    assert rc == 0, out
    assert "credentials NOT restored" in out
    assert (data / "credentials" / "vault_master.key").read_bytes() == b"FRESH-INSTALL-KEY"
    rc, out, _ = _run((bare, data, etc), "--apply", "--source-creds", "/srv/old-box/credentials")
    assert rc == 0, out
    assert (data / "credentials" / "vault_master.key").read_bytes() == b"BACKUP-VAULT-KEY"


# ---------------------------------------------------------------------------
# The backup's own DB format (found in a staging reinstall): the backup
# carries `sqlite3 .backup` snapshots under <dir>/db/, not the raw state.db.
# ---------------------------------------------------------------------------

def _reshape(world, tmp_path, name, *, db_member=None, extra=()):
    """The world archive with the old state.db moved to ``db_member`` (or
    dropped when None), plus ``extra`` (member, bytes) pairs."""
    arch, data, etc = world
    out = tmp_path / name
    with tarfile.open(arch) as src, tarfile.open(out, "w:gz") as dst:
        for m in src.getmembers():
            f = src.extractfile(m) if m.isfile() else None
            if m.name == f"{M}/{S}/state.db":
                if db_member:
                    _add(dst, db_member, f.read())
                continue
            dst.addfile(m, f)
        for mem, body in extra:
            _add(dst, mem, body)
    return out, data, etc


def test_restore_uses_the_backups_own_db_snapshot(world, tmp_path):
    snap = "root/neo-backup-staging-20261217T205326Z/db/" + \
        neo_restore.snapshot_name(f"{OLD}/{S}/state.db")
    other = "root/neo-backup-staging-20261217T205326Z/db/" + \
        neo_restore.snapshot_name(f"{OLD_HOME}/other-checkout/{S}/state.db")
    (tmp_path / "o").mkdir()
    w = _reshape(world, tmp_path, "neo-backup-staging-x.tar.gz", db_member=snap,
                 extra=[(other, _db_bytes(tmp_path / "o")), ("srv/delta-x/state.db", b"x")])
    rc, out, _ = _run(w)
    assert rc == 0, out
    assert f"{snap} -> " in out
    assert "task_rows.workspace: 1" in out
    # every DB it does NOT restore is named, never silently dropped
    assert f"DB NOT restored: /{other}" in out
    assert "DB NOT restored: /srv/delta-x/state.db" in out
    rc, out, _ = _run(w, "--apply")
    assert rc == 0, out
    arch, data, etc = w
    c = sqlite3.connect(data / "state.db")
    assert c.execute("SELECT workspace FROM task_rows WHERE id=1").fetchone()[0] == \
        f"{data}/workspaces/thread-web-abc"
    # gap 8: the credentials folder comes from the snapshot's org setting,
    # so no --source-creds is needed
    assert "credentials NOT restored" not in out
    assert (data / "credentials" / "vault_master.key").read_bytes() == b"BACKUP-VAULT-KEY"


def test_snapshot_wins_over_a_raw_copy_in_the_tree(world, tmp_path):
    snap = "root/neo-backup-x/db/" + neo_restore.snapshot_name(f"{OLD}/{S}/state.db")
    w = _reshape(world, tmp_path, "both.tar.gz", db_member=snap,
                 extra=[(f"{M}/{S}/state.db", b"torn hot copy, not sqlite")])
    rc, out, _ = _run(w, "--apply")
    assert rc == 0, out
    assert f"DB NOT restored: /{M}/{S}/state.db" in out


def test_no_state_db_in_archive_is_loud_and_apply_refuses(world, tmp_path):
    w = _reshape(world, tmp_path, "no-db.tar.gz", db_member=None)
    rc, out, _ = _run(w)
    assert rc == 0, out
    assert "NO state.db IN THIS ARCHIVE" in out
    assert "none found in the archive" in out
    before = _snapshot(tmp_path)
    rc, out, calls = _run(w, "--apply")
    assert rc == 3 and calls == []
    assert _snapshot(tmp_path) == before
    rc, out, _ = _run(w, "--apply", "--files-only")
    assert rc == 0, out
    assert (w[1] / "workspaces/thread-web-abc/NOTES.md").exists()


def test_units_hint_restarts_exactly_what_was_running(world, capsys):
    rc, _, _ = _run(world, "--apply", units=lambda: ["neo-web.service", "neo-setup-mail.path"])
    assert rc == 3
    err = capsys.readouterr().err
    assert "sudo systemctl start neo-web.service neo-setup-mail.path" in err


def test_archive_name_is_never_redacted(world, tmp_path):
    """An env value that is an ordinary word ("staging") must not turn the
    archive name in the header into neo-backup-<redacted>-..."""
    arch, data, etc = world
    named = tmp_path / "neo-backup-staging-20261217.tar.gz"
    with tarfile.open(arch) as src, tarfile.open(named, "w:gz") as dst:
        for m in src.getmembers():
            dst.addfile(m, src.extractfile(m) if m.isfile() else None)
        _add(dst, f"{M}/{W}/.env", b"VULCAN_ENV=staging\n")
    rc, out, _ = _run((named, data, etc))
    assert rc == 0, out
    assert "neo-backup-staging-20261217.tar.gz" in out
    assert "A Product11 box" not in (REPO / "neo/install/neo_restore.py").read_text()


def test_gate_contexts_are_renamed_and_others_pass_through():
    old = ",".join(lm.GATE_CONTEXT_RENAMES)
    assert lm.rename_env_value("NEO_PROMOTE_GITHUB_CONTEXTS", old) == \
        "neo-gate/web,neo-gate/core,neo-gate/voice,neo-gate/spa"
    assert lm.rename_env_value("ECHO_PROMOTE_GITHUB_CONTEXTS", " custom/x , ") == "custom/x"
    assert lm.rename_env_value("SLACK_BOT_TOKEN", old) == old


def test_gate_context_targets_match_the_engine(monkeypatch):
    """The new names are exactly the engine's default contexts plus spa."""
    import importlib.util
    for k in ("NEO", "ECHO"):   # the default, not what the server running this has set
        monkeypatch.delenv(f"{k}_PROMOTE_GITHUB_CONTEXTS", raising=False)
    spec = importlib.util.spec_from_file_location(
        "_np_ctx", Path(__file__).resolve().parents[3] / "tools" / "neo_promote.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    targets = set(lm.GATE_CONTEXT_RENAMES.values())
    assert set(mod.GITHUB_CONTEXTS) <= targets
    assert targets - set(mod.GITHUB_CONTEXTS) == {"neo-gate/spa"}


def test_renamed_env_keys_land_on_names_the_code_reads():
    """Every rename target is a key the packaged code actually reads, so an
    imported value is not silently dropped (the heartbeat and creds-dir keys
    were renamed in code without an importer rule once)."""
    import subprocess
    old_hb = f"{lm.SLACK_DIR.upper()}_HEARTBEAT_INTERVAL_SEC"
    cases = {old_hb: "NEO_SLACK_HEARTBEAT_INTERVAL_SEC",
             "VULCAN_INTEGRATIONS_CREDS_DIR": "NEO_CREDS_DIR",
             "NEO_DATA_DIR": "NEO_DATA", "ECHO_SERVICE_USER": "NEO_USER"}
    root = Path(__file__).resolve().parents[3]
    for old, new in cases.items():
        assert lm.rename_env_key(old) == new, old
        hits = subprocess.run(["git", "grep", "-l", "-w", new, "--", "neo", "tools",
                               ":!*/tests/*", ":!neo/install/legacy_map.py"],
                              cwd=root, capture_output=True, text=True).stdout
        assert hits.strip(), f"{new} (from {old}) is read nowhere"


def test_report_caps_the_per_file_listing(world, monkeypatch):
    """A real box has ~1M workspace files. Listing each one (then redacting
    the 1M-line report once per env value) kept the staging cutover down for
    ~13 min before a byte was copied. The per-tree counts line
    still carries the totals."""
    monkeypatch.setattr(neo_restore, "RENDER_LIST_MAX", 1)
    rc, out, _ = _run(world)
    assert rc == 0, out
    assert "more file(s)" in out
    listed = [ln for ln in out.splitlines() if ln.startswith("    new ") or ln.startswith("    replace ")]
    assert len(listed) == 1
    total = sum(int(ln.split(": ")[1].split(" new")[0])
                for ln in out.splitlines() if " new, " in ln and "->" in ln)
    assert total >= 2

    monkeypatch.setattr(neo_restore, "RENDER_LIST_MAX", 10_000)
    _, full, _ = _run(world)
    assert "more file(s)" not in full and "more symlink(s)" not in full
    assert "symlink  " in full


def test_same_uses_size_and_mtime_before_hashing(tmp_path, monkeypatch):
    """A pre-seeded tree (rsync -a / copy2 keep mtimes) re-syncs without
    hashing both sides; a different mtime still falls back to the hash."""
    import shutil
    a = tmp_path / "a.bin"; a.write_bytes(b"x" * 4096)
    b = tmp_path / "b.bin"; shutil.copy2(a, b)
    calls = []
    real = neo_restore.sha256_file
    monkeypatch.setattr(neo_restore, "sha256_file", lambda p: calls.append(p) or real(p))
    assert neo_restore._same(a, b) and calls == []
    os.utime(b, ns=(0, 0))
    assert neo_restore._same(a, b) and len(calls) == 2      # equal bytes, hashed
    b.write_bytes(b"y" * 4096); os.utime(b, ns=(a.stat().st_atime_ns, a.stat().st_mtime_ns))
    assert neo_restore._same(a, b)   # the quick check's known blind spot, same as rsync's
    b.write_bytes(b"y" * 10)
    assert not neo_restore._same(a, b)



def test_preseeded_raw_copy_is_rewritten_without_a_pre_restore(world, tmp_path):
    """legacy_cutover_root.sh preseed rsyncs the old workspaces in RAW; the
    restore then rewrites paths in CLAUDE.md. A dest that is still a byte copy
    of its source holds nothing to keep, so no .pre-restore clutter appears."""
    arch, data, etc = world
    raw = f"work in {OLD}/{S}/workspaces/thread-web-abc\n".encode()
    plus = tmp_path / "with-claude-md.tar.gz"
    with tarfile.open(arch) as src, tarfile.open(plus, "w:gz") as dst:
        for m in src.getmembers():
            dst.addfile(m, src.extractfile(m) if m.isfile() else None)
        _add(dst, f"{M}/{S}/workspaces/thread-web-abc/CLAUDE.md", raw)
    f = data / "workspaces/thread-web-abc/CLAUDE.md"
    f.parent.mkdir(parents=True)
    f.write_bytes(raw)                      # what the preseed's rsync -a left
    with tarfile.open(plus) as tf:
        mt = tf.getmember(f"{M}/{S}/workspaces/thread-web-abc/CLAUDE.md").mtime
    os.utime(f, (mt, mt))
    rc, out, _ = _run((plus, data, etc), "--apply")
    assert rc == 0, out
    assert f.read_text() == f"work in {data}/workspaces/thread-web-abc\n"
    assert not f.with_name("CLAUDE.md.pre-restore").exists()
    # a dest someone EDITED is still kept aside, never lost
    f.write_text("hand edit\n")
    (data / "restore-applied.json").unlink()
    rc, out, _ = _run((plus, data, etc), "--apply", "--files-only")
    assert rc == 0, out
    assert f.with_name("CLAUDE.md.pre-restore").read_text() == "hand edit\n"


# --- a link in the archive never leads root to a file of this server -----------

def _linked(world, tmp_path, links, extra=(), drop=()):
    arch, data, etc = world
    out = tmp_path / "links.tar.gz"
    with tarfile.open(arch) as src, tarfile.open(out, "w:gz") as dst:
        for m in src.getmembers():
            if m.name not in {n for n, _ in links} | set(drop):
                dst.addfile(m, src.extractfile(m) if m.isfile() else None)
        for name, target in links:
            ln = tarfile.TarInfo(name)
            ln.type, ln.linkname = tarfile.SYMTYPE, str(target)
            dst.addfile(ln)
        for name, body in extra:
            _add(dst, name, body)
    return out, data, etc


@pytest.fixture
def host(tmp_path):
    d = tmp_path / "HOST"
    d.mkdir()
    (d / "secret").write_text("ROOT-ONLY-STAND-IN")
    return d


def _nothing_of(host, data):
    assert [p.name for p in host.iterdir()] == ["secret"]
    for p in data.rglob("*"):
        assert not (p.is_file() and b"ROOT-ONLY-STAND-IN" in p.read_bytes()), p


def test_a_link_and_a_folder_for_one_place_are_refused(world, tmp_path, host):
    home = OLD_HOME.lstrip("/")
    w = _linked(world, tmp_path, [(f"{M}/.echo-jobs/x", host)], [(f"{home}/.echo-jobs/x/evil", b"* * * * *")])
    rc, out, _ = _run(w, "--apply")
    assert rc != 0
    _nothing_of(host, w[1])


def test_a_whole_folder_that_is_a_link_out_is_refused(world, tmp_path, host):
    arch = world[0]
    with tarfile.open(arch) as t:
        drop = [n for n in t.getnames() if n.startswith(f"{M}/{S}/workspaces/")]
    w = _linked(world, tmp_path, [(f"{M}/{S}/workspaces", host)], drop=drop)
    rc, out, _ = _run(w, "--apply")
    assert rc == 3
    _nothing_of(host, w[1])


def test_a_link_made_through_a_link_is_refused_even_in_a_dry_run(world, tmp_path, host):
    w = _linked(world, tmp_path, [(f"{M}/a", host), (f"{M}/a/ld.so.preload", "/x.so")])
    rc, out, _ = _run(w)
    assert rc != 0
    _nothing_of(host, w[1])


def test_a_linked_vault_key_does_not_change_the_file_it_leads_to(world, tmp_path, host):
    (host / "secret").chmod(0o644)
    with tarfile.open(world[0]) as t:
        key, = [n for n in t.getnames() if n.endswith("/vault_master.key")]
    _run(_linked(world, tmp_path, [(key, host / "secret")]), "--apply")
    assert (host / "secret").stat().st_mode & 0o777 == 0o644


def test_a_linked_database_of_this_server_is_not_read(world, tmp_path):
    (tmp_path / "other").mkdir()
    db = tmp_path / "other" / "host.db"
    db.write_bytes(_db_bytes(db.parent))
    w = _linked(world, tmp_path, [(f"{M}/{S}/state.db", db)])
    _run(w, "--apply")
    c = sqlite3.connect(w[1] / "state.db")
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name = 'task_rows'").fetchall()


def test_a_linked_env_file_of_this_server_is_not_read(world, tmp_path):
    env = tmp_path / "host.env"
    env.write_text("ACME_HOST_ONLY=1\n")
    w = _linked(world, tmp_path, [(f"{M}/{S}/.env", env)])
    _run(w, "--apply")
    assert "ACME_HOST_ONLY" not in (w[2] / "neo.env").read_text()


@pytest.mark.parametrize("name", ["XDG_CONFIG_HOME", "HTTPS_PROXY", "http_proxy", "SSL_CERT_FILE", "CC", "LDFLAGS",
                                  "RUSTC_WRAPPER", "CARGO_HOME", "TAR_OPTIONS", "GLIBC_TUNABLES",
                                  "REQUESTS_CA_BUNDLE", "NEO_FEED_URL"])
def test_names_that_steer_roots_tools_are_not_carried_over(name):
    assert neo_restore.RUN_KEYS.match(name)


# --- an ordinary backup comes back whole ----------------------------------------------

def _hard(world, tmp_path, *pairs, lead="", bodies={}):
    arch, data, etc = world
    out = tmp_path / "hard.tar.gz"
    with tarfile.open(arch) as src, tarfile.open(out, "w:gz") as dst:
        for m in src.getmembers():
            body = src.extractfile(m) if m.isfile() else None
            m.name = lead + m.name
            dst.addfile(m, body)
        for name, text in bodies.items():
            f = tarfile.TarInfo(lead + name)
            f.size = len(text)
            dst.addfile(f, io.BytesIO(text))
        for name, target in pairs:
            ln = tarfile.TarInfo(lead + name)
            ln.type, ln.linkname, ln.mode = tarfile.LNKTYPE, lead + target, 0o644
            dst.addfile(ln)
    return out, data, etc


@pytest.mark.parametrize("lead", ["", "./", "/"])
def test_a_file_with_two_names_keeps_both(world, tmp_path, capsys, lead):
    t = f"{M}/{S}/workspaces/thread-web-abc"
    w = _hard(world, tmp_path, (f"{t}/second.md", f"{t}/NOTES.md"), (f"{t}/lost.md", f"{t}/not-there"), lead=lead)
    assert _run(w, "--apply")[0] == 0
    got = w[1] / "workspaces" / "thread-web-abc"
    assert (got / "second.md").read_bytes() == (got / "NOTES.md").read_bytes() == b"notes\n"
    assert not (got / "lost.md").exists() and "lost.md" in capsys.readouterr().err


@pytest.mark.parametrize("lead", ["", "./", "/"])
def test_a_second_name_of_a_file_that_stays_behind_is_restored(world, tmp_path, lead):
    """uv and git link one file into several folders; the archive's body may sit in one we skip."""
    t, cache = f"{M}/{S}/workspaces/thread-web-abc", "home/u/.cache/uv/g.txt"
    w = _hard(world, tmp_path, (f"{t}/kept.md", cache), lead=lead, bodies={cache: b"shared\n"})
    assert _run(w, "--apply")[0] == 0
    assert (w[1] / "workspaces" / "thread-web-abc" / "kept.md").read_bytes() == b"shared\n"


def test_a_second_name_cannot_be_written_outside(world, tmp_path):
    w = _hard(world, tmp_path, (f"{M}/{S}/workspaces/../../../../../out.md",
                                f"{M}/{S}/workspaces/thread-web-abc/NOTES.md"))
    _run(w, "--apply")
    assert not list(tmp_path.parent.glob("out.md")) and not list(tmp_path.rglob("out.md"))


def test_a_folder_where_the_backup_has_a_link_is_set_aside(world):
    _, data, _ = world
    here = data / "workspaces" / "thread-web-abc" / "repo"
    here.mkdir(parents=True)
    (here / "mine").write_text("kept")
    rc, out, _ = _run(world, "--apply")
    assert rc == 0, out
    assert here.is_symlink() and (here.with_name("repo.pre-restore") / "mine").read_text() == "kept"


def test_a_folder_kept_on_another_disk_is_named(world, tmp_path):
    with tarfile.open(world[0]) as t:
        drop = [n for n in t.getnames() if n.startswith(f"{M}/{S}/workspaces/")]
    w = _linked(world, tmp_path, [(f"{M}/{S}/workspaces", "/no-such-disk/ws")], drop=drop)
    rc, out, _ = _run(w, "--apply")
    assert rc == 0 and "/no-such-disk/ws" in out and "copy it by hand" in out


def test_a_second_name_that_is_also_a_folder_is_refused_in_words(world, tmp_path, capsys):
    t = f"{M}/{S}/workspaces/thread-web-abc"
    w = _hard(world, tmp_path, (t, f"{t}/NOTES.md"))
    assert _run(w, "--apply")[0] == 3 and "could not unpack" in capsys.readouterr().err


def _named_links(world, tmp_path, *entries):
    """The world's archive plus (name, kind, target) links; kind is "sym" or "hard"."""
    out = tmp_path / "links.tar.gz"
    with tarfile.open(world[0]) as src, tarfile.open(out, "w:gz") as dst:
        for m in src.getmembers():
            dst.addfile(m, src.extractfile(m) if m.isfile() else None)
        for name, kind, target in entries:
            ln = tarfile.TarInfo(name)
            ln.type, ln.linkname, ln.mode = (tarfile.SYMTYPE if kind == "sym" else tarfile.LNKTYPE), target, 0o777
            dst.addfile(ln)
    return out, world[1], world[2]


def test_a_second_name_of_a_link_never_copies_what_the_link_points_at(world, tmp_path):
    """`ln -s <secret> a; ln a b` in a workspace: b is a link too, not the secret's bytes."""
    t = f"{M}/{S}/workspaces/thread-web-abc"
    with tarfile.open(world[0]) as tar:
        key = next(m for m in tar.getmembers() if m.name.endswith("vault_master.key"))
        secret = tar.extractfile(key).read()
    up = os.path.relpath("/" + key.name, "/" + t)
    w = _named_links(world, tmp_path, (f"{t}/a", "sym", up), (f"{t}/b", "hard", f"{t}/a"))
    _run(w, "--apply")
    ws = w[1] / "workspaces" / "thread-web-abc"
    for p in w[1].joinpath("workspaces").rglob("*"):
        if p.is_file() and not p.is_symlink():
            assert secret not in p.read_bytes(), p
    assert not (ws / "b").exists() or (ws / "b").is_symlink()


def test_a_second_name_of_a_link_comes_back_as_that_link(world, tmp_path):
    t = f"{M}/{S}/workspaces/thread-web-abc"
    w = _named_links(world, tmp_path, (f"{t}/a", "sym", "NOTES.md"), (f"{t}/b", "hard", f"{t}/a"))
    rc, out, _ = _run(w, "--apply")
    assert rc == 0, out
    ws = w[1] / "workspaces" / "thread-web-abc"
    assert (ws / "b").is_symlink() and os.readlink(ws / "b") == os.readlink(ws / "a")
    assert (ws / "b").read_bytes() == b"notes\n"


def test_links_that_point_at_each_other_do_not_stop_the_restore(world, tmp_path):
    t = f"{M}/{S}/workspaces/thread-web-abc"
    w = _named_links(world, tmp_path, (f"{t}/a", "sym", "b"), (f"{t}/b", "hard", f"{t}/a"),
                     (f"{t}/c", "hard", f"{t}/d"), (f"{t}/d", "hard", f"{t}/c"))
    rc, out, _ = _run(w, "--apply")
    assert rc == 0, out
    assert (w[1] / "workspaces" / "thread-web-abc" / "NOTES.md").exists()


def test_setting_a_folder_aside_never_deletes_it(tmp_path):
    for text in ("first", "second", "third"):
        d = tmp_path / "repo"
        d.mkdir()
        (d / "mine").write_text(text)
        neo_restore._aside(d)
        assert not d.exists()
    assert sorted(p.read_text() for p in tmp_path.rglob("mine")) == ["first", "second", "third"]


def test_a_file_where_the_backup_has_a_link_is_set_aside(world):
    here = world[1] / "workspaces" / "thread-web-abc" / "repo"
    here.parent.mkdir(parents=True)
    here.write_text("mine")
    assert _run(world, "--apply")[0] == 0
    assert here.is_symlink() and here.with_name("repo.pre-restore").read_text() == "mine"


@pytest.mark.parametrize("private_dir_entry", [True, False])
def test_a_private_folder_comes_back_private(world, tmp_path, private_dir_entry):
    """Files in a 0700 folder may be 0644: the folder is what keeps them private."""
    t = f"{M}/{S}/workspaces/thread-web-abc"
    out = tmp_path / "private.tar.gz"
    with tarfile.open(world[0]) as src, tarfile.open(out, "w:gz") as dst:
        for m in src.getmembers():
            dst.addfile(m, src.extractfile(m) if m.isfile() else None)
        for name, mode in ((t, 0o755), (f"{t}/private", 0o700)) if private_dir_entry else ():
            d = tarfile.TarInfo(name)
            d.type, d.mode = tarfile.DIRTYPE, mode
            dst.addfile(d)
        for name in ("private/a.txt", "private/deeper/b.txt"):
            f = tarfile.TarInfo(f"{t}/{name}")
            f.size, f.mode = 2, 0o644
            dst.addfile(f, io.BytesIO(b"x\n"))
    old = os.umask(0o002)
    try:
        rc, text, _ = _run((out, world[1], world[2]), "--apply")
    finally:
        os.umask(old)
    assert rc == 0, text
    d = world[1] / "workspaces" / "thread-web-abc"
    mode = lambda p: p.stat().st_mode & 0o777   # noqa: E731
    assert (d / "private/deeper/b.txt").exists()
    if private_dir_entry:
        assert mode(d / "private") == 0o700 and mode(d) == 0o755


# --- the service user owns the data folder; root must not trust what is in it ---

@pytest.fixture
def pipe():
    """Makes a named pipe nobody writes to. Root opening it would wait for ever, so
    after a while this lets go of the reader and fails the test instead."""
    made, late, done = [], [], threading.Event()

    def make(p):
        os.mkfifo(p)
        made.append(p)

    def let_go():
        while not done.wait(5):
            for p in made:
                try:
                    os.close(os.open(p, os.O_WRONLY | os.O_NONBLOCK))
                    late.append(p)
                except OSError:      # nobody is reading it
                    pass
    t = threading.Thread(target=let_go, daemon=True)
    t.start()
    yield make
    done.set()
    t.join()
    assert not late, "a pipe was opened and waited for"


def test_the_marker_cannot_name_a_file_of_this_server(world, host, monkeypatch):
    names = [str(host / "secret"), os.path.relpath(host / "secret", world[1])]
    (world[1] / "restore-applied.json").write_text(json.dumps({"dbs": {n: "x" for n in names}}))
    opened = []
    real = os.open
    monkeypatch.setattr(os, "open", lambda p, *a, **k: opened.append(os.path.realpath(p)) or real(p, *a, **k))
    rc, out, _ = _run(world, "--apply")
    assert rc == 0, out
    assert opened and str(host / "secret") not in opened
    assert set(json.loads((world[1] / "restore-applied.json").read_text())["dbs"]) == {"state.db"}


@pytest.mark.parametrize("text", ["[]", "3", '{"dbs": []}', '{"dbs": {"state.db": []}}', "{"])
def test_a_marker_that_makes_no_sense_is_no_marker(world, text):
    (world[1] / "restore-applied.json").write_text(text)
    rc, out, _ = _run(world)
    assert rc == 0, out


def test_a_pipe_in_place_of_the_marker_does_not_stop_root(world, pipe):
    pipe(world[1] / "restore-applied.json")
    assert _run(world, "--apply")[0] == 0


@pytest.mark.parametrize("name", ["state.db", "workspaces/thread-web-abc/NOTES.md"])
def test_a_pipe_in_place_of_a_file_does_not_stop_root(world, pipe, name):
    f = world[1] / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.unlink(missing_ok=True)
    pipe(f)
    rc, _, _ = _run(world, "--apply")
    assert rc == (3 if name == "state.db" else 0)


def test_a_way_too_long_to_follow_is_not_inside(tmp_path):
    """Past 4096 characters Python stops looking for links and says nothing."""
    top, out = tmp_path / "top", tmp_path / "out"
    top.mkdir()
    out.mkdir()
    step = "/".join(["n" * 200] * 9)
    here = os.getcwd()
    try:
        os.chdir(top)
        for _ in range(3):
            for part in step.split("/"):
                os.mkdir(part)
                os.chdir(part)
        os.symlink(out, "last")
        os.chdir(top)
        os.symlink(step, "a")
        os.chdir("a")
        os.symlink(step, "b")
        os.chdir("b")
        os.symlink(step, "c")
    finally:
        os.chdir(here)
    (top / "a/b/c/last/written").write_text("x")      # it does lead out
    assert (out / "written").exists()
    assert not neo_restore._inside(top / "a/b/c/last", top)
    assert neo_restore._inside(top / "a/b", top) and neo_restore._inside(top / "new/er", top)
    (top / "l1").symlink_to("l2")
    (top / "l2").symlink_to("l1")
    assert not neo_restore._inside(top / "l1" / "x", top)


def test_the_second_unpacking_does_not_go_through_a_link_of_the_first(world, tmp_path, host):
    creds = f"{M}/planted/.venv/credentials"      # .venv: left out the first time
    a = _linked(world, tmp_path, [(f"{M}/planted", host)], extra=[(f"{creds}/evil", b"x")])
    rc, _, _ = _run(a, "--apply", "--source-creds", f"/{creds}")
    assert rc == 3
    _nothing_of(host, world[1])


def test_a_failure_on_the_disk_is_said_in_words(world, capsys):
    def full(_):
        raise OSError(28, "No space left on device")
    assert _run(world, "--apply", migrate=full)[0] == 3
    assert "No space left on device" in capsys.readouterr().err


# --- the old checkout on this disk ----------------------------------------------

def _legacy(world, tmp_path, monkeypatch, change, *extra):
    src = tmp_path / "old-box"
    src.mkdir()
    subprocess.run(["tar", "xzf", world[0], "-C", src], check=True)
    monkeypatch.setattr(neo_restore.Source, "sysd", property(lambda s: tmp_path / "none"))
    change(src / M)
    out = io.StringIO()
    rc = neo_restore.main(
        ["--from-legacy", str(src / M), "--old-home", str(src / H), "--data", str(world[1]),
         "--etc", str(world[2]), "--code", "/opt/packaged/current", "--service-user", getpass.getuser(),
         "--apply", *(extra or ("--source-creds", str(src / "srv/old-box/credentials")))],
        units_active=lambda: [], migrate=lambda t: [], out=out)
    return rc, out.getvalue()


ROOTS = "/etc/default"     # any folder of root's that every user may read


def _of_a_user(p):
    if os.geteuid() == 0:
        os.lchown(p, 12345, 12345)


def test_a_link_of_the_old_user_does_not_open_a_folder_of_roots(world, tmp_path, monkeypatch, capsys):
    def change(root):
        d = root / W / "data"
        subprocess.run(["rm", "-r", d], check=True)
        d.symlink_to(ROOTS)
        _of_a_user(d)
    assert _legacy(world, tmp_path, monkeypatch, change)[0] == 3
    assert "does not own" in capsys.readouterr().err
    assert not (world[1] / WEB_DATA).exists()


def test_a_folder_the_old_user_kept_elsewhere_is_still_copied(world, tmp_path, monkeypatch):
    def change(root):
        d = root / W / "data"
        d.rename(tmp_path / "big-disk")
        d.symlink_to(tmp_path / "big-disk")
        _of_a_user(d)
        _of_a_user(tmp_path / "big-disk")
    rc, out = _legacy(world, tmp_path, monkeypatch, change)
    assert rc == 0, out
    assert (world[1] / WEB_DATA / "devices.json").read_bytes() == b"{}"


def test_old_settings_cannot_name_roots_folder_as_the_credentials(world, tmp_path, monkeypatch, capsys):
    def change(root):
        with open(root / S / ".env", "a") as f:
            f.write(f"NEO_CREDS_DIR={ROOTS}\n")
        for p in (root / S / ".env", root / V / ".env", root / S / "state.db"):
            _of_a_user(p)
    before = _snapshot(world[1] / "credentials")
    assert _legacy(world, tmp_path, monkeypatch, change, "--stage-dir", str(tmp_path))[0] == 3
    assert "--source-creds" in capsys.readouterr().err
    assert _snapshot(world[1] / "credentials") == before


def test_a_socket_in_the_old_checkout_is_named_and_left(world, tmp_path, monkeypatch):
    def change(root):
        monkeypatch.chdir(root / S / "workspaces/thread-web-abc")
        s = socket.socket(socket.AF_UNIX)
        s.bind("agent.sock")
        s.close()
        os.mkfifo("pipe")
    rc, out = _legacy(world, tmp_path, monkeypatch, change)
    assert rc == 0, out
    ws = world[1] / "workspaces/thread-web-abc"
    assert "agent.sock (a socket or pipe" in out and not (ws / "agent.sock").exists() and not (ws / "pipe").exists()
    assert (ws / "NOTES.md").read_bytes() == b"notes\n"


# --- ordinary use, more than once ------------------------------------------------

def _pack(world, tmp_path, change, name):
    """The world's backup, unpacked, changed and packed again with the real tar."""
    src = tmp_path / name
    src.mkdir()
    subprocess.run(["tar", "xzf", world[0], "-C", src], check=True)
    change(src)
    a = tmp_path / f"{name}.tgz"
    subprocess.run(["tar", "czf", a, "-C", src, "."], check=True)
    return a, world[1], world[2]


def _more_rows(db):
    c = sqlite3.connect(db)
    c.execute("INSERT INTO other VALUES ('added', 'later')")
    c.commit()
    c.close()


@pytest.mark.parametrize("old_marker", [False, True])
def test_a_newer_backup_brings_its_newer_database(world, tmp_path, old_marker):
    assert _run(world, "--apply")[0] == 0
    mk = world[1] / "restore-applied.json"
    if old_marker:      # written before the source's own checksum was kept
        got = json.loads(mk.read_text())
        del got["db_sources"]
        mk.write_text(json.dumps(got))
        assert "NOTHING TO DO" in _run(world)[1]
    w2 = _pack(world, tmp_path, lambda s: _more_rows(s / M / S / "state.db"), "newer")
    rc, out, _ = _run(w2, "--apply")
    assert rc == 0, out
    c = sqlite3.connect(world[1] / "state.db")
    assert c.execute("SELECT v FROM other WHERE k='added'").fetchall() == [("later",)]
    assert "NOTHING TO DO" in _run(w2)[1]


def test_a_newer_backup_never_replaces_a_database_in_use(world, tmp_path):
    assert _run(world, "--apply")[0] == 0
    _more_rows(world[1] / "state.db")
    before = (world[1] / "state.db").read_bytes()
    w2 = _pack(world, tmp_path, lambda s: _more_rows(s / M / S / "state.db"), "newer")
    assert _run(w2, "--apply")[0] == 3
    assert (world[1] / "state.db").read_bytes() == before


def _git(d, *a):
    return subprocess.run(["git", "-C", str(d), "-c", "user.name=x", "-c", "user.email=x@example.com", *a],
                          check=True, capture_output=True, text=True).stdout


@pytest.mark.parametrize("old,new", [
    (f"{M}/{S}/workspaces/thread-web-abc/code", "workspaces/thread-web-abc/code"),
    (f"{H}/{APPS}/demo_app/git", "apps/demo_app/git")])
def test_a_git_repository_still_works(world, tmp_path, old, new):
    """Tidied by `git gc`, its refs/ folders are empty, and git needs them."""
    def add(src):
        d = src / old
        d.mkdir(parents=True)
        _git(d, "init", "-q")
        (d / "a").write_text("a")
        _git(d, "add", ".")
        _git(d, "commit", "-qm", "one")
        _git(d, "gc", "-q")
    w = _pack(world, tmp_path, add, "git")
    assert _run(w, "--apply")[0] == 0
    assert _git(world[1] / new, "log", "--oneline").endswith("one\n")
    assert "NOTHING TO DO" in _run(w)[1]


def test_the_checkouts_own_git_and_venv_still_stay_behind(world, tmp_path):
    def add(src):
        for d in (f"{M}/.git", f"{M}/{S}/node_modules/x"):
            (src / d).mkdir(parents=True)
            (src / d / "big").write_text("STAYS-BEHIND")
    assert _run(_pack(world, tmp_path, add, "co"), "--apply")[0] == 0
    assert not [p for p in world[1].rglob("big")]


def test_a_newer_backup_may_have_a_folder_where_a_file_was(world, tmp_path):
    assert _run(world, "--apply")[0] == 0
    def change(src):
        p = src / M / S / "workspaces/thread-web-abc/NOTES.md"
        p.unlink()
        p.mkdir()
        (p / "in").write_text("x")
    rc, out, _ = _run(_pack(world, tmp_path, change, "swap"), "--apply")
    assert rc == 0, out
    ws = world[1] / "workspaces/thread-web-abc"
    assert (ws / "NOTES.md/in").read_text() == "x" and (ws / "NOTES.md.pre-restore").read_text() == "notes\n"


def test_every_later_edit_is_kept(world):
    f = world[1] / "workspaces/thread-web-abc/NOTES.md"
    f.parent.mkdir(parents=True)
    for i in range(3):
        f.write_text(f"user edit {i}")
        assert _run(world, "--apply")[0] == 0
    assert {p.read_text() for p in f.parent.glob("NOTES.md*")} == {
        "notes\n", *(f"user edit {i}" for i in range(3))}


def test_a_link_someone_made_is_set_aside_not_removed(world):
    here = world[1] / "workspaces/thread-web-abc/repo"
    here.parent.mkdir(parents=True)
    here.symlink_to("my-own-place")
    assert _run(world, "--apply")[0] == 0
    assert os.readlink(here.with_name("repo.pre-restore")) == "my-own-place"


def test_a_name_the_terminal_cannot_show_does_not_stop_the_restore(world, tmp_path):
    def add(src):
        with open(os.fsencode(src / M / S / "workspaces/thread-web-abc") + b"/caf\xe9", "w") as f:
            f.write("x")
    arch, data, etc = _pack(world, tmp_path, add, "names")
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")      # strict, as in en_US.UTF-8
    rc = neo_restore.main(
        [str(arch), "--data", str(data), "--etc", str(etc), "--code", "/opt/packaged/current",
         "--service-user", getpass.getuser(), "--apply"], units_active=lambda: [], migrate=lambda t: [], out=out)
    assert rc == 0
    assert os.path.exists(os.fsencode(data / "workspaces/thread-web-abc") + b"/caf\xe9")


# --- what the second review found -------------------------------------------------

def _killed_with_rows(db):
    """A Neo that was killed: its last rows are in the -wal only."""
    subprocess.run([sys.executable, "-c", f"""
import os, sqlite3
c = sqlite3.connect({str(db)!r})
c.execute("PRAGMA journal_mode=WAL")
c.execute("PRAGMA wal_autocheckpoint=0")
c.execute("INSERT INTO other VALUES ('added', 'LIVE')")
c.commit()
os._exit(0)"""], check=True)
    assert os.path.getsize(f"{db}-wal")


def _added(db):
    c = sqlite3.connect(db)
    try:
        return [v for v, in c.execute("SELECT v FROM other WHERE k = 'added'")]
    finally:
        c.close()


def test_rows_only_in_the_wal_are_not_written_over(world, tmp_path):
    assert _run(world, "--apply")[0] == 0
    _killed_with_rows(world[1] / "state.db")
    w = _pack(world, tmp_path, lambda s: _more_rows(s / M / S / "state.db"), "newer")
    assert _run(w, "--apply")[0] == 3
    assert "LIVE" in _added(world[1] / "state.db")


@pytest.mark.parametrize("side", ["-wal", "-shm"])
def test_a_pipe_beside_a_database_does_not_stop_root(world, pipe, side, capsys):
    pipe(world[1] / f"state.db{side}")
    assert _run(world, "--apply")[0] == 3
    assert "is not a file" in capsys.readouterr().err


def test_a_pipe_named_in_the_marker_does_not_stop_root(world, pipe):
    (world[1] / "restore-applied.json").write_text(json.dumps({"dbs": {"imessage.db": "x"}}))
    pipe(world[1] / "imessage.db")
    assert _run(world, "--apply")[0] == 0


def test_a_restore_that_stopped_can_be_run_again(world, tmp_path):
    """The migrations fail half-way, after one of them changed the database."""
    assert _run(world, "--apply")[0] == 0
    w = _pack(world, tmp_path, lambda s: _more_rows(s / M / S / "state.db"), "newer")

    def half(t):
        c = sqlite3.connect(t.data / "state.db")
        c.execute("CREATE TABLE half_done(a)")
        c.commit()
        c.close()
        raise OSError(28, "No space left on device")
    assert _run(w, "--apply", migrate=half)[0] == 3
    ran = []
    rc, out, _ = _run(w, "--apply", migrate=lambda t: ran.append(1) or [])
    assert rc == 0 and ran, out
    assert len(_added(world[1] / "state.db")) == 1
    c = sqlite3.connect(world[1] / "state.db")
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name = 'half_done'").fetchall()
    c.close()
    assert "unfinished" not in json.loads((world[1] / "restore-applied.json").read_text())


def test_work_done_after_a_stopped_restore_is_not_written_over(world, tmp_path):
    def stop(_):
        raise OSError(28, "No space left on device")
    assert _run(world, "--apply", migrate=stop)[0] == 3
    c = sqlite3.connect(world[1] / "state.db")
    c.execute("INSERT INTO other VALUES ('added', 'LIVE')")
    c.commit()
    c.close()
    assert _run(world, "--apply")[0] == 3
    assert "LIVE" in _added(world[1] / "state.db")


def test_every_earlier_database_is_kept(tmp_path):
    db, bak = tmp_path / "a.db", tmp_path / "a.db.pre-restore"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE other(k, v)")
    c.commit()
    for v in ("one", "one", "two"):
        c.execute("DELETE FROM other")
        c.execute("INSERT INTO other VALUES ('added', ?)", (v,))
        c.commit()
        neo_restore._keep_db(tmp_path, db, bak)
        neo_restore._keep_db(tmp_path, db, bak)      # the same contents again: kept once
    c.close()
    kept = sorted(tmp_path.glob("a.db.pre-restore*"))
    assert {tuple(_added(p)) for p in kept} == {("one",), ("two",)}


def test_two_spellings_of_one_place_are_one_place(world, tmp_path, host):
    """a//b and a/./b are a/b: unpacking must see a link and a file for the same name."""
    for n in (f"{M}/{S}//x", f"{M}/{S}/./x", f"/{M}/{S}/x", f"./{M}//{S}/x"):
        assert neo_restore._member_name(tarfile.TarInfo(n)) == f"{M}/{S}/x"
    x = f"{M}/{S}/workspaces/x"
    w = _linked(world, tmp_path, [(x, host / "evil")], extra=[(f"{M}/{S}//workspaces/x", b"OWNED")])
    _run(w, "--apply")
    assert not (host / "evil").exists()


def test_a_file_is_never_unpacked_over_a_link_that_leads_out(world, tmp_path, host, capsys):
    """The second unpacking meets a link the first one made at the file's own place."""
    dest = tmp_path / "stage"
    (dest / M / S).mkdir(parents=True)
    (dest / M / S / ".env").symlink_to(host / "evil")
    with pytest.raises(neo_restore.RestoreError, match="both a file and a link"):
        neo_restore.extract(world[0], dest, (f"{M}/{S}/.env",))
    assert not (host / "evil").exists()


def test_two_old_job_folders_do_not_swap_at_every_restore(world, tmp_path):
    def change(s):
        for d, text in ((s / M / ".echo-jobs/j", "checkout"), (s / H / ".echo-jobs/j", "home")):
            d.mkdir(parents=True)
            (d / "log").write_text(text)
    w = _pack(world, tmp_path, change, "jobs")
    rc, out, _ = _run(w, "--apply")
    assert rc == 0 and "another old folder has them too" in out
    before = _snapshot(world[1] / "jobs")
    assert [p.name for p in (world[1] / "jobs/j").iterdir()] == ["log"]
    assert _run(w, "--apply")[0] == 0 and _snapshot(world[1] / "jobs") == before


def test_two_old_job_folders_cannot_make_a_link_and_a_folder(world, tmp_path, host, capsys):
    def change(s):
        (s / M / ".echo-jobs").mkdir()
        (s / M / ".echo-jobs/j").symlink_to(host)
        (s / H / ".echo-jobs/j").mkdir(parents=True)
        (s / H / ".echo-jobs/j/evil").write_text("x")
    w = _pack(world, tmp_path, change, "jobs")
    assert _run(w, "--apply")[0] == 3
    assert "both a link and a folder" in capsys.readouterr().err
    assert not (host / "evil").exists() and not (world[1] / "jobs/j").exists()


def _owned(monkeypatch, uids):
    """Says these paths belong to these users."""
    seen = {"stat": os.stat, "lstat": os.lstat}

    def as_uid(st, key):
        got = list(st)
        got[4] = uids.get(str(key), got[4])
        return os.stat_result(got)
    monkeypatch.setattr(os, "lstat", lambda p, **k: as_uid(seen["lstat"](p, **k), p))
    monkeypatch.setattr(os, "stat", lambda p, **k: as_uid(
        seen["stat"](p, **k), p if isinstance(p, int) else
        (p if k.get("follow_symlinks") is False else os.path.realpath(p))))
    monkeypatch.setattr(Path, "stat", lambda s, **k: os.stat(s, **k))
    monkeypatch.setattr(Path, "lstat", lambda s: os.lstat(s))


def _old_box(root):
    return neo_restore.Source(kind="legacy", origin=root, fs=Path("/"), root=str(root))


def test_a_link_through_a_link_of_roots_opens_no_file_of_roots(tmp_path, monkeypatch):
    """data -> lib, both links made to look like root's; the user can move `lib` as they like."""
    (tmp_path / "rootdir").mkdir()
    (tmp_path / "lib").symlink_to(tmp_path / "rootdir")
    (tmp_path / "data").symlink_to("lib")
    _owned(monkeypatch, {str(tmp_path / n): 0 for n in ("rootdir", "data")} | {str(tmp_path): 4242})
    assert not _old_box(tmp_path).holds(tmp_path / "data")


def test_the_way_the_admin_named_may_be_a_link_of_anyones(world, tmp_path, monkeypatch):
    (tmp_path / "real").mkdir()
    (tmp_path / "real/state.db").write_text("x")
    (tmp_path / "current").symlink_to(tmp_path / "real")
    _owned(monkeypatch, {str(tmp_path / "current"): 4242})
    assert _old_box(tmp_path / "current").holds(tmp_path / "current/state.db")


def test_a_linked_file_of_another_user_does_not_vouch_for_their_folder(tmp_path, monkeypatch):
    theirs, root = tmp_path / "theirs", tmp_path / "old"
    (theirs / "keys").mkdir(parents=True)
    (theirs / "any").write_text("")
    (root / S).mkdir(parents=True)
    (root / V).mkdir()
    (root / S / ".env").write_text(f"NEO_CREDS_DIR={theirs}/keys\n")
    (root / V / ".env").symlink_to(theirs / "any")
    _owned(monkeypatch, {str(theirs / "any"): 7777, str(theirs / "keys"): 7777,
                         str(root / S / ".env"): 4242, str(root / V / ".env"): 4242})
    monkeypatch.setattr(neo_restore.Source, "sysd", property(lambda s: tmp_path / "none"))
    with pytest.raises(neo_restore.RestoreError, match="--source-creds"):
        neo_restore.discover_src_creds(_old_box(root))


def test_old_settings_that_are_left_out_are_named(world, tmp_path, monkeypatch):
    """A link to a file of root's is not read; the plan says so instead of nothing."""
    def change(root):
        env = root / V / ".env"
        env.unlink()
        env.symlink_to("/etc/hostname")
        _of_a_user(env)
        db = root / S / "imessage.db"
        db.symlink_to("/etc/hostname")
        _of_a_user(db)
    rc, out = _legacy(world, tmp_path, monkeypatch, change)
    assert rc == 0, out
    assert f"settings NOT read: {tmp_path}" in out and "imessage.db is a link" in out
    assert not (world[1] / "imessage.db").exists()


def test_the_check_before_the_move_refuses_what_the_restore_would(tmp_path, monkeypatch):
    root, home = tmp_path / "old", tmp_path / "home"
    (root / S).mkdir(parents=True)
    (root / W).mkdir()
    home.mkdir()
    monkeypatch.setattr(neo_restore.Source, "sysd", property(lambda s: tmp_path / "none"))
    c = sqlite3.connect(root / S / "state.db")
    c.execute("CREATE TABLE org_kv(key, value)")
    c.commit()
    c.close()
    new = (str(tmp_path / "data"), str(tmp_path / "opt"), getpass.getuser())
    neo_restore.check_legacy(str(root), str(home), None, *new)
    (root / W / "data").symlink_to(ROOTS)
    _of_a_user(root / W / "data")
    with pytest.raises(neo_restore.RestoreError, match="does not own"):
        neo_restore.check_legacy(str(root), str(home), None, *new)


# --- what the review of those fixes found -------------------------------------------

def _sides(db):
    return sorted(p.name for p in db.parent.iterdir() if p.name.startswith(db.name + "-"))


def _creds_of(tmp_path):
    return str(tmp_path / "old-box/srv/old-box/credentials")


def _check(world, tmp_path, creds=None):
    neo_restore.check_legacy(str(tmp_path / "old-box" / M), str(tmp_path / "old-box" / H),
                             creds or _creds_of(tmp_path), str(world[1]), str(tmp_path / "opt"), getpass.getuser())


@pytest.mark.parametrize("read", ["count", "copy"])
def test_a_neo_that_starts_meanwhile_loses_no_side_file(tmp_path, monkeypatch, read):
    """A side file deleted under an open database takes the rows written after it along."""
    db, neo = tmp_path / "state.db", []
    c = sqlite3.connect(db)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE other(k, v)")
    c.commit()
    c.close()
    connect = sqlite3.connect

    def then_neo_opens_it(conn):
        if not neo:
            neo.append(connect(db))
            neo[0].execute("SELECT count(*) FROM other").fetchone()
        return conn

    class Sqlite:
        def __getattr__(self, name):
            return getattr(sqlite3, name)

        def connect(self, name, **k):
            if name.endswith(".tmp"):
                then_neo_opens_it(None)
            return connect(name, **k)
    columns = neo_restore.text_columns
    monkeypatch.setattr(neo_restore, "text_columns", lambda conn: columns(then_neo_opens_it(conn)))
    monkeypatch.setattr(neo_restore, "sqlite3", Sqlite())
    if read == "count":
        assert neo_restore.db_path_counts(db, [("/a/", "/b/")]) == {}
    else:
        neo_restore._sqlite_copy(db, tmp_path / "copy.db")
    neo[0].execute("INSERT INTO other VALUES ('added', 'LIVE')")
    neo[0].commit()
    assert _added(db) == ["LIVE"]
    neo[0].close()


@pytest.mark.parametrize("linked", [False, True])
def test_a_dry_run_leaves_nothing_beside_a_database_at_rest(world, tmp_path, linked):
    assert _run(world, "--apply")[0] == 0
    db = world[1] / "state.db"
    if linked:
        (tmp_path / "disk").mkdir()
        db.rename(tmp_path / "disk/state.db")
        db.symlink_to(tmp_path / "disk/state.db")
        db = tmp_path / "disk/state.db"
    c = sqlite3.connect(db)
    c.execute("PRAGMA journal_mode=WAL")
    c.close()
    assert _sides(db) == [] and _run(world)[0] == 0 and _sides(db) == []


def test_a_side_file_that_is_a_link_makes_no_file_elsewhere(world, tmp_path, host, monkeypatch):
    for side in ("-wal", "-shm"):
        if (tmp_path / "old-box").exists():
            (tmp_path / "old-box").rename(tmp_path / "before")
        rc, _ = _legacy(world, tmp_path, monkeypatch, lambda r: (r / S / f"state.db{side}").symlink_to(host / "made"))
        assert rc == 3 and not (host / "made").exists()


def _creds_link(root, tmp_path, monkeypatch, more=()):
    """creds -> a folder of root's; the settings and the link are the old user's."""
    secret = tmp_path / "rootdir"
    secret.mkdir()
    (secret / "id_ed25519").write_text("ROOTKEY")
    (root / "creds").symlink_to(secret)
    (root / S / ".env").write_text(f"NEO_CREDS_DIR={root}/creds\n")
    monkeypatch.setattr(neo_restore.shutil, "copystat", lambda *a, **k: None)
    theirs = (root, root / S, root / "creds", root / S / ".env", root / S / "state.db")
    _owned(monkeypatch, {str(p): 4242 for p in theirs} | {str(secret): 987654, str(secret / "id_ed25519"): 987654})
    return secret


def test_the_advice_never_sends_the_admin_through_a_planted_link(world, tmp_path, monkeypatch, capsys):
    box = tmp_path / "old-box" / M
    rc, _ = _legacy(world, tmp_path, monkeypatch, lambda r: _creds_link(r, tmp_path, monkeypatch),
                    "--source-creds", str(box / "creds"))
    err = capsys.readouterr().err
    assert rc == 3 and f"--source-creds {tmp_path / 'rootdir'}" in err and "(987654)" in err
    assert not (world[1] / "credentials/id_ed25519").exists()


def test_the_real_folder_the_admin_names_is_copied(world, tmp_path, monkeypatch):
    rc, out = _legacy(world, tmp_path, monkeypatch, lambda r: _creds_link(r, tmp_path, monkeypatch),
                      "--source-creds", str(tmp_path / "rootdir"))
    assert rc == 0, out
    assert (world[1] / "credentials/id_ed25519").read_text() == "ROOTKEY"


def test_only_the_file_that_names_the_folder_vouches_for_it(tmp_path, monkeypatch):
    root, theirs = tmp_path / "old", tmp_path / "admin/keys"
    theirs.mkdir(parents=True)
    (root / S).mkdir(parents=True)
    (root / V).mkdir()
    (root / V / ".env").write_text("X=1\n")
    (root / S / ".env").write_text(f"NEO_CREDS_DIR={theirs}\n")
    monkeypatch.setattr(neo_restore.Source, "sysd", property(lambda s: tmp_path / "none"))
    owners = {str(theirs): 1000, str(root / V / ".env"): 1000, str(root / S / ".env"): 4242}
    with monkeypatch.context() as m:
        _owned(m, owners)
        with pytest.raises(neo_restore.RestoreError, match="--source-creds"):
            neo_restore.discover_src_creds(_old_box(root))
    _owned(monkeypatch, owners | {str(theirs): 4242})
    assert neo_restore.discover_src_creds(_old_box(root)) == str(theirs)


def test_a_restore_killed_in_its_migrations_can_be_run_again(world):
    pid = os.fork()
    if not pid:
        def die(t):
            c = sqlite3.connect(t.data / "state.db")
            c.execute("CREATE TABLE half_done(a)")
            c.commit()
            os._exit(9)
        try:
            _run(world, "--apply", migrate=die)
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    rc, out, ran = _run(world, "--apply")
    assert rc == 0 and ran and "a restore was stopped while" in out, out
    c = sqlite3.connect(world[1] / "state.db")
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name = 'half_done'").fetchall()
    c.close()
    kept = 0
    for p in (world[1] / "snapshots").rglob("*.pre-restore*"):
        if not p.is_file() or not p.read_bytes().startswith(b"SQLite format 3"):
            continue
        c = sqlite3.connect(p)
        kept += len(c.execute("SELECT 1 FROM sqlite_master WHERE name = 'half_done'").fetchall())
        c.close()
    assert kept == 1
    assert "migrating" not in json.loads((world[1] / "restore-applied.json").read_text())


@pytest.mark.parametrize("inside", [False, True])
def test_who_owns_the_folder_above_the_old_box_does_not_matter(tmp_path, monkeypatch, inside):
    """The admin named the old box. Only below it can the way be changed by someone else."""
    root, ws = tmp_path / "adminhome/old", tmp_path / "disk"
    (root / S).mkdir(parents=True)
    ws.mkdir()
    (root / S / "workspaces").symlink_to(ws)
    _owned(monkeypatch, {str(tmp_path / "adminhome"): 1000, str(root): 4242, str(root / S): 1000 if inside else 4242,
                         str(root / S / "workspaces"): 0, str(ws): 4242})
    assert _old_box(root).holds(root / S / "workspaces") is not inside


@pytest.mark.parametrize("what", ["file", "folder", "text", "database"])
def test_a_link_put_there_after_the_plan_is_not_followed(world, tmp_path, monkeypatch, host, capsys, what):
    """The old service user may be running still; it swaps something once root has looked."""
    ws = tmp_path / "old-box" / M / S / "workspaces/thread-web-abc"
    (host / "deep").write_text("ROOT ONLY")
    (host / "CLAUDE.md").write_text("ROOT ONLY")
    at = {"file": ws / "deep", "folder": ws / "sub", "text": ws / "CLAUDE.md",
          "database": ws.parents[1] / "state.db"}[what]
    if what == "database":
        c = sqlite3.connect(host / "secret.db")
        c.execute("CREATE TABLE other(k, v)")
        c.execute("INSERT INTO other VALUES ('added', 'ROOT ONLY')")
        c.commit()
        c.close()
        _owned(monkeypatch, {str(host / "secret.db"): 7})

    def change(root):
        if what == "folder":
            at.mkdir()
            (at / "deep").write_text("mine")
        elif what != "database":
            at.write_text("mine")
    check = neo_restore.refuse_links

    def swap(plan, snapdir):
        check(plan, snapdir)
        at.rename(f"{at}.away")
        at.symlink_to(host if what == "folder" else host / ("secret.db" if what == "database" else at.name))
        _of_a_user(at)
    monkeypatch.setattr(neo_restore, "refuse_links", swap)
    rc, _ = _legacy(world, tmp_path, monkeypatch, change)
    # A link in place of a file comes over as the link it is now.
    assert rc == (0 if what == "file" else 3) and bool(rc) == bool(capsys.readouterr().err)
    for p in world[1].rglob("*"):
        assert p.is_symlink() or not p.is_file() or b"ROOT ONLY" not in p.read_bytes(), p


def test_a_database_swapped_while_it_is_opened_is_not_copied(tmp_path):
    for n in ("a", "b"):
        c = sqlite3.connect(tmp_path / f"{n}.db")
        c.execute("CREATE TABLE t(a)")
        c.commit()
        c.close()
    with neo_restore._opened(tmp_path / "a.db") as held:
        neo_restore._sqlite_copy(tmp_path / "a.db", tmp_path / "out.db", held)
        with pytest.raises(neo_restore.RestoreError, match="replaced"):
            neo_restore._sqlite_copy(tmp_path / "b.db", tmp_path / "out2.db", held)
    assert (tmp_path / "out.db").exists() and not (tmp_path / "out2.db").exists()


@pytest.mark.parametrize("what", ["database", "jobs", "target", "snapshot", "folder", "pipe", "marker", "voice", "nothing"])
def test_the_check_before_the_move_sees_what_would_stop_the_restore(world, tmp_path, monkeypatch, host, what):
    data = world[1]

    def change(root):
        if what == "database":
            db = root / S / "state.db"
            db.rename(host / "far.db")
            db.symlink_to(host / "far.db")
            _owned(monkeypatch, {str(db): 1000, str(host / "far.db"): 4242})
        elif what == "jobs":
            old = {n: o for o, n in lm.HOME_DIRS}["jobs"]
            job = tmp_path / "old-box" / H / old / "j"
            job.mkdir(parents=True)
            (job / "log").write_text("x")
            (root / old).mkdir()
            (root / old / "j").symlink_to("k")
        elif what == "target":
            (data / "workspaces").rmdir()
            (data / "workspaces").symlink_to(host)
            _owned(monkeypatch, {str(host): 7})
        elif what == "snapshot":   # its name can be known beforehand
            (data / "snapshots").mkdir()
            sha = hashlib.sha256(f"legacy:{root}".encode()).hexdigest()
            (data / "snapshots" / f"restore-{sha[:12]}").symlink_to(host)
            _owned(monkeypatch, {str(host): 7})
        elif what == "pipe":
            os.mkfifo(data / "state.db-wal")
        elif what == "folder":
            (data / "state.db").unlink()
            (data / "state.db").mkdir()
        elif what == "marker":
            (data / "restore-applied.json").symlink_to(host / "x")
        elif what == "voice":
            (data / "voice").symlink_to(host)
            (data / "restore-applied.json").write_text(json.dumps({"dbs": {"voice/state.db": "x"}}))
        before = _snapshot(data)
        if what == "nothing":
            _check(world, tmp_path)
        else:
            with pytest.raises(neo_restore.RestoreError):
                _check(world, tmp_path)
        assert _snapshot(data) == before
        raise InterruptedError
    with pytest.raises(InterruptedError):
        _legacy(world, tmp_path, monkeypatch, change)


# --- what the third review found -----------------------------------------------------

@pytest.mark.parametrize("side", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("where", ["old box", "here"])
def test_no_pipe_beside_a_database_holds_root(world, tmp_path, monkeypatch, pipe, capsys, side, where):
    if where == "here":
        pipe(world[1] / f"state.db{side}")
    else:
        def look_first(root):
            pipe(root / S / f"state.db{side}")
            with pytest.raises(neo_restore.RestoreError, match="is not a file"):
                neo_restore._sqlite_copy(root / S / "state.db", tmp_path / "copy.db")
            with pytest.raises(neo_restore.RestoreError, match="is not a file"):
                _check(world, tmp_path)
    rc = (_run(world, "--apply") if where == "here" else _legacy(world, tmp_path, monkeypatch, look_first))[0]
    assert rc == 3 and "is not a file" in capsys.readouterr().err


@pytest.mark.parametrize("state", ["damaged", "locked"])
def test_the_move_reads_the_databases_before_it_stops_anything(world, tmp_path, monkeypatch, state):
    class Stop(Exception):
        pass

    def change(root):
        db = root / S / "state.db"
        if state == "damaged":
            raw = bytearray(db.read_bytes())
            raw[100:len(raw)] = b"\xff" * (len(raw) - 100)
            db.write_bytes(raw)
            with pytest.raises(neo_restore.RestoreError, match="state.db cannot be read"):
                _check(world, tmp_path)
        else:      # the old Neo is in the middle of a write; that is no reason to refuse
            def busy(*a):
                raise sqlite3.OperationalError("database is locked")
            monkeypatch.setattr(neo_restore, "db_path_counts", busy)
            _check(world, tmp_path)
        raise Stop
    with pytest.raises(Stop):
        _legacy(world, tmp_path, monkeypatch, change)


def test_a_database_on_a_disk_that_cannot_be_written_is_copied(tmp_path, monkeypatch):
    disk = tmp_path / "disk"
    disk.mkdir()
    c = sqlite3.connect(disk / "state.db")
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE other(k, v)")
    c.execute("INSERT INTO other VALUES ('added', 'kept')")
    c.commit()
    c.close()
    vfs, asked, connect = os.statvfs, [], sqlite3.connect

    class Vfs:
        f_flag = os.ST_RDONLY
    monkeypatch.setattr(neo_restore.os, "statvfs", lambda p: Vfs if disk in Path(p).parents else vfs(p))

    class Sqlite:
        def __getattr__(self, name):
            return getattr(sqlite3, name)

        def connect(self, name, **k):
            asked.append(name)
            return connect(name, **k)
    monkeypatch.setattr(neo_restore, "sqlite3", Sqlite())
    neo_restore._sqlite_copy(disk / "state.db", tmp_path / "copy.db")
    assert _added(tmp_path / "copy.db") == ["kept"] and asked[0].endswith("immutable=1")
    c = connect(disk / "state.db")            # rows that are only beside it are never passed over
    c.execute("INSERT INTO other VALUES ('added', 'later')")
    c.commit()
    neo_restore._sqlite_copy(disk / "state.db", tmp_path / "copy.db")
    c.close()
    assert _added(tmp_path / "copy.db") == ["kept", "later"]


def test_side_files_on_a_disk_that_cannot_be_written_are_named(tmp_path, monkeypatch):
    """SQLite says only "unable to open database file"; what to do about it has to be said."""
    live, disk = tmp_path / "live", tmp_path / "disk"
    live.mkdir()
    disk.mkdir()
    c = sqlite3.connect(live / "state.db")
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE other(k, v)")
    c.commit()
    for n in ("state.db", "state.db-wal"):     # no -shm: it cannot be made there either
        shutil.copy(live / n, disk / n)
    c.close()
    vfs = os.statvfs

    class Vfs:
        f_flag = os.ST_RDONLY
    monkeypatch.setattr(neo_restore.os, "statvfs", lambda p: Vfs if disk in Path(p).parents else vfs(p))
    disk.chmod(0o555)
    try:
        with pytest.raises(neo_restore.RestoreError, match="disk is read-only. Copy its folder"):
            neo_restore._sqlite_copy(disk / "state.db", tmp_path / "copy.db")
    finally:
        disk.chmod(0o755)


def test_the_restore_command_names_side_files_on_a_read_only_disk(world, tmp_path, monkeypatch, capsys):
    """The plan reads the database before anything is copied, so it has to say it too."""
    old = tmp_path / "old-disk" / "neo"
    old.mkdir(parents=True)
    with tarfile.open(world[0]) as t:
        t.extractall(old, filter="tar")
    folder = old / M / S
    live = tmp_path / "live.db"
    shutil.copy(folder / "state.db", live)
    c = sqlite3.connect(live)
    c.execute("INSERT INTO other VALUES ('added', 'later')")
    c.commit()
    for n in ("", "-wal"):
        shutil.copy(f"{live}{n}", f"{folder / 'state.db'}{n}")
    c.close()
    vfs = os.statvfs

    class Vfs:
        f_flag = os.ST_RDONLY
    monkeypatch.setattr(neo_restore.os, "statvfs", lambda p: Vfs if old in Path(p).parents else vfs(p))
    folder.chmod(0o555)
    try:
        rc = neo_restore.main(["--from-legacy", str(old / M), "--old-home", str(old / H), "--data", str(world[1]),
                               "--etc", str(world[2]), "--service-user", getpass.getuser()],
                              units_active=lambda: [])
    finally:
        folder.chmod(0o755)
    said = "".join(capsys.readouterr())
    assert rc and "its disk is read-only. Copy its folder to a disk that can be written" in said, said


def test_a_form_feed_in_the_settings_file_makes_no_setting(world):
    arch, data, etc = world
    envf = etc / "neo.env"
    envf.write_text(envf.read_text() + "OTHER=a\x0cLD_PRELOAD=/tmp/x\n")
    assert _run(world, "--apply")[0] == 0
    assert "\nLD_PRELOAD" not in envf.read_text() and "OTHER=a\x0cLD_PRELOAD=/tmp/x\n" in envf.read_text()


def test_folders_given_from_here_are_written_down_in_full(world, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    t = neo_restore.Target.resolve("var-lib-neo", "etc-neo", "code", "creds", "apps", getpass.getuser())
    assert [str(p) for p in (t.data, t.etc, t.code, t.creds, t.apps)] == [
        str(tmp_path / n) for n in ("var-lib-neo", "etc-neo", "code", "creds", "apps")]
    assert _run((world[0], "var-lib-neo", "etc-neo"), "--apply")[0] == 0
    assert _run(world)[1].count("already restored")


def test_another_backup_does_not_replace_what_a_killed_restore_left(world, tmp_path, capsys):
    """Only the backup whose restore was killed may start over without asking."""
    pid = os.fork()
    if not pid:
        def die(t):
            c = sqlite3.connect(t.data / "state.db")
            c.execute("INSERT INTO other VALUES ('added', 'LIVE')")
            c.commit()
            os._exit(9)
        try:
            _run(world, "--apply", migrate=die)
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    other = _pack(world, tmp_path, lambda s: _more_rows(s / M / S / "state.db"), "other")
    assert _run(other, "--apply")[0] == 3
    assert "live data" in capsys.readouterr().err and "LIVE" in _added(world[1] / "state.db")
    assert _run(world, "--apply")[0] == 0


def test_what_a_killed_restore_unpacked_is_named(world, tmp_path):
    left = world[1] / ".restore-stage-ab_cd12x"
    left.mkdir()
    for n in (".restore-stage-\x1b[2Jabcd", ".restore-stage-mine"):
        (world[1] / n).mkdir()
    (world[1] / ".restore-stage-abcdefgh").symlink_to(tmp_path)
    for extra in ((), ("--apply",)):
        rc, out, _ = _run(world, *extra)
        assert rc == 0 and out.count("credentials included") == 1 and f"sudo rm -rf {left}\n" in out, out
    assert left.is_dir()


# --- no such user --------------------------------------------------------------------

def test_as_root_without_the_service_user_nothing_is_changed(world, monkeypatch, capsys):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    before = _snapshot(world[1])
    rc, _, migrated = _run(world, "--apply", "--service-user", "neo-no-such-user")
    err = capsys.readouterr().err
    assert rc == 3 and "there is no user 'neo-no-such-user'" in err and "--service-user" in err
    assert _snapshot(world[1]) == before and migrated == []


def test_a_dry_run_says_that_the_service_user_is_missing(world):
    rc, out, _ = _run(world, "--service-user", "neo-no-such-user")
    assert rc == 0 and "'neo-no-such-user' does not exist" in out


@pytest.mark.parametrize("there", [True, False], ids=["to a folder", "to nothing"])
def test_the_early_check_refuses_a_link_before_the_user_exists(world, tmp_path, monkeypatch, host, there):
    data = world[1]

    def change(root):
        (data / "workspaces").rmdir()
        (data / "workspaces").symlink_to(host if there else host / "nothing")
        with pytest.raises(neo_restore.RestoreError, match="link"):
            neo_restore.check_legacy(str(root), str(tmp_path / "old-box" / H), _creds_of(tmp_path),
                                     str(data), str(tmp_path / "opt"), "neo-no-such-user")
        raise InterruptedError
    with pytest.raises(InterruptedError):
        _legacy(world, tmp_path, monkeypatch, change)


# --- settings that neo.env may not hold -------------------------------------------

def _systemd_reads(text):
    """systemd's own rules for an EnvironmentFile (load_env_file), shortened."""
    out, i, n = {}, 0, len(text)
    while i < n:
        if text[i] in " \t\r\n":
            i += 1
            continue
        if text[i] in "#;":
            i = text.find("\n", i) % (n + 1)
            continue
        eq, nl = text.find("=", i), text.find("\n", i) % (n + 1)
        if not i < eq < nl:
            i = nl
            continue
        key, v, i, q = text[i:eq].strip(), "", eq + 1, ""
        bare = False
        while i < n and (q or text[i] != "\n"):
            c = text[i]
            if q == "'" and c != "'":
                v += c
            elif c == "\\":
                i += 1
                d = text[i] if i < n else ""
                v += "" if d == "\n" else c + d if q and d not in '"\\`$' else d
            elif q:
                q, v = ("", v) if c == q else (q, v + c)
            elif c in "'\"" and not bare:
                q = c
            elif c not in " \t" or bare:
                bare, v = True, v + c
            i += 1
        out[key] = v.rstrip(" \t") if bare else v
    return out


def _readers(path):
    text = path.read_text()
    yield "systemd", _systemd_reads(text)
    from neo.install.neo_update import read_env_file
    yield "updater", read_env_file(path)
    yield "restore", neo_restore.parse_env(text)
    r = subprocess.run(["bash", "-c", 'set -a; . "$0"; exec env -0', str(path)], capture_output=True, text=True)
    assert not r.stderr, r.stderr
    yield "shell", dict(x.split("=", 1) for x in r.stdout.split("\0") if x)
    sys.path.insert(0, str(Path(neo_restore.__file__).parent))
    import cron_port
    lay = cron_port.Layout(OLD, OLD_HOME)
    lay.etc = str(path.parent)
    own = neo_restore.parse_env(text)       # the wrapper names these two itself
    lay.data, lay.code = own["NEO_DATA"], own["NEO_HOME"]
    w = path.parent / "cron-env"
    w.write_text(cron_port.wrapper_source(lay))
    r = subprocess.run([sys.executable, "-I", str(w), "/usr/bin/env", "-0"], capture_output=True, text=True, check=True)
    yield "cron", dict(x.split("=", 1) for x in r.stdout.split("\0") if x)


GOOD = {r'ACME_PEM_TOKEN="-----BEGIN KEY-----\nabc+/=\n-----END KEY-----\n"':
            r"-----BEGIN KEY-----\nabc+/=\n-----END KEY-----\n",
        r"ACME_BACK_TOKEN='a\b'": r"a\b",
        r'ACME_ESC_TOKEN="a\"b\$c"': 'a"b$c',
        'ACME_HASH_TOKEN="a #b $(id) `id` ;c"': "a #b $(id) `id` ;c",
        "ACME_NOTE_TOKEN='v w'   # a remark": "v w",
        'ACME_APOS_TOKEN="it\'s here"': "it's here",
        "ACME_PLAIN_TOKEN=a:b/c,d=e": "a:b/c,d=e",
        "ACME_SPACES_TOKEN=one two": "one two"}


def test_quoted_settings_come_back_the_same_for_every_reader(world, tmp_path):
    w = _hard(world, tmp_path, bodies={f"{M}/{W}/.env": "\n".join(GOOD).encode() + b"\n"})
    rc, out, _ = _run(w, "--apply")
    assert rc == 0, out
    for who, env in _readers(w[2] / "neo.env"):
        for line, want in GOOD.items():
            assert env.get(line.split("=")[0]) == want, (who, line)
        assert env["VULCAN_SESSION_SECRET"] == "fresh-box-secret", who
    assert "NOTHING TO DO" in _run(w)[1]


BAD = {"several lines": 'ACME_BAD_TOKEN="-----BEGIN\nsEcr3t\n-----END"',
       "never closed": 'ACME_BAD_TOKEN="sEcr3t',
       "text after it": 'ACME_BAD_TOKEN="sEcr3t"def"',
       "backslash at the end": "ACME_BAD_TOKEN=sEcr3t\\",
       "backslash": r"ACME_BAD_TOKEN=a\b",
       "both quotes": "ACME_BAD_TOKEN=\"it's \\\"x\\\"\"",
       "a line separator": 'ACME_BAD_TOKEN="a\x0bLD_PRELOAD=/tmp/x"'}


@pytest.mark.parametrize("bad", BAD.values(), ids=BAD)
@pytest.mark.parametrize("name", ["ACME_BAD_TOKEN", "ECHO_MAILBOX"])       # new, and a placeholder in the middle
def test_a_setting_that_neo_env_cannot_hold_is_named_and_takes_nothing_with_it(world, tmp_path, bad, name):
    body = "ACME_BEFORE_TOKEN=1\n" + bad.replace("ACME_BAD_TOKEN", name) + "\nACME_AFTER_TOKEN=2\n"
    # the web app's file is read after the bot's, where ECHO_MAILBOX has a good value
    w = _hard(world, tmp_path, bodies={f"{M}/{W}/.env": body.encode()})
    if name == "ECHO_MAILBOX":
        arch = tmp_path / "without.tar.gz"
        with tarfile.open(w[0]) as src, tarfile.open(arch, "w:gz") as dst:
            for m in src.getmembers():
                if m.name != f"{M}/{S}/.env":
                    dst.addfile(m, src.extractfile(m) if m.isfile() else None)
        w = arch, w[1], w[2]
    before = _systemd_reads((w[2] / "neo.env").read_text())
    if name != "ECHO_MAILBOX":
        before["ECHO_MAILBOX"] = "neo@example.com"      # filled in from the bot's file
    rc, out, _ = _run(w, "--apply")
    assert rc == 0, out
    assert f"{name} was not taken over" in out and "BEGIN" not in out and "sEcr3t" not in out
    for who, env in _readers(w[2] / "neo.env"):
        assert env["ACME_BEFORE_TOKEN"] == "1" and env["ACME_AFTER_TOKEN"] == "2", who
        assert {k: env.get(k) for k in before} == before, who
        assert "ACME_BAD_TOKEN" not in env and "LD_PRELOAD" not in env, who


@pytest.mark.parametrize("name", ["NEO_HEALTH_TIMEOUT", "NEO_HEALTH_URL", "NEO_SPA_URL", "NEO_UPDATE_DRAIN_SECS",
                                  "NEO_LOCAL_LOCK_WAIT_SECS", "NEO_PROGRESS_STALE_SECS", "NEO_SMOKE_SETTLE_SECS",
                                  "NEO_OS_SECURITY_TIMEOUT", "NEO_REBOOT_MIN_UPTIME_SECS"])
def test_the_updaters_own_settings_are_not_carried_over(world, tmp_path, name):
    w = _hard(world, tmp_path, bodies={f"{M}/{W}/.env": f"{name}=x\n".encode()})
    rc, out, _ = _run(w, "--apply")
    assert rc == 0 and f"{name} was not taken over" in out
    assert name not in (w[2] / "neo.env").read_text()


def test_only_a_line_break_ends_a_line_of_neo_env(tmp_path):
    from neo.install import neo_update
    f = tmp_path / "neo.env"
    for c in "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029":
        f.write_text(f"NEO_A=x{c}LD_PRELOAD=/tmp/x.so{c}VULCAN_ENV=dev\nNEO_B=1\n")
        for read in (neo_update.read_env_file, lambda p: neo_restore.parse_env(p.read_text())):
            got = read(f)
            assert set(got) == {"NEO_A", "NEO_B"}, (repr(c), got)


def test_a_line_in_neo_env_is_not_split_by_a_restore(world, tmp_path):
    w = _hard(world, tmp_path, bodies={f"{M}/{W}/.env": b"ACME_NEW_TOKEN=1\n"})
    f = w[2] / "neo.env"
    f.write_text(f.read_text() + "NEO_ODD=x\x0cLD_PRELOAD=/tmp/x.so\n")
    odd = w[0].with_name("odd\nLD_AUDIT=x.so\n.tar.gz")
    w[0].rename(odd)
    rc, out, _ = _run((odd, w[1], w[2]), "--apply")
    assert rc == 0, out
    env = _systemd_reads(f.read_text())
    assert env["ACME_NEW_TOKEN"] == "1" and "LD_PRELOAD" not in env and "LD_AUDIT" not in env


def test_a_setting_in_an_old_unit_file_is_right_or_named():
    unclear = set()
    got = neo_restore.parse_dropin("""[Service]
Environment=A=1 "B=two words" 'C=x y' D=50%%
Environment="E=a\\"b" 'F="q"' G=a%b H="a b" I=a\\\\b
Environment=J=last E=second "K=a"b
Environment=L=1 \\
  M=2
""", unclear)
    assert got == {"A": "1", "B": "two words", "C": "x y", "D": "50%", "J": "last", "L": "1", "M": "2"}
    assert unclear == set("EFGHIK")


def test_an_unclear_unit_setting_is_named_by_the_restore(world, tmp_path):
    w = _hard(world, tmp_path, bodies={DROPIN: b"[Service]\nEnvironment='ACME_ODD_TOKEN=\"sEcr3t\"'\nEnvironment=ACME_OK_TOKEN=1\n"})
    rc, out, _ = _run(w, "--apply")
    env = _systemd_reads((w[2] / "neo.env").read_text())
    assert rc == 0 and "ACME_ODD_TOKEN was not taken over" in out and "sEcr3t" not in out
    assert env["ACME_OK_TOKEN"] == "1" and "ACME_ODD_TOKEN" not in env


PEM = ["-----BEGIN KEY-----", "MIIsEcr3tAAAAAAAAAAAAAAAA", "sEcr3tNameOfAFragment=", "sEcr3tAb==",
       "-----END KEY-----"]


@pytest.mark.parametrize("bad", [
    "ACME_BAD_TOKEN=" + "\n".join(PEM), 'ACME_BAD_TOKEN="' + "\n".join(PEM), "ACME_BAD_TOKEN=\n" + "\n".join(PEM),
    "ACME_BAD_TOKEN=" + "\n".join([PEM[0], "", *PEM[1:]]), "ACME_BAD_TOKEN=" + "\n".join(PEM[1:4]),
    "ACME_BAD_TOKEN=" + "\n".join(PEM[:4]), 'ACME_BAD_TOKEN={\n "k": "sEcr3t=x",\n}', "ACME_BAD_TOKEN=sEcr3t\rsEcr3t2",
    "ACME_BAD_TOKEN=ok\nACME_BAD_TOKEN=" + "\n".join(PEM)],
    ids=["key block", "quote never closed", "starts on the next line", "blank line in it", "no first line",
         "no last line", "json", "lone CR", "set twice"])
def test_a_secret_over_several_lines_is_named_whole(world, tmp_path, bad):
    """Its later lines can end in "=": such a piece was taken over, and shown, as a setting's name."""
    body = "ACME_BEFORE_TOKEN=1\n" + bad + "\nACME_AFTER_TOKEN=2\nACME_EMPTY_TOKEN=\n"
    w = _hard(world, tmp_path, bodies={f"{M}/{W}/.env": body.encode()})
    rc, out, _ = _run(w, "--apply")
    text = (w[2] / "neo.env").read_text()
    assert rc == 0 and "ACME_BAD_TOKEN was not taken over" in out
    assert "sEcr3t" not in out + text and "ACME_BAD_TOKEN" not in text
    env = _systemd_reads(text)
    assert env["ACME_BEFORE_TOKEN"] == "1" and env["ACME_AFTER_TOKEN"] == "2" and env["ACME_EMPTY_TOKEN"] == ""


def test_the_short_last_line_of_a_wrapped_value_is_no_setting():
    unclear = set()
    text = "A=1\nTOKEN=c0VjcjN0c0VjcjN0c0VjcjN0\nZm9vYmFyCg=\nNEXT_ONE=\nB=2\n"
    assert neo_restore.parse_env(text, unclear) == {"A": "1", "NEXT_ONE": "", "B": "2"}
    assert unclear == {"TOKEN"}


def test_an_unclear_setting_that_could_run_as_root_is_named(world, tmp_path):
    w = _hard(world, tmp_path, bodies={f"{M}/{W}/.env": b"LD_PRELOAD='/x/sEcr3t.so\nACME_AFTER_TOKEN=2\n"})
    rc, out, _ = _run(w, "--apply")
    assert rc == 0 and "LD_PRELOAD was not taken over" in out and "sEcr3t" not in out
    assert "LD_PRELOAD" not in (w[2] / "neo.env").read_text()


def test_the_last_of_two_lines_for_one_setting_counts():
    """As for systemd and the app itself."""
    unclear = set()
    assert neo_restore.parse_env("A=1\nA=2\nB='x\nB=3\nC=4\nC='x\n", unclear) == {"A": "2", "B": "3"}
    assert unclear == {"C"}


def _app_reads(path):
    """What Neo's own code gets from the file when systemd did not hand it over."""
    code = ("import json, os; from neo.core import paths; from neo.domain import sms_setup as s; "
            "paths.load_env(); print(json.dumps([dict(os.environ), s._creds()]))")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env={
        "PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO), "NEO_ENV_FILE": str(path), "NEO_DATA": str(path.parent)})
    return json.loads(r.stdout)


def test_the_app_reads_neo_env_as_systemd_does(tmp_path):
    f = tmp_path / "x.env"
    f.write_text("ACME_A_TOKEN=one\nACME_B_TOKEN='x${ACME_A_TOKEN}y'\nTWILIO_ACCOUNT_SID='${ACME_A_TOKEN}'\nTWILIO_AUTH_TOKEN='t${ACME_A_TOKEN}'\n")
    env, twilio = _app_reads(f)
    assert env["ACME_B_TOKEN"] == "x${ACME_A_TOKEN}y" and twilio == ["${ACME_A_TOKEN}", "t${ACME_A_TOKEN}"]


@pytest.mark.parametrize("value", ["a b\\", "a${HOME}b", "${X:-y}"])
def test_a_value_the_app_would_read_otherwise_is_not_written(value):
    assert neo_restore.env_text(value) is None


def test_a_setting_built_from_another_is_named(world, tmp_path):
    w = _hard(world, tmp_path, bodies={f"{M}/{W}/.env": b"ACME_A_TOKEN=1\nACME_BAD_TOKEN=${ACME_A_TOKEN}x\nACME_OK_TOKEN=$5\n"})
    rc, out, _ = _run(w, "--apply")
    env = _systemd_reads((w[2] / "neo.env").read_text())
    assert rc == 0 and "ACME_BAD_TOKEN was not taken over" in out and "ACME_BAD_TOKEN" not in env and env["ACME_OK_TOKEN"] == "$5"


def test_a_neo_env_with_bytes_that_are_no_text_is_kept(world, tmp_path):
    w = _hard(world, tmp_path, bodies={f"{M}/{W}/.env": b"ACME_NEW_TOKEN=1\n"})
    f = w[2] / "neo.env"
    f.write_bytes(f.read_bytes() + b"ACME_ODD_TOKEN=a\xffb\n")
    rc, out, _ = _run(w, "--apply")
    assert rc == 0, out
    assert b"\nACME_ODD_TOKEN=a\xffb\n" in f.read_bytes() and b"\nACME_NEW_TOKEN=1\n" in f.read_bytes()


def test_a_placeholder_that_is_there_twice_is_filled_twice(world, tmp_path):
    w = _hard(world, tmp_path, bodies={f"{M}/{W}/.env": b"ACME_TWICE_TOKEN=new\n"})
    f = w[2] / "neo.env"
    f.write_text(f.read_text() + "ACME_TWICE_TOKEN=\nACME_TWICE_TOKEN=\n")
    assert _run(w, "--apply")[0] == 0
    assert _systemd_reads(f.read_text())["ACME_TWICE_TOKEN"] == "new"


def test_bytes_that_are_no_text_are_named_not_changed():
    assert neo_restore.env_text(b"ab\xffc".decode(errors="replace")) is None


@pytest.mark.parametrize("value", ["x", "", "-5", "1e3", "nan", "99999999999", "'150", "0"])
def test_a_setting_that_is_no_number_does_not_stop_the_updater(tmp_path, value):
    """It reads them while it starts, so one bad line kept every update and recovery away."""
    names = {"NEO_HEALTH_TIMEOUT": 150, "NEO_UPDATE_DRAIN_SECS": 300, "NEO_LOCAL_LOCK_WAIT_SECS": 1800,
             "NEO_PROGRESS_STALE_SECS": 7200, "NEO_OS_SECURITY_TIMEOUT": 1800, "NEO_REBOOT_MIN_UPTIME_SECS": 1800}
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import neo_update as u; "
            "print(u.HEALTH_TIMEOUT, u.DRAIN_SECS, u.LOCAL_LOCK_WAIT_SECS, u.PROGRESS_STALE_SECS, "
            "u.OS_SECURITY_TIMEOUT, u.REBOOT_MIN_UPTIME_SECS)")
    r = subprocess.run([sys.executable, "-I", "-c", code, str(Path(neo_restore.__file__).parent)],
                       env={"PATH": "/usr/bin:/bin", **dict.fromkeys(names, value)}, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    if value == "0":                    # no waiting is a choice; no time to come up undoes every update
        assert r.stdout.split() == ["150", *["0"] * (len(names) - 1)]
        return
    assert r.stdout.split() == [str(v) for v in names.values()]


@pytest.mark.parametrize("token,tail", [("abcd-efghijklmnopqrstuvwx", "Zm9v"), ("abcd_efghijklmnopqrstuvwx", "a_9vQx0"),
                                        ("abcdefghijklmnopqrstuvwx", "AB9")])
def test_a_token_cut_over_two_lines_is_left_out(token, tail):
    bad = set()
    assert neo_restore.parse_env(f"TOK={token}\n{tail}=\nNEXT=1\n", bad) == {"NEXT": "1"}
    assert bad == {"TOK"}


@pytest.mark.parametrize("name", ["smtp_host", "no_proxy", "api_url", "API_KEY", "debug"])
def test_an_empty_setting_after_a_token_is_no_piece_of_it(name):
    bad = set()
    got = neo_restore.parse_env(f"API_TOKEN=abcdefghijklmnop1234\n{name}=\n", bad)
    assert got == {"API_TOKEN": "abcdefghijklmnop1234", name: ""} and not bad


def test_the_old_home_is_found_on_the_disk_not_built_in(tmp_path, monkeypatch):
    import types
    def homes(*names):
        ps = []
        for n in names:
            (tmp_path / n).mkdir(exist_ok=True)
            ps.append(types.SimpleNamespace(pw_dir=str(tmp_path / n)))
        monkeypatch.setattr(neo_restore.pwd, "getpwall", lambda: ps)
    homes("ann", "blair")
    assert neo_restore._legacy_home(OLD, None) is None
    (tmp_path / "blair" / lm.HOME_MARKERS[0]).mkdir(parents=True)
    assert neo_restore._legacy_home(OLD, None) == str(tmp_path / "blair")
    (tmp_path / "ann" / lm.HOME_MARKERS[0]).mkdir(parents=True)
    with pytest.raises(neo_restore.RestoreError, match="--old-home"):
        neo_restore._legacy_home(OLD, None)
    assert neo_restore._legacy_home(OLD, str(tmp_path / "ann")) == str(tmp_path / "ann")
