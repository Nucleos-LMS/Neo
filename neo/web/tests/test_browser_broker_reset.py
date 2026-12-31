"""browser_broker.reset() is for tests and refuses a real store (a
script without the temp setting wiped the live record). Every "live" folder
here is a stand-in."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from neo.domain import browser_broker as bb

SETTING = "NEO_BROWSER_BROKER_DIR"


def files(d: Path) -> dict:
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino) for p in d.iterdir()}


@pytest.fixture
def live(tmp_path, monkeypatch):
    """A stand-in install, with a tab on its record."""
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "install"))
    monkeypatch.delenv(SETTING, raising=False)
    monkeypatch.delenv("ECHO_BROWSER_BROKER_DIR", raising=False)
    lease = bb.acquire(task=7, requester="ann@corp-a.example", surface="device", slug="shop",
                       site="shop.example.net", device_id="mac-1")
    bb.register_tab(lease["id"], "T1", "https://shop.example.net/")
    d = tmp_path / "install/web-data/browser-broker"
    assert bb.store_dir() == d and (d / "state.json").is_file()
    return d


def refused(d: Path) -> str:
    before = files(d)
    with pytest.raises(bb.Refused) as e:
        bb.reset()
    assert e.value.code == "live_store"
    assert files(d) == before                    # not even the lock file or a tidy-up
    return str(e.value)


def test_without_the_temp_setting(live):
    assert SETTING in refused(live)


def test_an_empty_setting_is_no_setting(live, monkeypatch):
    monkeypatch.setenv(SETTING, "")
    refused(live)


@pytest.mark.parametrize("name", [SETTING, "ECHO_BROWSER_BROKER_DIR"])
@pytest.mark.parametrize("way", ["named", "dots", "link", "link to its parent", "relative"])
def test_the_setting_leads_there(live, monkeypatch, tmp_path, name, way):
    link = tmp_path / "link"
    to = {"named": live, "dots": live.parent / "x/../browser-broker", "link": link,
          "link to its parent": link / "browser-broker", "relative": Path("browser-broker")}[way]
    if way.startswith("link"):
        link.symlink_to(live if way == "link" else live.parent)
    monkeypatch.chdir(live.parent)
    monkeypatch.setenv(name, str(to))
    assert "own record" in refused(live)


def test_the_installs_own_folder_is_the_link(live, monkeypatch, tmp_path):
    real = live.rename(tmp_path / "elsewhere")
    live.symlink_to(real)
    monkeypatch.setenv(SETTING, str(real))
    refused(real)


def test_another_installs_folder(live, monkeypatch, tmp_path):
    """NEO_DATA was moved to a temp folder, the setting still names the real one."""
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setenv("NEO_DATA", str(temp / "data"))
    monkeypatch.setenv(SETTING, str(live))
    assert "not in the temp folder" in refused(live)
    (temp / "link").symlink_to(live)
    monkeypatch.setenv(SETTING, str(temp / "link"))
    refused(live)


def test_nothing_is_made_where_there_was_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "install"))
    monkeypatch.delenv(SETTING, raising=False)
    with pytest.raises(bb.Refused):
        bb.reset()
    assert not (tmp_path / "install").exists()


def test_a_tests_own_folder_is_reset(live, monkeypatch, tmp_path):
    before = files(live)
    monkeypatch.setenv(SETTING, str(tmp_path / "mine"))
    bb.reset()                                   # a new folder is fine
    bb.acquire(task=7, requester="ann@corp-a.example", surface="server", slug="shop")
    assert bb.snapshot()["leases"]
    bb.reset()
    assert bb.snapshot() == bb._empty() and files(live) == before


def test_the_mistake_itself(live):
    """A plain script, outside pytest, that forgot the setting."""
    before = files(live)
    env = {k: v for k, v in os.environ.items() if not k.endswith("_BROWSER_BROKER_DIR")}
    r = subprocess.run(
        [sys.executable, "-c", "from neo.domain import browser_broker as bb\n"
         "print(bb.store_dir())\nbb.reset()"],
        env={**env, "PYTHONPATH": str(Path(bb.__file__).parents[2])},
        capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == str(live)
    assert r.returncode and "reset() is for tests" in r.stderr
    assert files(live) == before
