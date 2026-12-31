"""An open install: a feed address, no invite. Settings > Updates and the updater read
the feed's public paths, with the same signature checks as an invited server."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from neo.core import neo_feed_client as fc
from neo.web.tests.test_neo_update_big_packages import (  # noqa: F401
    NEW, OLD, env, feed, first, nu)

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture
def open_box(env, feed):  # noqa: F811
    """The feed answers only on its open paths; the pointer names the invited one."""
    first(env, OLD)
    env.ops.calls.clear()
    tar, sig = env.build(NEW)
    feed.offer(env.sign_pointer, tar, sig.read_bytes())
    feed.files = {re.sub(r"^/v1/", "/v1/open/", k): v for k, v in feed.files.items()}
    env.feed, env.tar = feed, tar
    return env


def test_an_open_install_updates_without_an_invite(open_box):
    assert open_box.up._feed_client() is None
    assert open_box.up.run_feed_update(honour_settings=False)["ok"]
    assert open_box.L.current_version() == NEW


@pytest.mark.parametrize("what", ["pointer", "package"])
def test_a_bad_signature_on_the_open_paths_is_refused(open_box, what):
    f = open_box.feed.files
    if what == "pointer":
        f["/v1/open/channels/stable.json.sig"] = b"00" * 64
    else:
        f[f"/v1/open/artifacts/{open_box.tar.name}.sig"] = b"00" * 64
    with pytest.raises(nu.UpdateError, match="signature"):
        open_box.up.run_feed_update(honour_settings=False)
    assert open_box.L.current_version() == OLD and open_box.ops.calls == []
    assert [p.name for p in open_box.L.releases.iterdir()] == [OLD]


def test_check_now_reads_the_open_channel_or_a_plain_mirror(open_box, tmp_path):
    c = fc.FeedClient(tmp_path / "nobody")
    out = c.check_open(open_box.feed.url)
    assert out["pointer"]["version"] == NEW and out["pointer_sig"] and out["channel"] == "stable"
    open_box.feed.files = {k.replace("/open/", "/"): v for k, v in open_box.feed.files.items()}
    assert c.check_open(open_box.feed.url)["pointer"]["version"] == NEW
    open_box.feed.files = {}
    with pytest.raises(fc.FeedClientError, match="404"):
        c.check_open(open_box.feed.url)
    with pytest.raises(fc.FeedClientError, match="channel"):
        c.check_open(open_box.feed.url, "../x")


def test_the_installer_keeps_the_open_feed_for_updates(tmp_path):
    src = (REPO / "neo/install/install.sh").read_text()
    block = re.search(r'^  if \[ -z "\$FEED" \].*?^  fi\n', src, re.S | re.M)
    assert block, "the open install's feed block moved"
    sh = f'set -eu\nenv_default() {{ echo "$1=$2"; }}\nlog() {{ :; }}\n{block.group(0)}'
    out = subprocess.run(["bash", "-c", sh], text=True, capture_output=True, check=True, env={
        **os.environ, "FEED": "", "NEO_DESKTOP_FEED_URL": "https://feed.example.org/api/neo/feed"}).stdout
    assert "NEO_FEED_URL=https://feed.example.org/api/neo/feed" in out.split()


def test_a_failed_download_does_not_stay_on_downloading(open_box):
    del open_box.feed.files[f"/v1/open/artifacts/{open_box.tar.name}"]
    with pytest.raises(Exception, match="404"):
        open_box.up.run_feed_update(honour_settings=False)
    st = open_box.up.status.read()
    assert st["state"] == "idle" and "404" in st["error"]
    assert st["progress"]["result"] == "failed" and "404" in st["progress"]["reason"]
    assert open_box.L.current_version() == OLD


@pytest.mark.parametrize("case,result,words", [
    ("stranger", "failed", "signature"), ("gone", "failed", "404"), ("same", "up-to-date", ""), ("none", "failed", "feed")])
def test_a_press_that_installs_nothing_says_how_it_ended(open_box, monkeypatch, case, result, words):
    f, up = open_box.feed.files, open_box.up
    if case == "stranger":
        f["/v1/open/channels/stable.json.sig"] = b"00" * 64
    elif case == "gone":
        f.clear()
    elif case == "same":
        monkeypatch.setattr(up, "check_feed", lambda *a: {"version": OLD, "_newer": False})
    else:
        monkeypatch.setattr(up, "check_feed", lambda *a: setattr(up, "no_feed", True))
    if case in ("stranger", "gone"):
        with pytest.raises(Exception, match=words):
            up.run_feed_update(honour_settings=False)
    else:
        up.run_feed_update(honour_settings=False)
    st = up.status.read()
    p = st["progress"]
    assert st["state"] == "idle"  # the page shows any other state as an install still running
    assert (p["active"], p["result"]) == (False, result) and words in (p.get("reason") or "")


def test_a_press_does_not_end_another_updaters_record(open_box):
    open_box.up.status.begin_install(from_version=OLD, to_version=NEW)
    open_box.feed.files.clear()
    with pytest.raises(Exception, match="404"):
        open_box.up.run_feed_update(honour_settings=False)
    assert open_box.up.status.read()["progress"]["active"]
