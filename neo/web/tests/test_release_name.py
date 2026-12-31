"""The public name of a release ("3.7") beside its build number.

People read "Neo 3.7 (build 2026.12.28.1)". Updates, signatures and file names
use the build number only, so a name can be missing, odd or wrong without any
effect on what gets installed.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from neo.release import desktop_local
from neo.web.tests.test_neo_bootstrap_e2e import VERSION, _out, box, pub  # noqa: F401
from neo.web.tests.test_neo_release import (  # noqa: F401
    CLEAN, _build, _leak_roster, _mkrepo, keys, nr,
)
from neo.web.tests.test_neo_update import env, first, nu  # noqa: F401

ROOT = Path(__file__).resolve().parents[3]
NAME = (ROOT / "neo" / "install" / "RELEASE_NAME").read_text().strip()
OLD, NEW = "2026.11.09.1", "2026.12.28.1"
BAD = ["", "3", "3.7 ", "3.7\n", "3.7;id", "$(id)", "<b>3.7</b>", "2026.12.28.1", "3.7.1.0.0", "٣.٧",
       3.7, None, ["3.7"], {"a": 1}]


def _feed(env, tmp_path, monkeypatch, version, name=None, tar=None):  # noqa: F811
    d = tmp_path / "feed" / "v1" / "channels"
    d.mkdir(parents=True, exist_ok=True)
    man = {"version": version} if name is None else {"version": version, "release_name": name}
    body = json.dumps({"version": version, "url": str(tar or "x"), "manifest": man,
                       "sha256": nu.sha256_file(tar) if tar else "0" * 64}).encode()
    (d / "stable.json").write_bytes(body)
    (d / "stable.json.sig").write_text(env.sign_pointer(body))
    monkeypatch.setenv("NEO_FEED_URL", (tmp_path / "feed").as_uri())


# ---------------------------------------------------------------- one source

def test_the_desktop_app_carries_the_same_name():
    pkg = json.loads((ROOT / "desktop" / "package.json").read_text())
    lock = json.loads((ROOT / "desktop" / "package-lock.json").read_text())
    ver = pkg["version"]
    assert [lock["version"], lock["packages"][""]["version"]] == [ver] * 2
    # The last number moves on its own: a changed app needs a new one
    # (test_desktop_version_bump), and so does a server-only fix release.
    assert re.fullmatch(r"\d+\.\d+\.\d+", ver) and ver.split(".")[:2] == NAME.split(".")[:2]


def test_the_name_is_written_in_one_place_of_the_code():
    hits = subprocess.run(["grep", "-rnE", r"(release_name|RELEASE_NAME|SHOWN|Neo ).{0,12}['\"= ]" + re.escape(NAME) + r"\b",
                           "neo", "tools", "web/src", "--include=*.py", "--include=*.sh", "--include=*.in",
                           "--include=*.ts", "--include=*.tsx", "--exclude-dir=tests", "--exclude=*.test.*"],
                          cwd=ROOT, capture_output=True, text=True).stdout.splitlines()
    # comments may show an example of how it reads
    assert [h for h in hits if "(build" not in h] == []


# ---------------------------------------------------------------- never compared

def test_a_server_on_a_date_build_sees_the_named_release_as_newer(env, tmp_path, monkeypatch):  # noqa: F811
    first(env, OLD)
    tar, sig = env.build(NEW, manifest_extra={"release_name": "3.7"})
    _feed(env, tmp_path, monkeypatch, NEW, "3.7", tar)
    monkeypatch.setattr(nu.Updater, "download", lambda self, p: (tar, sig))
    seen = env.up.check_feed()
    assert (seen["version"], seen["_newer"]) == (NEW, True)
    assert env.L.shown(NEW) == f"Neo 3.7 (build {NEW})"
    res = env.up.run_feed_update(honour_settings=False)
    assert res["ok"] and env.L.current_version() == NEW


def test_a_bare_name_is_never_a_version(env):  # noqa: F811
    first(env, OLD)
    assert nu.version_key("3.7") < nu.version_key(OLD)
    tar, sig = env.build("3.7")
    with pytest.raises(nu.UpdateError):
        env.up.install_artifact(tar, sig, venvs=False)
    assert env.L.current_version() == OLD
    assert not nr.VERSION_RE.match("3.7")  # no release can be built under it


@pytest.mark.parametrize("name", ["0.1", "3.7", "999.9", None])
def test_the_name_does_not_change_which_release_is_newer(env, tmp_path, monkeypatch, name):  # noqa: F811
    first(env, "2026.12.01.1")
    for ver, newer in (("2026.12.02.1", True), ("2026.12.01.1", False), ("2026.11.30.9", False)):
        _feed(env, tmp_path, monkeypatch, ver, name)
        assert env.up.check_feed()["_newer"] is newer


def test_an_older_build_with_a_higher_name_is_still_refused(env):  # noqa: F811
    first(env, NEW)
    tar, sig = env.build(OLD, manifest_extra={"release_name": "9.9"})
    with pytest.raises(nu.UpdateError):
        env.up.install_artifact(tar, sig, venvs=False)
    assert env.L.current_version() == NEW


def test_desktop_0_9_to_3_7_is_an_upgrade():
    assert desktop_local.newer("3.7.0", "0.9.12") and desktop_local.newer("3.7.1", "3.7.0")
    assert not desktop_local.newer("0.9.13", "3.7.0")


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_desktop_app_itself_sees_3_7_as_newer():
    src = (ROOT / "desktop" / "updater.js").read_text()
    fn = src[src.index("function cmpVersions("):]
    fn = fn[:fn.index("\n}\n") + 3]
    out = subprocess.run(["node", "-e", fn + "console.log(cmpVersions('3.7.0','0.9.12'),"
                          "cmpVersions('0.9.13','3.7.0'),cmpVersions('3.7.0','3.7.0'))"],
                         capture_output=True, text=True, timeout=30)
    assert out.stdout.split() == ["1", "-1", "0"], out.stderr


# ---------------------------------------------------------------- what a person reads

def test_update_messages_name_the_release(env):  # noqa: F811
    first(env, OLD)
    tar, sig = env.build(NEW, manifest_extra={"release_name": "3.7"})
    env.up.install_artifact(tar, sig, venvs=False)
    st = json.loads(env.L.status_file.read_text())
    shown = f"Neo 3.7 (build {NEW})"
    assert st["current_version"] == NEW and st["release_names"] == {NEW: "3.7"}
    say = lambda r: nu.user_message(r, current=NEW, shown=env.L.shown)  # noqa: E731
    assert say({"ok": True, "version": NEW}).startswith(f"Updated to {shown}.")
    assert say({"action": "up-to-date"}) == f"Neo is up to date ({shown})."
    assert say({"action": "checked", "available": NEW}) == f"{shown} is available."
    assert f"Still running {shown}." in say({"error": "x"})


def test_releases_without_a_name_read_as_before(env):  # noqa: F811
    first(env, OLD)
    assert json.loads(env.L.status_file.read_text())["release_names"] == {}
    say = lambda r: nu.user_message(r, current=OLD, shown=env.L.shown)  # noqa: E731
    assert say({"ok": True, "version": OLD}).startswith(f"Updated to {OLD}.")
    assert say({"action": "up-to-date"}) == f"Neo is up to date ({OLD})."
    assert say({"action": "checked", "available": NEW}) == f"Version {NEW} is available."
    assert f"Neo is still running {OLD}." in say({"error": "x"})


def test_a_rollback_names_both_releases(env):  # noqa: F811
    first(env, OLD)
    tar, sig = env.build(NEW, broken=True, manifest_extra={"release_name": "3.7"})
    res = env.up.install_artifact(tar, sig, venvs=False)
    msg = nu.user_message(res, current=OLD, shown=env.L.shown)
    assert res["rolled_back"] and f"The update to Neo 3.7 (build {NEW}) failed" in msg
    assert f"went back to {OLD}" in msg


@pytest.mark.parametrize("bad", BAD)
def test_an_odd_name_is_not_shown(env, tmp_path, monkeypatch, bad):  # noqa: F811
    from neo.web.routes import neo_updates
    assert nu.clean_release_name(bad) is None and neo_updates._clean_name(bad) is None
    assert nu.shown_version(NEW, bad) == NEW
    first(env, OLD)
    tar, sig = env.build(NEW, manifest_extra={"release_name": bad})
    _feed(env, tmp_path, monkeypatch, NEW, bad)
    assert env.up.check_feed()["_newer"] and env.L.shown(NEW) == NEW
    assert env.up.install_artifact(tar, sig, venvs=False)["ok"]
    assert json.loads(env.L.status_file.read_text())["release_names"] == {}


@pytest.mark.parametrize("man", [None, [], "x", 3])
def test_a_feed_record_without_a_usable_manifest_still_works(env, tmp_path, monkeypatch, man):  # noqa: F811
    first(env, OLD)
    d = tmp_path / "feed" / "v1" / "channels"
    d.mkdir(parents=True)
    body = json.dumps({"version": NEW, "url": "x", "sha256": "0" * 64, "manifest": man}).encode()
    (d / "stable.json").write_bytes(body)
    (d / "stable.json.sig").write_text(env.sign_pointer(body))
    monkeypatch.setenv("NEO_FEED_URL", (tmp_path / "feed").as_uri())
    assert env.up.check_feed()["_newer"] and env.L.shown(NEW) == NEW


@pytest.mark.parametrize("names", [None, [], "x", {OLD: 7}, {OLD: "$(id)"}])
def test_an_old_status_file_does_not_stop_the_updater(env, names):  # noqa: F811
    first(env, OLD)
    st = json.loads(env.L.status_file.read_text())
    st.update(release_names=names, history=[{"version": None}, {"version": OLD, "ok": True}])
    env.L.status_file.write_text(json.dumps(st))
    assert env.up.status.write(state="idle")["release_names"] == {}


# ---------------------------------------------------------------- the release tool

def test_a_build_signs_the_name_and_publishes_it(tmp_path, keys):  # noqa: F811
    repo = _mkrepo(tmp_path, {**CLEAN, "neo/install/RELEASE_NAME": "3.7\n"})
    r = _build(repo, tmp_path / "out", keys)
    kp, feed = Path(keys["private_key"]), tmp_path / "feed"
    assert Path(r["artifact"]).name.startswith("neo-2026.01.02.1.")
    nr.publish(version="2026.01.02.1", channel="beta", key_path=kp, artifacts=tmp_path / "out", feed=feed)
    v = nr.verify_channel(feed / "v1" / "channels" / "beta.json", Path(keys["public_key"]))
    assert v["ok"] and v["pointer"]["version"] == "2026.01.02.1"
    assert v["pointer"]["manifest"]["release_name"] == "3.7"
    line = json.loads((feed / "v1" / "channels" / "beta.history.jsonl").read_text())
    assert (line["version"], line["release_name"]) == ("2026.01.02.1", "3.7")


def test_a_tree_without_a_name_builds_and_a_bad_name_is_refused(tmp_path, keys):  # noqa: F811
    repo = _mkrepo(tmp_path, CLEAN)
    _build(repo, tmp_path / "out", keys)
    man = json.loads((tmp_path / "out" / "neo-2026.01.02.1.manifest.json").read_text())
    assert man["release_name"] is None
    (repo / "neo" / "install").mkdir(parents=True)
    for bad in ("three", "2026.1.2", "3.7; id", ""):
        (repo / "neo" / "install" / "RELEASE_NAME").write_text(bad)
        with pytest.raises(nr.ReleaseError, match="RELEASE_NAME"):
            nr.release_name(repo)


# ---------------------------------------------------------------- the installers

@pytest.mark.parametrize("name,shown", [("3.7", f"Neo 3.7 (build {VERSION})"), (None, f"Neo {VERSION}"),
                                        ("3.7\nend", f"Neo {VERSION}"), ("$(id)", f"Neo {VERSION}"),
                                        (7, f"Neo {VERSION}")])
def test_the_one_line_installer_shows_the_name(pub, box, name, shown):  # noqa: F811
    man = {"version": VERSION} if name is None else {"version": VERSION, "release_name": name}
    pub.publish(manifest=man)
    r = box.run(pub.emit(), "--yes", NEO_INVITE=pub.invite())
    out = _out(r)
    assert r.returncode == 0 and box.handed_off, out
    assert f"pointer OK: {shown} (" in out and f"done: {shown} installed from" in out


@pytest.mark.parametrize("content,shown", [("3.7\n", f"Neo 3.7 (build {NEW})"), (None, NEW),
                                           ("$(id)\n", NEW), ("3.7 x\n", NEW), ("\x1b[2J3.7\n", NEW)])
def test_install_sh_shows_the_name(tmp_path, content, shown):
    src = (ROOT / "neo" / "install" / "install.sh").read_text()
    a = src.index('  SHOWN="$VERSION"')
    b = src.index("\n", src.index('SHOWN="Neo $rname'))
    if content is not None:
        (tmp_path / "RELEASE_NAME").write_text(content)
    r = subprocess.run(["bash", "-euc", f'f() {{\n{src[a:b]}\n}}; f; printf %s "$SHOWN"'],
                       env={"PATH": "/usr/bin:/bin", "INSTALL_SRC": str(tmp_path), "VERSION": NEW},
                       capture_output=True, text=True, timeout=30)
    assert (r.returncode, r.stdout) == (0, shown), r.stderr


# ---------------------------------------------------------------- the web app

def test_the_web_app_reads_the_name(tmp_path, monkeypatch):
    from neo.web.routes import neo_updates as u
    monkeypatch.setattr(u, "_ROOT", tmp_path)
    (tmp_path / "MANIFEST.json").write_text(json.dumps({"version": NEW, "release_name": "3.7"}))
    assert (u._current_version()["version"], u._current_version()["release_name"]) == (NEW, "3.7")
    (tmp_path / "MANIFEST.json").write_text(json.dumps({"version": OLD}))
    assert u._current_version()["release_name"] is None
