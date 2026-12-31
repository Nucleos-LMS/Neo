"""An approved change reaches the updater on every install, feed or not.

neo-updater.path is what starts the updater when a request file appears. It
was turned on only together with a feed, so a server without one (
the live server) took the approval and then waited for nobody.
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


nu = _load("neo/install/neo_update.py", "neo_update_listens")
pk = _load("tools/neo_packaged.py", "neo_packaged_listens")


def _step_feed(tmp_path, feed: str) -> list[str]:
    src = (REPO / "neo/install/install.sh").read_text()
    fn = re.search(r"^step_feed\(\) \{\n.*?^\}\n", src, re.S | re.M).group(0)
    log = tmp_path / "calls"
    log.touch()
    subprocess.run(["bash", "-c", f'set -eu\nlog() {{ :; }}\nsystemctl() {{ echo "$*" >> "{log}"; }}\n{fn}\nstep_feed'],
                   check=True, env={**os.environ, "FEED": feed, "INVITE": "", "NEO_DATA": str(tmp_path),
                                    "NEO_ETC": str(tmp_path)})
    return log.read_text().splitlines()


def test_a_new_install_without_a_feed_still_listens(tmp_path):
    assert _step_feed(tmp_path, "") == ["enable --now neo-updater.path"]


def test_a_new_install_with_a_feed_listens_and_checks_it(tmp_path):
    assert _step_feed(tmp_path, "https://feed.example.org") == [
        "enable --now neo-updater.path", "enable --now neo-updater.timer"]


def test_an_open_install_checks_its_feed_too(tmp_path):
    (tmp_path / "neo.env").write_text("NEO_FEED_URL=https://feed.example.org\n")
    assert _step_feed(tmp_path, "") == ["enable --now neo-updater.path", "enable --now neo-updater.timer"]


def _ops(tmp_path, monkeypatch, *, root=True, unit=True):
    monkeypatch.setattr(nu, "SYSTEMD_DIR", tmp_path)
    monkeypatch.setattr(nu.os, "geteuid", lambda: 0 if root else 1000)
    if unit:
        (tmp_path / "neo-updater.path").write_text("[Path]\n")
    calls = []
    monkeypatch.setattr(nu.subprocess, "run", lambda cmd, **k: calls.append(cmd)
                        or subprocess.CompletedProcess(cmd, 1, "", "masked"))
    ops = nu.SystemOps(nu.Layout(str(tmp_path / "opt"), str(tmp_path / "var"), str(tmp_path / "etc")))
    return ops, calls


def test_the_updater_turns_its_own_trigger_back_on(tmp_path, monkeypatch):
    ops, calls = _ops(tmp_path, monkeypatch)
    ops.watch_requests()                     # and a masked unit is not an error
    assert calls == [["systemctl", "enable", "--now", "neo-updater.path"]]


@pytest.mark.parametrize("kw", [{"root": False}, {"unit": False}])
def test_it_leaves_other_boxes_alone(tmp_path, monkeypatch, kw):
    ops, calls = _ops(tmp_path, monkeypatch, **kw)
    ops.watch_requests()
    assert calls == []


@pytest.mark.parametrize("args,heals", [(["--from-request"], True), (["--status"], False)])
def test_every_scheduled_run_heals_it(tmp_path, monkeypatch, args, heals):
    """The hourly timer is on where the trigger is off, so this is what repairs
    a server that was already installed."""
    for k, d in (("NEO_ROOT", "opt"), ("NEO_DATA", "var"), ("NEO_ETC", "etc")):
        (tmp_path / d).mkdir()
        monkeypatch.setenv(k, str(tmp_path / d))
    monkeypatch.delenv("NEO_FEED_URL", raising=False)
    seen = []
    monkeypatch.setattr(nu.SystemOps, "watch_requests", lambda self: seen.append(1))
    nu.main(args)
    assert bool(seen) is heals


def test_nobody_listening_is_said_plainly_with_the_fix(tmp_path, monkeypatch):
    monkeypatch.setattr(pk, "PICKUP_SECS", 0)
    pk.request(tmp_path, branch="selfmod/x", sha="a" * 40, by="a@example.org", approval_id=3)
    with pytest.raises(pk.Refused) as e:
        pk.wait(tmp_path, 3, "a" * 40)
    assert e.value.environmental
    assert "systemctl enable --now neo-updater.path" in str(e.value)
    assert not (tmp_path / "update-request.json").exists()


def test_the_watcher_for_app_keys_is_turned_on_by_an_update(tmp_path, monkeypatch):
    ops, calls = _ops(tmp_path, monkeypatch)
    (tmp_path / "neo-app-keys.path").write_text("[Path]\n")
    ops.watch_requests()
    assert calls == [["systemctl", "enable", "--now", u]
                     for u in ("neo-updater.path", "neo-app-keys.path")]
