"""Self-host installer gaps.

A stranger with the open-source export (a plain tree, no git, no roster, no
mail relay) must be able to build, install and finish setup:

  gap 2  `neo_release.py build --from-dir PATH` builds a non-git tree.
  gap 4  the CLI's --spa defaults to "build" (a release with no web UI fails
         to build), and the updater's smoke test FAILS when web/dist is absent.
  gap 5  no roster file anywhere = self-build: proceed with one printed line;
         a publisher (--require-roster) or a named-but-empty roster still refuses.
  gap 6  install.sh's summary prints `sudo neo-setup link` when the
         box has no mail path.
  gap 3  docs/SELF-HOST.md walks keygen -> build --from-dir -> install.sh.

Everything runs in tmp dirs: no git repo, network, root or deployed tree.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for p in (str(REPO_ROOT), str(REPO_ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

pytest.importorskip("cryptography")
from neo.release import signing  # noqa: E402
import neo_leakcheck as lc  # noqa: E402
import neo_release as nr  # noqa: E402

INSTALL_SH = REPO_ROOT / "neo" / "install" / "install.sh"
VERSION = "2026.12.17.1"


@pytest.fixture()
def keys(tmp_path):
    return signing.generate_keypair(tmp_path / "keys")


@pytest.fixture()
def no_roster(tmp_path, monkeypatch):
    """A stranger's box: no $NEO_LEAK_ROSTER and no installed roster file."""
    monkeypatch.delenv("NEO_LEAK_ROSTER", raising=False)
    monkeypatch.setattr(lc, "DEFAULT_ROSTER", tmp_path / "absent-roster.txt")
    assert nr.roster_loaded() is False and nr.roster_configured() is False


def _plain_tree(tmp: Path, extra: dict[str, str] | None = None) -> Path:
    src = tmp / "export"
    files = {
        "app/main.py": "print('hello')\n",
        "requirements.txt": "requests\n",
        "README.md": "neutral docs\n",
        ".env": "SECRET=1\n",                       # EXCLUDE drops it
        "app/tests/test_x.py": "assert True\n",     # artifact-only EXCLUDE drops it
        ".git/HEAD": "ref: refs/heads/main\n",      # never copied from a dir
        "web/node_modules/x/index.js": "1\n",  # never copied from a dir
        **(extra or {}),
    }
    for rel, body in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return src


# ---------------------------------------------------------------- gap 2

def test_build_from_dir_builds_a_plain_non_git_tree(tmp_path, keys, no_roster):
    src = _plain_tree(tmp_path)
    out = tmp_path / "out"
    r = nr.build(repo=tmp_path / "nowhere", ref=None, from_dir=src, version=VERSION,
                 channel="beta", key_path=Path(keys["private_key"]), out_dir=out,
                 spa="skip", allowlist=None)
    assert r["ok"] and r["signed"]
    v = nr.verify(Path(r["artifact"]), Path(keys["public_key"]))
    assert v["ok"], v
    names, man = [], None
    with nr._open_stream(Path(r["artifact"]))[0] as tf:  # noqa: SLF001 (a stream: one pass)
        for m in tf:
            names.append(m.name)
            if m.name == f"neo-{VERSION}/MANIFEST.json":
                man = json.loads(tf.extractfile(m).read())
    top = f"neo-{VERSION}/"
    assert top + "app/main.py" in names and top + "README.md" in names
    for gone in (".env", "app/tests/test_x.py", ".git/HEAD", "web/node_modules/x/index.js"):
        assert top + gone not in names, gone
    assert man["source_ref"] == "dir" and len(man["source_tree_sha256"]) == 64


def test_build_from_dir_cli_and_exactly_one_source(tmp_path, keys, no_roster, capsys):
    src = _plain_tree(tmp_path)
    rc = nr.main(["build", "--from-dir", str(src), "--version", VERSION,
                  "--key", keys["private_key"], "--out", str(tmp_path / "o"),
                  "--spa", "skip", "--allowlist", ""])
    assert rc == 0, capsys.readouterr()
    with pytest.raises(nr.ReleaseError, match="exactly one"):
        nr.build(repo=src, ref="HEAD", from_dir=src, version="2026.12.17.2",
                 channel="beta", out_dir=tmp_path / "o2", unsigned=True, spa="skip")
    with pytest.raises(SystemExit):   # argparse: --ref and --from-dir are exclusive
        nr.main(["build", "--ref", "HEAD", "--from-dir", str(src), "--version", VERSION,
                 "--unsigned"])


# ---------------------------------------------------------------- gap 4 (build)

def test_cli_release_build_fails_without_the_spa(tmp_path, no_roster, capsys):
    """Default --spa is build: no node_modules -> refused, not 'SPA not built'."""
    src = _plain_tree(tmp_path, {"web/package.json": "{}\n"})
    empty_nm = tmp_path / "nm"
    empty_nm.mkdir()
    rc = nr.main(["build", "--from-dir", str(src), "--version", VERSION, "--unsigned",
                  "--out", str(tmp_path / "o"), "--allowlist", "",
                  "--node-modules", str(empty_nm)])
    out = capsys.readouterr().out
    assert rc == 3 and "--spa build" in out and "node_modules" in out, out
    assert not list((tmp_path / "o").glob("neo-*.tar.*"))


def test_publisher_job_keeps_spa_and_roster_gates():
    src = (REPO_ROOT / "neo" / "release" / "job.py").read_text()
    m = re.search(r'_run_cli\(\["cut-beta".*?\]\)', src, re.S)
    assert m and '"--spa", "build"' in m.group(0) and '"--require-roster"' in m.group(0)


# ---------------------------------------------------------------- gap 4 (smoke)

def _load_neo_update():
    spec = importlib.util.spec_from_file_location(
        "neo_update_gaps", REPO_ROOT / "neo" / "install" / "neo_update.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        return b'{"ok": true}'


@pytest.mark.parametrize("with_dist", [False, True])
def test_update_smoke_fails_when_the_release_has_no_web_ui(tmp_path, monkeypatch, with_dist):
    nu = _load_neo_update()
    root = tmp_path / "opt"
    rel = root / "releases" / VERSION
    rel.mkdir(parents=True)
    if with_dist:
        (rel / "web" / "dist").mkdir(parents=True)
        (rel / "web" / "dist" / "index.html").write_text("<html></html>")
    (root / "current").symlink_to(rel)
    monkeypatch.setattr(nu.urllib.request, "urlopen", lambda *a, **k: _Resp())
    monkeypatch.setattr(nu.time, "sleep", lambda s: None)
    monkeypatch.setattr(nu.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 0, stdout="active\n", stderr=""))
    ops = nu.SystemOps(nu.Layout(root, tmp_path / "d", tmp_path / "e"))
    monkeypatch.setattr(ops, "unit_gave_up", lambda: None)
    ok, why = ops.health(timeout=5)
    if with_dist:
        assert ok, why
    else:
        assert not ok and "no web UI" in why


# ---------------------------------------------------------------- gap 5

def test_self_build_without_any_roster_proceeds_with_one_line(tmp_path, keys, no_roster, capsys):
    src = _plain_tree(tmp_path)
    r = nr.build(repo=src, ref=None, from_dir=src, version=VERSION, channel="beta",
                 key_path=Path(keys["private_key"]), out_dir=tmp_path / "o",
                 spa="skip", allowlist=None)
    assert r["ok"] and "no leak roster file found" in r["note"]
    err = [l for l in capsys.readouterr().err.splitlines() if "roster" in l]
    assert len(err) == 1 and "--allow-no-roster" in err[0]


def test_publisher_and_named_rosters_keep_the_gate(tmp_path, keys, no_roster, monkeypatch):
    src = _plain_tree(tmp_path)
    kw = dict(repo=src, ref=None, from_dir=src, channel="beta", unsigned=True,
              spa="skip", allowlist=None)
    with pytest.raises(nr.ReleaseError, match="no leak roster"):
        nr.build(version=VERSION, out_dir=tmp_path / "a", require_roster=True, **kw)
    empty = tmp_path / "empty-roster.txt"
    empty.write_text("# nothing\n")
    monkeypatch.setenv("NEO_LEAK_ROSTER", str(empty))
    assert nr.roster_configured() and not nr.roster_loaded()
    with pytest.raises(nr.ReleaseError, match="no leak roster"):
        nr.build(version=VERSION, out_dir=tmp_path / "b", **kw)


# ---------------------------------------------------------------- gap 6

def _bash_function(name: str) -> str:
    m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", INSTALL_SH.read_text(), re.S | re.M)
    assert m, f"{name} not found in install.sh"
    return m.group(0)


def _hint(tmp_path: Path, env_lines: str, setup_msg: str = "Could not email the setup link",
          enrolled: bool = False) -> str:
    etc, data = tmp_path / "etc", tmp_path / "data"
    etc.mkdir(exist_ok=True)
    (data / "feed-client").mkdir(parents=True, exist_ok=True)
    (etc / "neo.env").write_text(env_lines)
    inst = data / "feed-client" / "instance.json"
    if enrolled:
        inst.write_text("{}")
    elif inst.exists():
        inst.unlink()
    script = (_bash_function("have_mail_path") + _bash_function("no_mail_hint")
              + "no_mail_hint\n")
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True,
                       env={"PATH": "/usr/bin:/bin", "NEO_ETC": str(etc), "NEO_DATA": str(data),
                            "SETUP_MSG": setup_msg})
    return r.stdout


def test_install_summary_prints_the_setup_link_command_without_mail(tmp_path):
    assert "sudo neo-setup link" in _hint(tmp_path, "NEO_SMTP_URL=\nX=1\n")
    assert _hint(tmp_path, "NEO_SMTP_URL=smtps://u@mail.example.org:465\n") == ""
    assert _hint(tmp_path, "X=1\n", enrolled=True) == ""
    assert _hint(tmp_path, "X=1\n", setup_msg="") == ""   # no link was due
    assert "no_mail_hint" in _bash_function("summary")


# ---------------------------------------------------------------- gap 3

def test_self_host_doc_covers_the_whole_path():
    doc = (REPO_ROOT / "docs" / "SELF-HOST.md").read_text()
    for needle in ("neo_release.py keygen", "build --from-dir", "install.sh",
                   "--artifact", "--pubkey", "--admin-email", "neo-setup link"):
        assert needle in doc, needle
    assert "—" not in doc and "–" not in doc


# ------------------------------------------------ build fixes

def test_build_from_a_relative_dir_resolves_it_to_absolute(tmp_path, keys, no_roster, monkeypatch):
    """vite runs with cwd = the stage: a relative --from-dir must not reach build_spa."""
    src = _plain_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    seen = {}

    def fake_spa(stage, nm, mode, source_dir=None):
        seen["source_dir"] = source_dir
        return {"built": False, "note": "fake"}

    monkeypatch.setattr(nr, "build_spa", fake_spa)
    r = nr.build(repo=tmp_path / "nowhere", ref=None, from_dir=Path("export"), version=VERSION,
                 channel="beta", key_path=Path(keys["private_key"]), out_dir=tmp_path / "out",
                 spa="skip", allowlist=None)
    assert r["ok"]
    assert seen["source_dir"].is_absolute() and seen["source_dir"] == src.resolve()


@pytest.mark.parametrize("found,msg", [(None, "not on PATH"), (18, "found node v18")])
def test_spa_build_fails_clearly_without_node_20(monkeypatch, found, msg):
    monkeypatch.setattr(nr, "_node_major", lambda: found)
    with pytest.raises(nr.ReleaseError, match=msg):
        nr.check_node_for_spa()
    monkeypatch.setattr(nr, "_node_major", lambda: 20)
    nr.check_node_for_spa()


def test_keygen_refuses_a_key_inside_a_git_work_tree_or_the_source_tree(tmp_path, capsys):
    subprocess.run(["git", "init", "-q", str(tmp_path / "work")], check=True)
    inside = tmp_path / "work" / "keys"
    assert "git work tree" in nr.keygen_location_problem(inside)
    assert nr.main(["keygen", "--out", str(inside)]) != 0
    assert not (inside / "publisher.key").exists()
    assert nr.keygen_location_problem(REPO_ROOT / "keys")  # source tree
    outside = tmp_path / "neo-keys"
    assert nr.keygen_location_problem(outside) is None
    assert nr.main(["keygen", "--out", str(outside)]) == 0
    assert (outside / "publisher.key").exists()


def test_self_host_doc_keeps_keys_outside_the_tree_and_covers_node():
    doc = (REPO_ROOT / "docs" / "SELF-HOST.md").read_text()
    assert "--out ~/neo-keys" in doc and "--out ./keys" not in doc and "./keys/" not in doc
    assert "setup_20.x" in doc and "nodesource" in doc.lower()
    assert "—" not in doc and "–" not in doc


# ------------------------------- staging reinstall from the OSS export

def test_install_prints_one_setup_hint_not_two(tmp_path):
    # neo-setup's own "no mail" message already names `neo-setup link`; the
    # installer's hint must not repeat it with a different story.
    msg = "Could not email the setup link. Print it here: sudo neo-setup link"
    assert _hint(tmp_path, "NEO_SMTP_URL=\nX=1\n", setup_msg=msg) == ""


def test_oss_export_ships_the_self_host_guide_and_nothing_else_from_docs():
    src = nr.load_excludes(profile="source")
    art = nr.load_excludes(profile="artifact")
    for pats in (src, art):
        assert not nr.is_excluded("docs/SELF-HOST.md", pats)
        for rel in ("docs/DEPLOY.md", "docs/history/REFACTOR-PLAN.md",
                    "docs/RUNBOOK-neo-home-cutover.md", "docs/platform/x.md"):
            assert nr.is_excluded(rel, pats), rel
    # "!" keeps one exact path; it never un-excludes a sibling.
    assert nr.is_excluded("docs/SELF-HOST.md.bak", ["docs/", "!docs/SELF-HOST.md"])
    assert not nr.is_excluded("docs/SELF-HOST.md", ["docs/", "!docs/SELF-HOST.md"])


def test_readme_points_at_the_self_host_guide():
    readme = (REPO_ROOT / "README.md").read_text()
    assert "## Install" in readme and "docs/SELF-HOST.md" in readme


def test_self_host_doc_covers_reinstall_gaps():
    doc = (REPO_ROOT / "docs" / "SELF-HOST.md").read_text()
    # step 4 names the flags a real install used; step 0 installs zstd;
    # step 5 gives the no-mail route to the setup page's code.
    for needle in ("--domain", "--env", "--yes", "apt-get install -y nodejs zstd",
                   "sudo neo-setup show-code"):
        assert needle in doc, needle
    # every flag the doc names is one install.sh accepts
    sh = INSTALL_SH.read_text()
    for flag in ("--domain)", "--env)", "-y|--yes)"):
        assert flag in sh, flag
    assert "show-code" in (REPO_ROOT / "neo" / "install" / "neo-setup").read_text()


@pytest.mark.parametrize("rc", [0, 1])
def test_install_asks_playwright_for_the_browser_libraries(tmp_path, rc):
    """Chromium was downloaded but could not start: its system libraries were
    never installed. Playwright's list is used, and a failure is not fatal."""
    py = tmp_path / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/args\necho "no such package"\nexit {rc}\n')
    py.chmod(0o755)
    script = (f"set -euo pipefail\nlog() {{ echo \"$*\"; }}\nNEO_HOME={tmp_path}\n"
              f"NEO_PREFIX={tmp_path}/prefix\n" + _bash_function("signed_release") + "\n"
              + _bash_function("apt_in_two_parts") + "\n" + _bash_function("step_browser_libs") + "\nstep_browser_libs\necho went on\n")
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
    assert (tmp_path / "args").read_text().split() == [
        "-I", "-m", "playwright", "install-deps", "chromium"]
    assert r.stdout.rstrip().endswith("went on")
    assert ("NOT installed" in r.stdout and "no such package" in r.stdout) == bool(rc)


def _libs_step(tmp_path, python_body, **env):
    """The browser-libraries step of the installer with a stand-in for python."""
    py = tmp_path / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/bash\n" + python_body)
    py.chmod(0o755)
    script = (f"set -euo pipefail\nlog() {{ echo \"$*\"; }}\nNEO_HOME={tmp_path}\n"
              f"NEO_PREFIX={tmp_path}/prefix\n"
              + "\n".join(_bash_function(f) for f in (
                  "signed_release", "apt_in_two_parts", "step_browser_libs"))
              + "\nstep_browser_libs\necho went on\n")
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True,
                          timeout=40, env={**os.environ, **env})


def test_a_stuck_package_download_does_not_freeze_the_installer(tmp_path):
    """A clean install sat at "browser libraries" for 20 minutes without a word."""
    r = _libs_step(tmp_path, f"echo Get:15 some-package\nsleep 300 & echo $! > {tmp_path}/child\nwait\n",
                   APT_FETCH_SECS="3", APT_SAY_SECS="1")
    assert "still at the download" in r.stdout and "Get:15 some-package" in r.stdout
    assert "took too long" in r.stdout and r.stdout.rstrip().endswith("went on")
    child = int((tmp_path / "child").read_text())
    stat = Path(f"/proc/{child}/stat")
    assert not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z", \
        "the download was left running and would hold the package lock"


def test_packages_are_downloaded_first_and_installed_without_a_limit(tmp_path):
    """Only the download may be cut off: stopping dpkg half way breaks the server."""
    r = _libs_step(tmp_path, f"""cat "$APT_CONFIG" >> {tmp_path}/conf; echo == >> {tmp_path}/conf
grep -q Download-Only "$APT_CONFIG" || sleep 5
""", APT_FETCH_SECS="3")
    download, install = (tmp_path / "conf").read_text().split("==\n")[:2]
    assert 'APT::Get::Download-Only "true";' in download
    assert 'APT::Get::Download "false";' in install and "Download-Only" not in install
    assert "NOT installed" not in r.stdout and r.stdout.rstrip().endswith("went on")


def test_the_browser_libraries_step_follows_the_download():
    order = INSTALL_SH.read_text().splitlines()
    assert order.index("step_install") < order.index("step_browser_libs") \
        < order.index("step_app_launcher")
