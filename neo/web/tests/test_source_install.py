"""Invite-free source install (job oss-ready).

A stranger who cloned the repo onto their server runs ONE command,
`neo/install/source_install.py`. These tests pin what makes that honest:

  * it hands install.sh `--artifact` + `--pubkey` and nothing from the invited
    path, so install.sh's signature checks run exactly as before;
  * it refuses invite/feed/artifact/pubkey flags (they would make the
    provenance statement false);
  * it never re-keys a server that already trusts a publisher's key;
  * it never writes the key inside the source tree or world-readable;
  * the result is recorded as NOT publisher-verified.

No root, network, npm or real install: every command goes through a fake runner.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))
pytest.importorskip("cryptography")
from neo.install import source_install as si  # noqa: E402


class FakeRun:
    """Records every command. A build "produces" the release file."""

    def __init__(self, fail_on: str | None = None):
        self.calls: list[list[str]] = []
        self.fail_on = fail_on

    def __call__(self, cmd, **kw):
        cmd = [str(c) for c in cmd]
        self.calls.append(cmd)
        if self.fail_on and self.fail_on in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 3, "", "boom")
        if "keygen" in cmd:  # make a real key pair so the fingerprint is real
            from neo.release import signing
            signing.generate_keypair(cmd[cmd.index("--out") + 1])
        if "build" in cmd and "--from-dir" in cmd:
            out = Path(cmd[cmd.index("--out") + 1])
            v = cmd[cmd.index("--version") + 1]
            (out / f"neo-{v}.tar.zst").write_bytes(b"x")
            (out / f"neo-{v}.tar.zst.sig").write_bytes(b"x")
        return subprocess.CompletedProcess(cmd, 0, "" if cmd[0] == "git" else "v20.1.0\n", "")


@pytest.fixture()
def tree(tmp_path):
    t = tmp_path / "src"
    (t / "tools").mkdir(parents=True)
    (t / "web" / "node_modules").mkdir(parents=True)
    (t / "web" / "package.json").write_text("{}")
    (t / "tools" / "neo_release.py").write_text("")
    (t / "neo" / "install").mkdir(parents=True)
    return t


@pytest.fixture()
def boxes(tmp_path, monkeypatch):
    monkeypatch.setattr(si, "preflight", lambda tree: [])
    # These run as an ordinary user, who may be the one Neo runs as and owns the checkout.
    monkeypatch.setattr(si, "service_user_can_write", lambda *a, **k: None)
    etc, prefix, work = tmp_path / "etc", tmp_path / "opt", tmp_path / "var-tmp"
    work.mkdir()
    return etc, prefix, work


def go(argv, tree, boxes, run, today="2026.12.24"):
    etc, prefix, work = boxes
    out = io.StringIO()
    rc = si.main(["--etc", str(etc), "--prefix", str(prefix), *argv], run=run, tree=tree,
                 today=today, out=out, euid=0, workroot=str(work))
    return rc, out.getvalue()


def install_call(run):
    return next(c for c in run.calls if c[0] == "bash")


def test_hands_install_sh_an_artifact_and_a_pubkey_and_no_invite(tree, boxes):
    run = FakeRun()
    rc, out = go(["--admin-email", "me@mybox.localdomain", "--domain", "neo.example.org"], tree, boxes, run)
    assert rc == 0, out
    c = install_call(run)
    assert "--artifact" in c and "--pubkey" in c
    assert c[c.index("--pubkey") + 1].endswith("source-signing/publisher.pub")
    assert c[c.index("--artifact") + 1].endswith("neo-2026.12.24.1.tar.zst")
    for bad in ("--invite", "--feed", "--unsigned", "--skip-verify"):
        assert bad not in c
    assert c[c.index("--admin-email") + 1] == "me@mybox.localdomain"
    build = next(c for c in run.calls if "build" in c)
    # packages left by an earlier install are not trusted to fit the code just pulled
    npm = next(c for c in run.calls if c[:2] == ["npm", "ci"])
    assert (tree / "web" / "node_modules").is_dir() and run.calls.index(npm) < run.calls.index(build)
    assert "--key" in build and "--unsigned" not in build and build[build.index("--spa") + 1] == "build"


@pytest.mark.parametrize("flag", ["--invite", "--invite-file", "--feed", "--artifact", "--pubkey"])
def test_managed_path_flags_are_refused(tree, boxes, flag):
    run = FakeRun()
    rc, out = go(["--", flag, "x"], tree, boxes, run)
    assert rc == 2 and "not allowed" in out
    assert run.calls == []


def test_refuses_a_server_that_already_trusts_a_publisher(tree, boxes):
    etc, _, _ = boxes
    etc.mkdir()
    (etc / "publisher.pub").write_text("-----BEGIN PUBLIC KEY-----\nsomeone-elses\n")
    run = FakeRun()
    rc, out = go(["--admin-email", "me@mybox.localdomain"], tree, boxes, run)
    assert rc == 1 and "different publisher key" in out
    assert not any(c[0] == "bash" for c in run.calls)


def test_provenance_says_not_publisher_verified(tree, boxes):
    etc, _, _ = boxes
    rc, out = go(["--admin-email", "me@mybox.localdomain"], tree, boxes, FakeRun())
    assert rc == 0
    prov = json.loads((etc / "install-provenance.json").read_text())
    assert prov["kind"] == "source" and prov["verified_by_publisher"] is False
    assert prov["key_fingerprint"].startswith("ed25519:")
    assert "NOT a publisher-verified release" in out


def test_no_provenance_when_the_install_fails(tree, boxes):
    etc, _, _ = boxes
    rc, out = go(["--admin-email", "me@mybox.localdomain"], tree, boxes, FakeRun(fail_on="install.sh"))
    assert rc == 3
    assert not (etc / "install-provenance.json").exists()


def test_key_is_private_and_reused_on_the_next_run(tree, boxes):
    etc, _, _ = boxes
    go(["--admin-email", "me@mybox.localdomain"], tree, boxes, FakeRun())
    key = etc / "source-signing" / "publisher.key"
    assert key.stat().st_mode & 0o777 == 0o600
    assert (etc / "source-signing").stat().st_mode & 0o777 == 0o700
    before = key.read_bytes()
    run2 = FakeRun()
    go(["--admin-email", "me@mybox.localdomain"], tree, boxes, run2)
    assert key.read_bytes() == before
    assert not any("keygen" in c for c in run2.calls)


def test_world_readable_key_is_refused(tree, boxes):
    etc, _, _ = boxes
    go(["--admin-email", "me@mybox.localdomain"], tree, boxes, FakeRun())
    os.chmod(etc / "source-signing" / "publisher.key", 0o644)
    rc, out = go(["--admin-email", "me@mybox.localdomain"], tree, boxes, FakeRun())
    assert rc == 1 and "readable by others" in out


def test_key_directory_inside_the_source_tree_is_refused(tree, boxes):
    rc, out = go(["--keydir", str(tree / "keys")], tree, boxes, FakeRun())
    assert rc == 1 and "inside the source tree" in out


def test_version_counts_past_what_is_installed():
    assert si.next_source_version([], "2026.12.24") == "2026.12.24.1"
    assert si.next_source_version(["2026.12.24.1", "2026.12.24.2"], "2026.12.24") == "2026.12.24.3"
    assert si.next_source_version(["2026.12.20.9"], "2026.12.24") == "2026.12.24.1"
    # clock moved back: stay above the installed release so the updater never sees a downgrade
    assert si.next_source_version(["2026.12.30.4"], "2026.12.24") == "2026.12.30.5"
    assert si.next_source_version(["junk", "2026.12.24.1+local.2"], "2026.12.24") == "2026.12.24.1"


def test_plan_needs_no_root_and_changes_nothing(tree, boxes):
    etc, _, work = boxes
    run = FakeRun()
    out = io.StringIO()
    rc = si.main(["--plan", "--etc", str(etc), "--prefix", str(boxes[1])], run=run, tree=tree,
                 out=out, euid=1000, workroot=str(work))
    assert rc == 0 and "would run:" in out.getvalue()
    assert run.calls == [] and not etc.exists()


def test_non_root_without_plan_is_refused(tree, boxes):
    out = io.StringIO()
    rc = si.main(["--etc", str(boxes[0])], run=FakeRun(), tree=tree, out=out, euid=1000)
    assert rc == 1 and "run as root" in out.getvalue()


def test_a_gz_release_is_found_when_zstd_is_missing(tree, tmp_path):
    (tmp_path / "neo-2026.12.24.1.tar.gz").write_bytes(b"x")
    (tmp_path / "neo-2026.12.24.1.tar.gz.sig").write_bytes(b"x")
    assert si.find_artifact(tmp_path, "2026.12.24.1").name == "neo-2026.12.24.1.tar.gz"


def test_node_too_old_is_reported_with_the_fix(tree):
    class R:
        stdout = "v18.19.1\n"
    probs = si.preflight(tree, which=lambda n: "/usr/bin/" + n, run=lambda *a, **k: R())
    assert any("too old" in p for p in probs)
    assert any("nodesource" in p.lower() for p in si.preflight(tree, which=lambda n: None))


# ---- the front door a stranger reads -------------------------------------

README = (REPO_ROOT / "README.md").read_text()
GUIDE = (REPO_ROOT / "docs" / "SELF-HOST.md").read_text()


def test_readme_quickstart_is_invite_free_and_complete():
    q = README[README.index("## Install"):README.index("## Layout")]
    assert "source_install.py" in q and "neo-setup link" in q
    assert "--invite" not in q and "--feed" not in q
    for need in ("Ubuntu 24.04", "4 GB", "Node.js 20", "API key"):
        assert need in q
    assert "not prove who wrote the code" in q


def test_readme_points_at_no_missing_files():
    for ref in ("docs/history/", "NEO-ENV-RENAME-INVENTORY"):
        assert ref not in README


def test_guide_documents_the_one_command_path_its_limits_and_removal():
    assert "neo/install/source_install.py" in GUIDE and "--plan" in GUIDE
    assert "verified_by_publisher" in GUIDE
    assert "## Removing Neo" in GUIDE and "userdel" in GUIDE and "/var/lib/neo" in GUIDE  # install-path-ok: the documented removal list
    assert "—" not in GUIDE and "–" not in GUIDE


def test_removal_steps_stop_the_services_and_cover_what_the_installer_makes():
    """Run word for word on a real server the old steps left Neo
    running: `systemctl disable` ignores wildcards and the error was hidden.
    What the steps do when run is tested in neo/tests/test_public_github_files.py."""
    blocks = [b.split("```", 1)[0] for b in GUIDE.split("## Removing Neo", 1)[1].split("```bash")[1:]]
    assert len(blocks) == 4
    look, stop, back_up, remove = ([ln.strip() for ln in b.splitlines() if ln.strip()] for b in blocks)
    everything = look + stop + back_up + remove
    assert not [ln for ln in everything if "systemctl disable" in ln and "*" in ln.split("systemctl disable", 1)[1].split(";")[0]]
    # every service the installer can make is stopped by its own name: 'neo-*' would also stop one of the owner's
    by_name = [ln for ln in stop if ln.startswith("for u in updater ")]
    assert len(by_name) == 1 and 'sudo systemctl stop "neo-$u.path" "neo-$u.timer" "neo-$u.service"' in by_name[0]
    names = by_name[0].split("for u in ", 1)[1].split(";", 1)[0].split()
    units = {p.stem for p in (REPO_ROOT / "neo" / "install" / "units").rglob("neo-*") if p.is_file()}
    assert len(units) > 15 and units <= {f"neo-{n}" for n in names}
    assert "sudo systemctl stop 'neo-app-*.service' 'neo-engine-*.service' 'neo-promote-*.service'" in stop
    # an error is hidden only for names this server may not have, and step 3 then looks whether anything still runs
    for ln in everything:
        if "2>/dev/null" in ln:
            assert ln.startswith("for u in updater ") and ln.count("2>/dev/null") == 1, ln
    copy = "\n".join(back_up)
    assert copy.index("STILL RUNNING") < copy.index("exit 1") < copy.index("cp -a")
    block = "\n".join(remove)
    for made in ("/etc/nginx/sites-enabled/neo-public", "/etc/nginx/sites-available/neo-public",
                 "/etc/nginx/neo-upload.conf", "/etc/sudoers.d/neo-turn-users",
                 "/usr/local/bin/neo-setup", "groupdel neo-turns"):
        assert made in block, made
    assert block.index("systemctl disable --now") < block.index("rm -rf") < block.index("userdel")


@pytest.mark.parametrize("addr", ["you@example.com", "a@b.example.org", "x@corp.test"])
def test_reserved_example_address_is_refused_up_front(tree, boxes, addr):
    """The setup page ends in a bare 500 for these (the live-database guard); say so first."""
    run = FakeRun()
    rc, out = go(["--admin-email", addr], tree, boxes, run)
    assert rc == 2 and "reserved example address" in out
    assert run.calls == []


def test_docs_do_not_hand_out_a_refused_address():
    assert "you@example.com" not in README and "you@example.com" not in GUIDE


# --- which --env a source install gets (install-gaps) -----------

def test_a_source_install_is_production_by_default(tree, boxes):
    """install.sh alone defaults to staging, which holds all mail: an owner who
    set SMTP would still never get a message."""
    run = FakeRun()
    rc, out = go(["--admin-email", "me@mybox.localdomain"], tree, boxes, run)
    c = install_call(run)
    assert rc == 0 and c.count("--env") == 1 and c[c.index("--env") + 1] == "prod"


@pytest.mark.parametrize("argv", [["--env", "staging"], ["--", "--env", "staging"]])
def test_an_explicit_staging_choice_is_kept(tree, boxes, argv):
    run = FakeRun()
    rc, out = go(["--admin-email", "me@mybox.localdomain", *argv], tree, boxes, run)
    c = install_call(run)
    assert rc == 0 and c.count("--env") == 1 and c[c.index("--env") + 1] == "staging"


def test_rerun_on_a_staging_server_says_mail_stays_held(tree, boxes):
    etc, _, _ = boxes
    etc.mkdir()
    (etc / "neo.env").write_text("OTHER=do-not-print\nVULCAN_ENV=staging\n")
    rc, out = go(["--admin-email", "me@mybox.localdomain"], tree, boxes, FakeRun())
    assert rc == 0 and "already installed as 'staging'" in out and "VULCAN_ENV=prod" in out
    assert "do-not-print" not in out
    rc, out = go(["--admin-email", "me@mybox.localdomain", "--env", "staging"], tree, boxes, FakeRun())
    assert "already installed as" not in out
