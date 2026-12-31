"""A release job started in the background is the same job as one run by hand,
and it looks for the desktop build tools before the long installed test.

launch_detached() hands the job a short list of settings. One missing from it
is silently ignored in the background only: a public build then carried the old
Echo-named files, or an update list nobody had signed.

Runs the real publish script with stand-in tools (test_release_desktop_complete).
Every key here is made for the test and thrown away.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from neo.release import job as rj

_spec = importlib.util.spec_from_file_location(
    "_complete_harness", Path(__file__).with_name("test_release_desktop_complete.py"))
complete = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(complete)
box = complete.box
SRC = Path(__file__).resolve().parents[3]

LEGACY = "NEO_DESKTOP_LEGACY_ECHO"
KEY = "NEO_DESKTOP_SIGNING_KEY"


def _new_key(path: Path, kind: str = "ed25519") -> Path:
    extra = ["-pkeyopt", "rsa_keygen_bits:2048"] if kind == "rsa" else []
    subprocess.run(["openssl", "genpkey", "-algorithm", kind, *extra, "-out", str(path)],
                   check=True, capture_output=True)
    return path


def _signed_by(key: Path, d: Path) -> bool:
    pub, sig = d.parent / "pub.pem", d.parent / "sig.bin"
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(pub)], check=True,
                   capture_output=True)
    try:
        sig.write_bytes(base64.b64decode((d / "manifest.json.sig").read_text()))
    except OSError:
        return False
    return subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(pub), "-rawin",
                           "-in", str(d / "manifest.json"), "-sigfile", str(sig)],
                          capture_output=True).returncode == 0


def _job_env(monkeypatch, action="cut-beta", **kw) -> dict:
    """The environment launch_detached() gives the job. Nothing is started."""
    seen = {}

    def run(cmd, **k):
        seen["env"], seen["cmd"] = dict(k["env"]), cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")
    with monkeypatch.context() as m:
        m.setattr(rj.subprocess, "run", run)
        rj.launch_detached(action, **kw)
    assert not any("PRIVATE KEY" in str(v) for v in (*seen["env"].values(), *seen["cmd"]))
    return seen["env"]


def _cut(box, monkeypatch, background: bool) -> Path:
    """The desktop folder a cut-beta of ``box`` releases."""
    released = []

    def cli(args, *a, **k):
        released.append(Path(args[args.index("--desktop") + 1]))
        return {"rc": 0, "result": {}, "stderr": ""}
    env = _job_env(monkeypatch, sha=box.sha) if background else dict(os.environ)
    with monkeypatch.context() as m:
        for k in set(os.environ) - set(env) - {"PYTEST_CURRENT_TEST"}:
            m.delenv(k)
        for k, v in env.items():
            m.setenv(k, v)
        m.setattr(rj, "check_gates", lambda: {})
        m.setattr(rj, "installed_test", lambda sha: {"passed": 1})
        m.setattr(rj, "_run_cli", cli)
        job = rj.run("cut-beta", sha=box.sha)
    assert job["state"] == "done", job
    return released[0]


# ---------------------------------------------- the same build either way

@pytest.mark.parametrize("background", [False, True], ids=["by-hand", "background"])
def test_a_public_build_has_no_echo_file(box, monkeypatch, background):
    monkeypatch.setenv(LEGACY, "0")
    d = _cut(box, monkeypatch, background)
    assert [p.name for p in d.iterdir() if "Echo" in p.name] == []
    assert "Echo" not in (d / "manifest.json").read_text()


@pytest.mark.parametrize("background", [False, True], ids=["by-hand", "background"])
def test_the_update_list_is_signed(box, monkeypatch, tmp_path, background):
    key = _new_key(tmp_path / "throwaway.pem")
    monkeypatch.setenv(KEY, str(key))
    assert _signed_by(key, _cut(box, monkeypatch, background))


@pytest.mark.parametrize("background", [False, True], ids=["by-hand", "background"])
def test_unset_settings_keep_todays_build(box, monkeypatch, background):
    d = _cut(box, monkeypatch, background)
    assert (d / "Echo-Setup.exe").is_file() and not (d / "manifest.json.sig").exists()


SAME_IN_BACKGROUND = {
    LEGACY: "0",
    "NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES": "0",
    "NEO_DESKTOP_NOTARY_WAIT_SECS": "900",
    "NEO_FEED_HOST": "feed.example.org",
    "NEO_POINTER_TTL_DAYS": "30",
    "NEO_USER": "svc",
    "VULCAN_PUBLIC_URL_ALIASES": "https://neo.example.org",
}


@pytest.mark.parametrize("name", SAME_IN_BACKGROUND)
@pytest.mark.parametrize("action", ["cut-beta", "publish-stable", "sync-desktop"])
def test_a_setting_reaches_the_background_job(box, monkeypatch, action, name):
    monkeypatch.setenv(name, SAME_IN_BACKGROUND[name])
    assert _job_env(monkeypatch, action).get(name) == SAME_IN_BACKGROUND[name]


# Read by the release code, and deliberately not handed to a background job.
NOT_PASSED = {
    "NEO_LEAK_ALLOW_NO_ROSTER": "switches a safety check off; cut-beta requires the roster anyway",
    "NEO_DESKTOP_BUILD_ONLY": "every build a job makes sets it itself (_desktop_env)",
}


def test_no_other_release_setting_is_dropped():
    """A new setting must be passed on, or listed above with the reason."""
    read = set()
    for f in ("tools/publish_desktop.sh", "tools/leakgate.sh"):
        read |= set(re.findall(r"\$\{(NEO_\w+)", (SRC / f).read_text()))
    for f in (SRC / "neo" / "release").glob("*.py"):
        read |= set(re.findall(r"""(?:environ|env|e)(?:\.get\(|\[)\s*["'](NEO_\w+)["'](?!\]\s*=[^=])""",
                               f.read_text()))
    read |= {"NEO_DESKTOP_P12_FILE", "NEO_DESKTOP_P12_PASSWORD_FILE", LEGACY, KEY}
    assert {"NEO_DESKTOP_SIGN", "NEO_FEED_DIR", "NEO_HOME", "NEO_DESKTOP_NOTARY_WAIT_SECS"} <= read
    assert read - set(rj.JOB_ENV) - set(NOT_PASSED) == set()


# ---------------------------------------------- the key itself

def test_a_background_job_gets_the_keys_path_and_never_the_key(box, monkeypatch, tmp_path):
    key = _new_key(tmp_path / "throwaway.pem")
    monkeypatch.setenv(KEY, str(key))
    env = _job_env(monkeypatch)
    assert env[KEY] == str(key)
    body = key.read_text().splitlines()[1]
    records = "".join(p.read_text() for p in (tmp_path / "jobs").glob("*") if p.is_file())
    assert body not in json.dumps(env) and body not in records and str(key) not in records


@pytest.mark.parametrize("action", ["cut-beta", "publish-stable", "sync-desktop"])
@pytest.mark.parametrize("bad", ["contents", "relative", "gone", "folder"])
def test_a_value_that_is_not_a_key_file_is_refused_and_not_repeated(
        box, monkeypatch, tmp_path, action, bad):
    key = _new_key(tmp_path / "throwaway.pem")
    value = {"contents": key.read_text(), "relative": "throwaway.pem",
             "gone": str(tmp_path / "gone.pem"), "folder": str(tmp_path)}[bad]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(KEY, value)
    monkeypatch.setattr(rj.subprocess, "run", lambda *a, **k: pytest.fail("started anyway"))
    with pytest.raises(rj.GateError) as e:
        rj.launch_detached(action)
    assert KEY in str(e.value) and value not in str(e.value)
    assert key.read_text().splitlines()[1] not in str(e.value)
    assert rj.list_jobs() == []


def test_a_bad_key_value_is_left_out_when_no_desktop_app_is_built(box, monkeypatch):
    monkeypatch.setenv("NEO_RELEASE_DESKTOP", "off")
    monkeypatch.setenv(KEY, "not a path")
    assert KEY not in _job_env(monkeypatch)


@pytest.mark.parametrize("bad", ["contents", "rsa", "garbage", "locked"])
def test_an_unusable_key_stops_the_job_at_the_start(box, monkeypatch, tmp_path, bad):
    """The app takes ed25519 only. A key with a password would ask a person."""
    key = tmp_path / "secret-place.pem"
    if bad == "garbage":
        key.write_text("not a key")
    elif bad == "locked":
        subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-aes-256-cbc", "-pass",
                        "pass:x", "-out", str(key)], check=True, capture_output=True)
    else:
        _new_key(key, "rsa" if bad == "rsa" else "ed25519")
    value = key.read_text() if bad == "contents" else str(key)
    monkeypatch.setenv(KEY, value)
    j = _start(monkeypatch, box)
    assert j["state"] == "failed" and KEY in j["error"], j
    assert "secret-place" not in json.dumps(j)
    assert key.read_text().splitlines()[-1] not in json.dumps(j)


def test_a_broken_built_in_key_stops_the_job_at_the_start(box, monkeypatch):
    (box.repo / "desktop" / "update_pubkey.pem").write_text("-----BEGIN PUBLIC KEY-----\n")
    complete._git(box.repo, "add", "-A")
    complete._git(box.repo, "commit", "-q", "-m", "pin")
    box.sha = complete._git(box.repo, "rev-parse", "HEAD")
    j = _start(monkeypatch, box)
    assert j["state"] == "failed" and "desktop/update_pubkey.pem" in j["error"], j


def test_the_build_scripts_words_never_name_the_key(box, monkeypatch, tmp_path):
    key = _new_key(tmp_path / "secret-place.pem")
    monkeypatch.setenv(KEY, str(key))
    real = subprocess.run

    def run(cmd, *a, **k):
        if "--out" in cmd and str(cmd[0]) == "bash":
            return subprocess.CompletedProcess(cmd, 1, "", f"Could not read key from {key}")
        return real(cmd, *a, **k)
    monkeypatch.setattr(rj.subprocess, "run", run)
    with pytest.raises(rj.DesktopBuildError, match="Could not read key") as e:
        rj.build_desktop(box.sha)
    assert "secret-place" not in str(e.value)


# ---------------------------------------------- a stored build made with other settings

def test_a_stored_echo_build_is_not_reused_for_a_public_one(box, monkeypatch):
    rj.build_desktop(box.sha)
    monkeypatch.setenv(LEGACY, "0")
    out, reused = rj.build_desktop(box.sha)
    assert reused is False and not (out / "Echo-Setup.exe").exists()
    assert rj.build_desktop(box.sha) == (out, True)
    monkeypatch.delenv(LEGACY)
    out, reused = rj.build_desktop(box.sha)
    assert reused is False and (out / "Echo-Setup.exe").is_file()


def test_a_stored_build_is_reused_only_with_this_keys_signature(box, monkeypatch, tmp_path):
    one, two = _new_key(tmp_path / "one.pem"), _new_key(tmp_path / "two.pem")
    rj.build_desktop(box.sha)
    for key in (one, two):
        monkeypatch.setenv(KEY, str(key))
        out, reused = rj.build_desktop(box.sha)
        assert reused is False and _signed_by(key, out)
        assert rj.build_desktop(box.sha) == (out, True)
    monkeypatch.delenv(KEY)
    out, reused = rj.build_desktop(box.sha)
    assert reused is False and not (out / "manifest.json.sig").exists()


# ---------------------------------------------- tools checked before the long test

def _start(monkeypatch, box, installed=None) -> dict:
    monkeypatch.setattr(rj, "check_gates", lambda: {})
    monkeypatch.setattr(rj, "installed_test", installed or (
        lambda sha: pytest.fail("the long installed test had started")))
    monkeypatch.setattr(rj, "_run_cli", lambda *a, **k: {"rc": 0, "result": {}, "stderr": ""})
    return rj.run("cut-beta", sha=box.sha)


@pytest.mark.parametrize("tool", ["makensis", "rcodesign", "signing", *complete.CACHE])
def test_a_missing_tool_is_named_before_the_installed_test(box, monkeypatch, tool):
    if tool == "makensis":
        shutil.rmtree(box.nsis)
    elif tool == "rcodesign":
        box.rcodesign.unlink()
    elif tool == "signing":
        monkeypatch.delenv("NEO_DESKTOP_SIGN")
    else:
        (box.vendor / tool).unlink()
    j = _start(monkeypatch, box)
    assert j["state"] == "failed" and j["desktop"] == {"built": False}, j
    assert (tool if tool != "signing" else "NEO_DESKTOP_SIGN") in j["error"], j
    assert "installed_test" not in j and j["finished_at"]
    assert rj.read_job(j["id"])["state"] == "failed"


def test_a_tool_that_goes_away_during_the_installed_test_still_stops_it(box, monkeypatch):
    def installed(sha):
        shutil.rmtree(box.nsis)
        return {"passed": 1}
    j = _start(monkeypatch, box, installed)
    assert j["state"] == "failed" and "makensis" in j["error"], j
    assert j["installed_test"] == {"passed": 1}


def test_a_run_without_desktop_apps_needs_no_tool(box, monkeypatch):
    shutil.rmtree(box.nsis)
    shutil.rmtree(box.vendor)
    box.rcodesign.unlink()
    monkeypatch.delenv("NEO_DESKTOP_SIGN")
    monkeypatch.setenv(KEY, "not a path")
    monkeypatch.setenv("NEO_RELEASE_DESKTOP", "off")
    j = _start(monkeypatch, box, lambda sha: {"passed": 1})
    assert j["state"] == "done" and j["desktop"]["skipped"], j


def test_a_complete_stored_build_needs_no_tool(box, monkeypatch):
    rj.build_desktop(box.sha)
    shutil.rmtree(box.nsis)
    shutil.rmtree(box.vendor)
    j = _start(monkeypatch, box, lambda sha: {"passed": 1})
    assert j["state"] == "done" and j["desktop"]["reused"] is True, j
