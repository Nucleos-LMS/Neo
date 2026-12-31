"""The release job when update keys are built into the desktop apps: it builds,
stops, and releases only after a valid signature made elsewhere.

Runs the real publish script with stand-in tools (test_release_desktop_complete).
Every key here is made for the test and thrown away.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import shutil
import tarfile
import zipfile
from pathlib import Path

import pytest

from neo.release import desktop_publish as dp
from neo.release import job as rj
from neo.web.tests.test_desktop_two_keys_split_publish import A, B, C
from neo.web.tests.test_neo_release_desktop_local import fake_build

_spec = importlib.util.spec_from_file_location(
    "_complete_harness2", Path(__file__).with_name("test_release_desktop_complete.py"))
complete = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(complete)
box = complete.box
KEY = "NEO_DESKTOP_SIGNING_KEY"

# The stand-in packager, also putting the key files in the app as the real one does.
_WITH_KEYS = complete._PACKAGER + """
for f in pathlib.Path(".").glob("update_pubkey*.pem"):
    shutil.copy(f, code / f.name)
"""


@pytest.fixture()
def keyed(box, tmp_path):
    complete.harness._exe(tmp_path / "bin" / "node-packager", _WITH_KEYS)
    pin(box, A, B)
    return box


def pin(box, *keys):
    for name, k in zip(("update_pubkey.pem", "update_pubkey_spare.pem"), keys):
        (box.repo / "desktop" / name).write_text(k.pem)
    complete._git(box.repo, "add", "-A")
    complete._git(box.repo, "commit", "-q", "-m", "pin")
    box.sha = complete._git(box.repo, "rev-parse", "HEAD")


@pytest.fixture()
def cut(monkeypatch):
    """Run cut-beta; .steps is what it got to."""
    steps = []
    monkeypatch.setattr(rj, "check_gates", lambda: {})
    monkeypatch.setattr(rj, "installed_test", lambda sha: steps.append("test") or {"passed": 1})
    monkeypatch.setattr(rj, "_run_cli", lambda args, *a, **k: steps.append("cut") or {
        "rc": 0, "result": {}, "stderr": ""})

    def go(box):
        steps.clear()
        return rj.run("cut-beta", sha=box.sha)
    go.steps = steps
    return go


def attach(build, key, tmp_path):
    f = tmp_path / "made-elsewhere.sig"
    f.write_text(key.sign((dp.build_dir(build) / "manifest.json").read_bytes()))
    return dp.attach(build, f)


@pytest.mark.parametrize("signer", [A, B])
def test_it_builds_waits_then_releases_once_signed(keyed, cut, tmp_path, signer):
    j = cut(keyed)
    assert j["state"] == "refused" and cut.steps == [], j
    w = j["desktop"]["waiting"]
    raw = (dp.build_dir(w["build"]) / "manifest.json").read_bytes()
    assert w["manifest_sha256"] == hashlib.sha256(raw).hexdigest()
    assert json.loads(raw)["update_keys"] == [A.raw, B.raw]
    # asking again gives the same build: another one would need another signature
    assert cut(keyed)["desktop"] == {**j["desktop"], "reused": True} and cut.steps == []
    attach(w["build"], signer, tmp_path)
    j = cut(keyed)
    assert j["state"] == "done" and cut.steps[0] == "test" and "cut" in cut.steps, j
    assert (dp.build_dir(w["build"]) / "manifest.json").read_bytes() == raw


@pytest.mark.parametrize("bad", ["stranger", "junk", "changed list", "changed file"])
def test_a_bad_signature_never_releases(keyed, cut, tmp_path, bad):
    d = dp.build_dir(cut(keyed)["desktop"]["waiting"]["build"])
    raw, sig = (d / "manifest.json").read_bytes(), d / "manifest.json.sig"
    sig.write_text({"stranger": C.sign(raw), "junk": "%%"}.get(bad, A.sign(raw)))
    if bad == "changed list":
        (d / "manifest.json").write_bytes(raw + b" ")
    if bad == "changed file":
        (d / "Neo-Setup.exe").write_bytes(b"MZ swapped")
    j = cut(keyed)
    assert j["state"] == "failed" and cut.steps == [], j


def test_a_signature_lost_during_the_long_test_still_stops_it(keyed, cut, tmp_path, monkeypatch):
    build = cut(keyed)["desktop"]["waiting"]["build"]
    attach(build, A, tmp_path)
    monkeypatch.setattr(rj, "installed_test", lambda sha: (
        dp.build_dir(build) / "manifest.json.sig").unlink() or {"passed": 1})
    assert cut(keyed)["state"] == "refused" and "cut" not in cut.steps


def test_a_server_key_that_is_not_built_in_is_named_first(keyed, cut, tmp_path, monkeypatch):
    k = tmp_path / "secret-place.pem"
    k.write_text(C.private_pem())
    monkeypatch.setenv(KEY, str(k))
    j = cut(keyed)
    assert j["state"] == "failed" and cut.steps == [] and KEY in j["error"], j
    assert "secret-place" not in json.dumps(j)


def test_with_a_built_in_key_on_the_server_nothing_waits(keyed, cut, tmp_path, monkeypatch):
    k = tmp_path / "k.pem"
    k.write_text(B.private_pem())
    monkeypatch.setenv(KEY, str(k))
    j = cut(keyed)
    assert j["state"] == "done" and "waiting" not in j["desktop"], j


def test_new_keys_in_the_commit_mean_a_new_build(keyed, cut, tmp_path):
    first = cut(keyed)["desktop"]["waiting"]
    pin(keyed, B, C)
    second = cut(keyed)["desktop"]["waiting"]
    assert first["manifest_sha256"] != second["manifest_sha256"]


def test_without_a_key_it_is_as_before(box, cut):
    j = cut(box)
    assert j["state"] == "done" and cut.steps[0] == "test" and "waiting" not in j["desktop"], j
    d = rj.out_dir() / "desktop-cache" / j["desktop"]["key"]
    assert "update_keys" not in json.loads((d / "manifest.json").read_text())
    assert not (d / "manifest.json.sig").exists()


def test_a_build_without_an_app_list_is_refused_by_the_release_tool(tmp_path):
    import neo_release as nr
    d = fake_build(tmp_path / "b", "0.9.0")
    (d / "manifest.json").unlink()
    with pytest.raises(nr.ReleaseError, match="manifest.json"):
        nr.stage_desktop(d, tmp_path / "out", [])


# ------------------------------------------- the keys inside the apps

def test_keyed_apps_with_a_list_that_names_no_key_are_refused(keyed, tmp_path):
    """Every app from this build would refuse its next update."""
    d, _ = rj.build_desktop(keyed.sha)
    m = json.loads((d / "manifest.json").read_text())
    m.pop("update_keys")
    (d / "manifest.json").write_text(json.dumps(m))
    with pytest.raises(dp.PublishError, match="not the ones the update list names"):
        dp.check(d)


def _archive(path: Path, name: str, body: bytes, link: bool = False) -> None:
    if path.suffix == ".zip":
        with zipfile.ZipFile(path, "w") as z:
            i = zipfile.ZipInfo(name)
            i.external_attr = (0o120777 if link else 0o100644) << 16
            z.writestr(i, body)
        return
    with tarfile.open(path, "w:gz") as t:
        i = tarfile.TarInfo(name)
        if link:
            i.type, i.linkname = tarfile.SYMTYPE, "elsewhere"
        else:
            i.size = len(body)
        t.addfile(i, None if link else io.BytesIO(body))


@pytest.mark.parametrize("file, inside", [
    ("Neo-0.9.0-arm64.tgz", "Neo.app/Contents/Resources/app/update_pubkey.pem"),
    ("Neo-mac-Intel.zip", "Neo.app/Contents/Resources/app/update_pubkey_spare.pem"),
    ("Neo-0.9.0-win-x64.tgz", "Neo-win32-x64/resources/app/update_pubkey.pem")])
@pytest.mark.parametrize("what", ["key", "junk", "link", "huge"])
def test_a_key_in_any_one_app_is_noticed(tmp_path, file, inside, what):
    d = fake_build(tmp_path / "b", "0.9.0")
    body = {"junk": b"junk", "huge": b"x" * 70000}.get(what, A.pem.encode())
    _archive(d / file, inside, body, link=what == "link")
    with pytest.raises(dp.PublishError, match=file.replace(".", r"\.")):
        dp.check(d)


def test_an_app_without_a_key_is_fine(tmp_path):
    d = fake_build(tmp_path / "b", "0.9.0")
    _archive(d / "Neo-mac-Intel.zip", "Neo.app/Contents/Resources/app/main.js", b"1;")
    assert dp.check(d) == {"required": False}


# ------------------------------------------- the whole way round

@pytest.mark.parametrize("which", ["current", "spare"])
def test_whole_way_with_the_mac_script(box, cut, tmp_path, monkeypatch, which):
    """Keys made by the Mac script, built in by the real build script, the list
    signed by the Mac script, released by the job, taken by the app's code."""
    from neo.web.tests import test_update_key_mac_script as ms
    if any(not shutil.which(t) for t in ms.NEEDS):
        pytest.skip("needs perl, node, ssh")
    complete.harness._exe(tmp_path / "bin" / "node-packager", _WITH_KEYS)
    home = tmp_path / "signer-mac"
    home.mkdir()
    code, out = ms.at_terminal(home, ["create"],
                               ms.twice(ms.PW["current"]) + ms.twice(ms.PW["spare"]))
    assert code == 0, out
    cur, spare = ms.pem(home, "current"), ms.pem(home, "spare")
    pin(box, *(type("K", (), {"pem": p}) for p in (cur, spare)))
    build = cut(box)["desktop"]["waiting"]["build"]
    sent = home / "manifest.json"
    shutil.copy(dp.build_dir(build) / "manifest.json", sent)
    code, out = ms.sign(home, sent, which=which, ver=complete.VER)
    assert code == 0, out
    dp.attach(build, home / "manifest.json.sig")
    assert cut(box)["state"] == "done"
    d = dp.build_dir(build)
    raw, sig = (d / "manifest.json").read_text(), (d / "manifest.json.sig").read_text()
    # the real node again, not the build's stand-in
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    got = ms.app(tmp_path, {"live": {"raw": raw, "sig": sig},
                            "altered": {"raw": raw.replace(complete.VER, "99.0.0"), "sig": sig},
                            "unsigned": {"raw": raw, "sig": None}}, cur, spare)
    assert got["live"]["v"] == complete.VER
    assert ms.refused(got["altered"]) and ms.refused(got["unsigned"])
