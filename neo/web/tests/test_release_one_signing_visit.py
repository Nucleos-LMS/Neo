"""Both builds of a release, the public one and this server's own copy, are
ready before anybody signs, so one run of the Mac script covers them."""
from __future__ import annotations

import fcntl
import importlib.util
import json
import threading
from pathlib import Path

import pytest

from neo.release import desktop_local as dl
from neo.release import desktop_publish as dp
from neo.release import job as rj
from neo.web.tests.test_desktop_two_keys_split_publish import A, B, C

_spec = importlib.util.spec_from_file_location(
    "_visit_harness", Path(__file__).with_name("test_release_job_update_keys.py"))
jobs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(jobs)
box, keyed, cut, attach = jobs.box, jobs.keyed, jobs.cut, jobs.attach


@pytest.fixture()
def server(tmp_path, monkeypatch):
    """This server's address and the folder its devices are served from."""
    served = tmp_path / "served-desktop"
    monkeypatch.setenv("NEO_DESKTOP_STATIC_DIR", str(served))
    monkeypatch.setenv("NEO_PUBLIC_BASE_URL", "https://neo.example.test")
    monkeypatch.setenv("NEO_DESKTOP_REG_VENDOR", "Neo")
    return served


def on_stable(monkeypatch, box, version):
    monkeypatch.setattr(dl, "stable_desktop", lambda: {
        "release": "2026.1.1.1", "sha": box.sha, "desktop": version})


def version_of(build):
    return json.loads((dp.build_dir(build) / "manifest.json").read_text())["version"]


def test_one_visit_signs_both_and_stable_needs_no_second(server, keyed, cut, tmp_path, monkeypatch):
    j = cut(keyed)
    assert j["state"] == "refused" and cut.steps == [], j
    one, own = j["desktop"]["waiting"], j["desktop"]["waiting_own"]
    assert one["manifest_sha256"] != own["manifest_sha256"] and one["build"] != own["build"]
    for w in (one, own):
        assert w["build"] in j["error"] and w["manifest_sha256"] in j["error"]
    again = cut(keyed)["desktop"]
    assert (again["waiting"], again["waiting_own"]) == (one, own), "asking again made a new build"
    attach(one["build"], A, tmp_path)
    attach(own["build"], A, tmp_path)
    assert cut(keyed)["state"] == "done"
    assert not (server / "manifest.json").exists(), "served before the release is on stable"
    on_stable(monkeypatch, keyed, version_of(one["build"]))
    r = dl.sync()
    assert r["state"] == "updated", r
    assert dp.describe(server)["manifest_sha256"] == own["manifest_sha256"]
    assert dp.check(server)["signer"] == dp.fingerprint(A.raw)


def test_the_release_never_waits_for_the_own_copy(server, keyed, cut, tmp_path, monkeypatch):
    j = cut(keyed)
    attach(j["desktop"]["waiting"]["build"], A, tmp_path)
    j2 = cut(keyed)
    assert j2["state"] == "done" and "waiting_own" not in j2["desktop"]
    on_stable(monkeypatch, keyed, version_of(j["desktop"]["waiting"]["build"]))
    r = dl.sync()  # as before: it asks when its turn comes, for the same build
    assert r["state"] == "waiting", r
    assert r["manifest_sha256"] == j["desktop"]["waiting_own"]["manifest_sha256"]


def test_each_signature_fits_only_its_own_build(server, keyed, cut, tmp_path):
    d = cut(keyed)["desktop"]
    sig = tmp_path / "s"
    sig.write_text(A.sign((dp.build_dir(d["waiting"]["build"]) / "manifest.json").read_bytes()))
    with pytest.raises(dp.PublishError, match="matches none"):
        dp.attach(d["waiting_own"]["build"], sig)


def test_trouble_with_the_own_copy_does_not_hold_the_release(server, keyed, cut, monkeypatch):
    monkeypatch.setattr(dl, "public_base", lambda: "")
    j = cut(keyed)
    assert j["desktop"]["waiting"] and "waiting_own" not in j["desktop"], j
    assert "public_base_url" in j["desktop"]["own_copy_error"] and "own copy" not in j["error"]


def test_no_own_build_when_this_server_is_up_to_date(server, keyed, cut, monkeypatch):
    server.mkdir()
    (server / "manifest.json").write_text('{"version": "99.0.0"}')
    monkeypatch.setattr(dl, "build_stamped", lambda sha, **k: pytest.fail("built for nothing"))
    assert "waiting_own" not in cut(keyed)["desktop"]


def test_without_a_key_nothing_extra_is_built(server, box, cut, monkeypatch):
    monkeypatch.setattr(dl, "build_stamped", lambda sha, **k: pytest.fail("built for nothing"))
    assert cut(box)["state"] == "done"


def test_leaving_echo_out_of_the_release_keeps_it_in_the_own_copy(server, keyed, cut, monkeypatch):
    monkeypatch.setenv("NEO_RELEASE_DESKTOP_LEGACY_ECHO", "0")
    d = cut(keyed)["desktop"]
    assert not list(dp.build_dir(d["waiting"]["build"]).glob("Echo*"))
    assert list(dp.build_dir(d["waiting_own"]["build"]).glob("Echo*"))
    assert cut(keyed)["desktop"]["waiting"] == d["waiting"]


def test_two_jobs_never_build_the_own_copy_at_once(server, monkeypatch):
    started = threading.Event()
    monkeypatch.setattr(rj, "build_desktop", lambda *a, **k: started.set() or (server, False))
    root = rj.out_dir() / "desktop-cache-stamped"
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".lock", "w") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        t = threading.Thread(target=dl.build_stamped, args=("a" * 40,))
        t.start()
        assert not started.wait(0.5)
        fcntl.flock(other, fcntl.LOCK_UN)
        t.join(10)
    assert started.is_set()


def test_a_busy_own_copy_never_delays_what_to_sign(server, keyed, cut):
    root = rj.out_dir() / "desktop-cache-stamped"
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".lock", "w") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        j = cut(keyed)
    assert j["state"] == "refused" and j["desktop"]["waiting"]
    assert "another job" in j["desktop"]["own_copy_error"]


def test_what_to_sign_is_recorded_before_the_second_build(server, keyed, cut, monkeypatch):
    seen = []
    real = rj._write_job
    monkeypatch.setattr(rj, "_write_job", lambda i, d: seen.append(json.dumps(d)) or real(i, d))
    monkeypatch.setattr(dl, "build_stamped", lambda sha, **k: seen.append("own build"))
    cut(keyed)
    assert '"waiting"' in seen[seen.index("own build") - 1]


def test_the_own_copy_names_the_key_its_devices_know(server, keyed, cut):
    server.mkdir()
    (server / "manifest.json").write_text(json.dumps({"version": "0.0.1", "update_keys": [B.raw]}))
    j = cut(keyed)
    assert j["desktop"]["waiting_own"]["sign_with"] == [dp.fingerprint(B.raw)]
    assert f"key {dp.fingerprint(B.raw)}" in j["error"]


@pytest.mark.parametrize("damaged", ["{broken", '{"version": "0.0.1", "update_keys": []}'])
def test_a_damaged_served_list_does_not_hide_the_own_copy(server, keyed, cut, damaged):
    server.mkdir()
    (server / "manifest.json").write_text(damaged)
    j = cut(keyed)
    assert "own_copy_error" not in j["desktop"], j
    assert j["desktop"]["waiting_own"]["manifest_sha256"] in j["error"]


def test_no_signature_is_asked_that_could_not_work(server, keyed, cut):
    server.mkdir()
    (server / "manifest.json").write_text(json.dumps({"version": "0.0.1", "update_keys": [C.raw]}))
    j = cut(keyed)
    assert j["desktop"]["waiting"] and "waiting_own" not in j["desktop"]
    assert "shares no update key" in j["desktop"]["own_copy_error"] and "own copy" not in j["error"]
