"""Two pinned desktop update keys (current and spare), and building apart from
publishing: a build waits, unsigned, until a signature made elsewhere is
attached, and publishing checks it. With no key pinned nothing changes.

Every key here is invented in the test. Nothing is packaged or published.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[3]
for p in (str(REPO), str(REPO / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.release import desktop_local as dl  # noqa: E402
from neo.release import desktop_manifest as dm  # noqa: E402
from neo.release import desktop_publish as dp  # noqa: E402
from neo.release import job as rj  # noqa: E402
from neo.web.tests.test_neo_release_desktop_local import (  # noqa: E402,F401
    env, fake_build, put_stable, served)

DESK = REPO / "desktop"
PUBLISH = REPO / "tools" / "publish_desktop.sh"
BASE = "https://neo.example.test"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not available")


class Key:
    def __init__(self):
        self.priv = Ed25519PrivateKey.generate()
        pub = self.priv.public_key()
        self.pem = pub.public_bytes(ser.Encoding.PEM, ser.PublicFormat.SubjectPublicKeyInfo).decode()
        self.raw = base64.b64encode(pub.public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw)).decode()

    def private_pem(self) -> str:
        return self.priv.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8,
                                       ser.NoEncryption()).decode()

    def sign(self, data: bytes) -> str:
        return base64.b64encode(self.priv.sign(data)).decode()


A, B, C = Key(), Key(), Key()


def desk(d: Path, current: str | None = None, spare: str | None = None) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    if current is not None:
        (d / "update_pubkey.pem").write_text(current)
    if spare is not None:
        (d / "update_pubkey_spare.pem").write_text(spare)
    return d


def keyed_build(root: Path, ver: str, *keys: Key, signer: Key | None = None) -> Path:
    """fake_build plus what publish_desktop.sh adds when keys are pinned."""
    d = fake_build(root / f"b{ver}", ver)
    k = desk(root / f"k{ver}", *(x.pem for x in keys))
    dm.pin_files(d)
    dm.add_keys(k, d)
    if signer:
        (d / "manifest.json.sig").write_text(signer.sign((d / "manifest.json").read_bytes()))
    return d


# ---------------------------------------------------------------- the app

HARNESS = """
const Module = require('module');
const load = Module._load;
Module._load = function (r) {
  if (r === 'electron') return { app: { getVersion: () => '0.4.0' }, BrowserWindow: { getAllWindows: () => [] } };
  return load.apply(this, arguments);
};
const cases = JSON.parse(process.env.CASES);
const u = require(process.env.UPDATER_JS);
(async () => {
  const out = {};
  for (const [k, c] of Object.entries(cases)) {
    const asked = [];
    global.fetch = async (url) => {
      asked.push(url.split('/').pop());
      if (url.endsWith('.sig')) return c.sig === null ? { ok: false, status: 404 } : { ok: true, text: async () => c.sig };
      return { ok: true, text: async () => c.raw };
    };
    try { out[k] = { v: (await u.fetchManifest('https://neo.example.test')).version }; }
    catch (e) { out[k] = { err: String(e.message) }; }
    out[k].asked = asked;
  }
  try { out.trust = u.assertUpdateTrusted(); } catch (e) { out.trust = String(e.message); }
  console.log(JSON.stringify(out));
})();
"""


def app(tmp: Path, cases: dict, current=None, spare=None) -> dict:
    d = desk(tmp / "app", current, spare)
    for f in DESK.glob("*.js"):
        shutil.copy(f, d / f.name)
    shutil.copy(DESK / "package.json", d / "package.json")
    r = subprocess.run(["node", "-e", HARNESS], capture_output=True, text=True, timeout=60,
                       env={"UPDATER_JS": str(d / "updater.js"), "CASES": json.dumps(cases),
                            "HOME": str(tmp), "PATH": os.environ["PATH"]})
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


RAW = json.dumps({"version": "0.9.0", "files": {}})
CASES = {"a": {"raw": RAW, "sig": A.sign(RAW.encode())},
         "b": {"raw": RAW, "sig": B.sign(RAW.encode())},
         "stranger": {"raw": RAW, "sig": C.sign(RAW.encode())},
         "changed": {"raw": RAW.replace("0.9.0", "9.9.9"), "sig": B.sign(RAW.encode())},
         "none": {"raw": RAW, "sig": None}}


def refused(r):
    return "signature missing or invalid" in r.get("err", "")


@needs_node
def test_app_takes_an_update_signed_by_either_pinned_key(tmp_path):
    out = app(tmp_path, CASES, A.pem, B.pem)
    assert out["a"]["v"] == out["b"]["v"] == "0.9.0"
    assert all(refused(out[k]) for k in ("stranger", "changed", "none"))
    assert out["trust"] is True


@needs_node
def test_app_with_one_key_does_not_take_the_other(tmp_path):
    out = app(tmp_path, CASES, A.pem)
    assert out["a"]["v"] == "0.9.0" and refused(out["b"])


@needs_node
def test_app_with_only_the_spare_still_demands_a_signature(tmp_path):
    out = app(tmp_path, CASES, None, B.pem)
    assert out["b"]["v"] == "0.9.0" and refused(out["a"]) and refused(out["none"])


@needs_node
def test_a_broken_key_file_never_turns_checking_off(tmp_path):
    out = app(tmp_path / "1", CASES, "not a key")
    assert all(refused(out[k]) for k in CASES)
    out = app(tmp_path / "2", CASES, "not a key", B.pem)
    assert out["b"]["v"] == "0.9.0" and refused(out["none"])


@needs_node
def test_app_without_a_key_behaves_as_today(tmp_path):
    out = app(tmp_path, CASES)
    assert out["none"] == {"v": "0.9.0", "asked": ["manifest.json"]}
    assert out["trust"] == "update available but unsigned; signing key not pinned"


# ------------------------------------------------- the keys in the manifest

def test_no_key_leaves_the_manifest_untouched(tmp_path):
    d = fake_build(tmp_path / "b", "0.9.0")
    before = (d / "manifest.json").read_bytes()
    assert dm.add_keys(desk(tmp_path / "k"), d) == 0
    assert dm.add_keys(desk(tmp_path / "k2", "", " \n"), d) == 0
    assert (d / "manifest.json").read_bytes() == before


def test_keys_and_every_download_are_recorded(tmp_path):
    d = keyed_build(tmp_path, "0.9.0", A, B)
    m = json.loads((d / "manifest.json").read_text())
    assert m["update_keys"] == [A.raw, B.raw]
    for n in ("Neo-0.9.0-arm64.tgz", "Neo-Setup.exe", "Neo-mac-Intel.zip", "Neo-mac-Intel.tgz"):
        assert m["files"][n]["sha256"] == hashlib.sha256((d / n).read_bytes()).hexdigest()
    # the platform sections, which every updater reads, are as before
    assert m["mac"] == json.loads((fake_build(tmp_path / "x", "0.9.0") / "manifest.json").read_text())["mac"]


@pytest.mark.parametrize("pems", [("not a key",), (A.private_pem(),), (A.pem, A.pem),
                                  (A.pem, "junk"), (A.pem + A.private_pem(),),
                                  (A.pem.replace("PUBLIC", "RSA PUBLIC"),)])
def test_a_bad_key_file_stops_the_build(tmp_path, pems):
    with pytest.raises(dm.KeyFileError) as e:
        dm.pinned_keys(desk(tmp_path, *pems))
    body = A.private_pem().splitlines()[1]
    assert body not in str(e.value)


def test_a_key_file_that_is_a_link_or_unreadable_stops_the_build(tmp_path):
    d = desk(tmp_path / "k")
    (d / "update_pubkey.pem").symlink_to(tmp_path / "gone")
    with pytest.raises(dm.KeyFileError):
        dm.pinned_keys(d)


# --------------------------------------------------------- checking a build

def test_unkeyed_build_over_unkeyed_needs_nothing(env):
    assert dp.check(fake_build(env / "b", "0.9.0"), served(env)) == {"required": False}


def test_a_build_with_keys_waits_for_a_signature(env):
    with pytest.raises(dp.SignatureNeeded):
        dp.check(keyed_build(env, "0.9.0", A, B), served(env))


@pytest.mark.parametrize("signer", [A, B])
def test_either_pinned_key_may_sign(env, signer):
    r = dp.check(keyed_build(env, "0.9.0", A, B, signer=signer), served(env))
    assert r["required"] and r["signer"] == dp.fingerprint(signer.raw)


@pytest.mark.parametrize("bad", ["stranger", "empty", "junk", "short", "other manifest"])
def test_a_wrong_signature_is_refused(env, bad):
    b = keyed_build(env, "0.9.0", A, B)
    raw = (b / "manifest.json").read_bytes()
    (b / "manifest.json.sig").write_text({
        "stranger": C.sign(raw), "empty": "", "junk": "%%%", "short": A.sign(raw)[:40],
        "other manifest": A.sign(raw + b" ")}[bad])
    with pytest.raises(dp.PublishError):
        dp.check(b, served(env))


@pytest.mark.parametrize("name", ["Neo-0.9.0-arm64.tgz", "Neo-Setup.exe", "Neo-mac-Intel.zip"])
def test_a_download_changed_after_signing_is_refused(env, name):
    b = keyed_build(env, "0.9.0", A, signer=A)
    (b / name).write_text("swapped")
    with pytest.raises(dp.PublishError, match=name):
        dp.check(b, served(env))


def test_an_unlisted_extra_download_is_refused(env):
    b = keyed_build(env, "0.9.0", A, signer=A)
    (b / "Neo-Setup-9.9.9.exe").write_text("extra")
    with pytest.raises(dp.PublishError, match="9.9.9"):
        dp.check(b, served(env))


def serve_keyed(env, *keys):
    dest = served(env)
    dl.install(keyed_build(env, "0.9.0", *keys, signer=keys[0]), dest)
    return dest


def test_changing_keys_must_be_signed_by_a_key_the_macs_already_hold(env):
    dest = serve_keyed(env, A, B)
    with pytest.raises(dp.PublishError, match="already hold"):
        dp.check(keyed_build(env, "0.9.1", B, C, signer=C), dest)
    assert dp.check(keyed_build(env, "0.9.2", B, C, signer=B), dest)["required"]


def test_a_signature_the_new_build_would_not_accept_is_refused(env):
    dest = serve_keyed(env, A, B)
    with pytest.raises(dp.PublishError):
        dp.check(keyed_build(env, "0.9.1", B, C, signer=A), dest)


def test_a_build_without_keys_cannot_replace_one_with_keys(env):
    dest = serve_keyed(env, A)
    with pytest.raises(dl.SyncError, match="no update key"):
        dl.install(fake_build(env / "plain", "0.9.1"), dest)
    assert dl.served_version(dest) == "0.9.0"


def served_app(dest: Path, *keys: Key, name="Neo-0.9.0-arm64.tgz") -> None:
    """A real archive in place of fake_build's text file."""
    import io
    import tarfile
    names = [*zip(dm.KEY_FILES, (k.pem for k in keys)), ("main.js", "1;")]
    with tarfile.open(dest / name, "w:gz") as t:
        for n, text in names:
            i = tarfile.TarInfo(f"Neo.app/Contents/Resources/app/{n}")
            i.size = len(text)
            t.addfile(i, io.BytesIO(text.encode()))


HARM = {"cut short": '{"version": "0.9.0", "fi', "empty": "", "an empty object": "{}",
        "keys unreadable": '{"version": "0.9.0", "update_keys": []}',
        "keys null": '{"version": "0.9.0", "update_keys": null}', "gone": None}


def harm(dest: Path, how: str) -> dict:
    (dest / "manifest.json").unlink()
    if HARM[how] is not None:
        (dest / "manifest.json").write_text(HARM[how])
    return {p.name: p.read_bytes() for p in dest.iterdir()}


@pytest.mark.parametrize("how", HARM)
@pytest.mark.parametrize("sig", [True, False], ids=["signature left", "no signature"])
def test_a_damaged_keyed_list_lets_only_a_build_its_apps_take_in(env, how, sig):
    """The apps out there still demand their key, whatever happened to the
    list here."""
    dest = serve_keyed(env, A, B)
    served_app(dest, A, B)
    if not sig:
        (dest / "manifest.json.sig").unlink()
    before = harm(dest, how)
    for build, said in ((fake_build(env / "plain", "0.9.1"), "no update key"),
                        (keyed_build(env, "0.9.2", C, signer=C), "already hold"),
                        (keyed_build(env, "0.9.3", B, C, signer=C), "already hold")):
        with pytest.raises(dl.SyncError, match=said):
            dl.install(build, dest, force=True)
        assert {p.name: p.read_bytes() for p in dest.iterdir()} == before
    # the right key puts it right
    assert dl.install(keyed_build(env, "0.9.4", B, C, signer=B), dest, force=True)["state"] == "updated"


def test_the_newest_apps_decide_not_an_old_download(env):
    dest = serve_keyed(env, A)
    served_app(dest, B, C)
    served_app(dest, A, name="Neo-0.8.10-arm64.tgz")
    harm(dest, "gone")
    assert dp.held_keys(dest) == (True, [B.raw, C.raw])
    with pytest.raises(dp.PublishError, match="already hold"):
        dp.check(keyed_build(env, "0.9.1", A, C, signer=A), dest)


@pytest.mark.parametrize("old", [(), (C,)], ids=["no key", "retired key"])
def test_a_leftover_download_without_a_version_does_not_decide(env, old):
    """Echo-mac-*.tgz stays behind once that name is no longer built."""
    dest = serve_keyed(env, A)
    served_app(dest, A)
    served_app(dest, *old, name="Echo-mac-AppleSilicon.tgz")
    harm(dest, "gone")
    assert dp.held_keys(dest) == (True, [A.raw])
    # with nothing else to go by, it still counts
    for p in dest.glob("*0.9.0*"):
        p.unlink()
    assert dp.held_keys(dest)[1] == [k.raw for k in old]


def test_newest_apps_nobody_can_open_leave_the_signature_to_tell(env):
    dest = serve_keyed(env, A)  # its 0.9.0 archives are text files
    served_app(dest, name="Neo-0.8.0-arm64.tgz")
    harm(dest, "gone")
    with pytest.raises(dl.SyncError, match="no update key"):
        dl.install(fake_build(env / "plain", "0.9.1"), dest, force=True)


def test_a_damaged_list_that_still_names_keys_keeps_a_keyless_build_out(env):
    """No app is left to look into, but the text says there were keys."""
    dest = serve_keyed(env, A)
    (dest / "manifest.json.sig").unlink()
    (dest / "manifest.json").write_text('{"update_keys": ["' + A.raw)
    with pytest.raises(dl.SyncError, match="no update key"):
        dl.install(fake_build(env / "plain", "0.9.1"), dest, force=True)


@pytest.mark.parametrize("how", HARM.keys() - {"keys unreadable", "keys null"})
@pytest.mark.parametrize("first_key", [True, False])
def test_a_damaged_list_that_never_had_keys_is_replaced_as_today(env, how, first_key):
    """Also where the build was signed though no app asks for it, which
    publish_desktop.sh does when only a signing key is set, and where an old
    download cannot be read."""
    import zipfile
    dest = served(env)
    served_app(dest, name="Neo-0.6.6-arm64.tgz")
    with zipfile.ZipFile(dest / "Neo-mac-Intel.zip", "w") as z:
        z.writestr("caf\u00e9.txt", "x")
    z = (dest / "Neo-mac-Intel.zip").read_bytes()
    (dest / "Neo-mac-Intel.zip").write_bytes(z.replace("\u00e9".encode(), b"\xff\xfe"))
    (dest / "manifest.json.sig").write_text(C.sign(b"whatever"))
    harm(dest, how)
    b = keyed_build(env, "0.9.1", A, signer=A) if first_key else fake_build(env / "plain", "0.9.1")
    assert dl.install(b, dest, force=True)["state"] == "updated"


# --------------------------------------------------------------- publishing

def test_install_refuses_unsigned_and_touches_nothing(env):
    dest = served(env)
    before = {p.name: p.read_bytes() for p in dest.iterdir()}
    with pytest.raises(dl.SyncError):
        dl.install(keyed_build(env, "0.9.0", A), dest)
    assert {p.name: p.read_bytes() for p in dest.iterdir()} == before


def test_install_puts_the_signature_in_just_before_the_manifest(env, monkeypatch):
    dest, order, real = served(env), [], dl._replace
    monkeypatch.setattr(dl, "_replace", lambda a, b: (order.append(Path(b).name), real(a, b)))
    b = keyed_build(env, "0.9.0", A, B, signer=B)
    assert dl.install(b, dest)["state"] == "updated"
    assert order[-2:] == ["manifest.json.sig", "manifest.json"]
    for n in ("manifest.json", "manifest.json.sig"):
        assert (dest / n).read_bytes() == (b / n).read_bytes()


@needs_node
def test_what_is_published_is_what_the_app_accepts(env):
    dest = served(env)
    dl.install(keyed_build(env, "0.9.0", A, B, signer=B), dest)
    case = {"live": {"raw": (dest / "manifest.json").read_text(),
                     "sig": (dest / "manifest.json.sig").read_text()}}
    assert app(env, case, A.pem, B.pem)["live"]["v"] == "0.9.0"


def test_unkeyed_install_never_judges_a_signature(env):
    """No key built in: a signature goes along with its list, unchecked, and
    never stays behind beside another list."""
    dest = served(env)
    b = fake_build(env / "b", "0.9.0")
    (b / "manifest.json.sig").write_text("junk")
    assert dl.install(b, dest)["state"] == "updated"
    assert (dest / "manifest.json.sig").read_text() == "junk"
    assert dl.install(fake_build(env / "b2", "0.9.1"), dest)["state"] == "updated"
    assert not (dest / "manifest.json.sig").exists()


def test_an_old_install_being_moved_brings_its_signature_along():
    from neo.install import legacy_map
    assert {"manifest.json", "manifest.json.sig"} <= set(legacy_map.DESKTOP_ARTIFACTS)


def test_automatic_update_waits_then_finishes_once_signed(env, monkeypatch):
    dest = served(env)
    put_stable("0.9.0")
    b = keyed_build(rj.out_dir() / "desktop-cache-stamped", "0.9.0", A, B)
    monkeypatch.setattr(dl, "build_stamped", lambda sha: b)
    r = dl.sync()
    assert r["state"] == "waiting" and r["reason"] == "needs_signature"
    assert r["build"] == "desktop-cache-stamped/b0.9.0" and "error" not in r
    assert r["manifest_sha256"] == hashlib.sha256((b / "manifest.json").read_bytes()).hexdigest()
    assert dl.served_version(dest) == "0.6.6"
    import neo.web.routes.neo_releases as nrr
    assert "signature" in nrr._desktop_summary(r)

    sig = env / "from-elsewhere.sig"
    sig.write_text(C.sign((b / "manifest.json").read_bytes()))
    with pytest.raises(dp.PublishError):
        dp.attach(r["build"], sig)
    assert not (b / "manifest.json.sig").exists()
    sig.write_text(A.sign((b / "manifest.json").read_bytes()) + "\n")
    dp.attach(r["build"], sig)
    assert dl.sync()["state"] == "updated"
    assert dl.served_version(dest) == "0.9.0"


def test_automatic_update_without_keys_is_as_today(env, monkeypatch):
    served(env)
    put_stable("0.9.0")
    monkeypatch.setattr(dl, "build_stamped", lambda sha: fake_build(env / "b", "0.9.0"))
    r = dl.sync()
    assert r["state"] == "updated" and set(r) == {
        "state", "from", "to", "files", "pruned", "source", "stable_release", "stable", "served"}


def test_publish_command(env, capsys):
    dest = served(env)
    b = keyed_build(env, "0.9.0", A)
    sig = env / "s"
    assert dp.main(["check", "--build", str(b)]) == 3        # waiting for a signature
    sig.write_text(C.sign((b / "manifest.json").read_bytes()))
    assert dp.main(["publish", "--build", str(b), "--sig", str(sig)]) == 1
    assert dl.served_version(dest) == "0.6.6"
    sig.write_text(A.sign((b / "manifest.json").read_bytes()))
    assert dp.main(["publish", "--build", str(b), "--sig", str(sig)]) == 0
    assert dl.served_version(dest) == "0.9.0"


# ------------------------------------------------------- the public release

def test_release_carries_the_signature_or_is_refused(tmp_path, monkeypatch):
    import neo_release as nr
    monkeypatch.setattr(nr, "_scan_desktop_archive", lambda *a: [])
    monkeypatch.setattr(nr, "_scan_desktop_zip", lambda *a: [])
    b = keyed_build(tmp_path, "0.9.0", A, B)
    with pytest.raises(nr.ReleaseError, match="signature"):
        nr.stage_desktop(b, tmp_path / "out1", [])
    (b / "manifest.json.sig").write_text(B.sign((b / "manifest.json").read_bytes()))
    info, _ = nr.stage_desktop(b, tmp_path / "out", [])
    assert "manifest.json.sig" in info["files"]
    assert (tmp_path / "out" / "manifest.json").read_bytes() == (b / "manifest.json").read_bytes()
    assert (tmp_path / "out" / "manifest.json.sig").is_file()
    info, _ = nr.stage_desktop(fake_build(tmp_path / "plain", "0.9.0"), tmp_path / "out2", [])
    assert "manifest.json.sig" not in info["files"]


# ------------------------------------------------- the build script's blocks

def block(start: str, end: str) -> str:
    s = PUBLISH.read_text()
    return s[s.index(start):s.index(end, s.index(start))]


def run_block(tmp: Path, name: str, *, build_only=0, current=None, spare=None, signing=None,
              existing=False):
    d = desk(tmp / "desk", current, spare)
    out = tmp / "out"
    out.mkdir(exist_ok=True)
    if existing:
        (out / "manifest.json").write_text("{}")
    blk = {"keys": block("# ---- Update keys", "# ---- end update keys"),
           "sign": block("# ---- Sign the manifest", "# ---- end sign")}[name]
    env_ = {"PATH": os.environ["PATH"], "HOME": str(tmp)}
    if signing:
        env_["NEO_DESKTOP_SIGNING_KEY"] = str(signing)
    r = subprocess.run(["bash", "-c",
                        f'set -euo pipefail\nREPO="{REPO}"\nDESK="{d}"\nOUT="{out}"\nBUILD_ONLY={build_only}\n'
                        f'MANIFEST_PY=(env PYTHONPATH="{REPO}" "{sys.executable}" -m neo.release.desktop_manifest)\n'
                        + ("" if name == "keys" else 'PINNED="$("${MANIFEST_PY[@]}" keys --desk "$DESK")"\n')
                        + blk + "\necho OK\n"], capture_output=True, text=True, env=env_)
    return r, out


def test_script_checks_keys_before_it_builds_anything(tmp_path):
    s = PUBLISH.read_text()
    assert s.index("# ---- Update keys") < s.index("bin/electron-packager.js\" . Neo")
    assert run_block(tmp_path / "0", "keys")[0].returncode == 0
    r, _ = run_block(tmp_path / "1", "keys", current=A.pem)
    assert r.returncode == 1 and "NEO_DESKTOP_SIGNING_KEY is unset" in r.stderr
    assert run_block(tmp_path / "2", "keys", current=A.pem, build_only=1)[0].returncode == 0
    assert run_block(tmp_path / "3", "keys", spare=A.pem)[0].returncode == 1
    assert run_block(tmp_path / "4", "keys", current="junk", build_only=1)[0].returncode != 0
    # a build that waits must never land on top of a folder already being served
    r, _ = run_block(tmp_path / "5", "keys", current=A.pem, build_only=1, existing=True)
    assert r.returncode == 1


def test_script_leaves_a_keyed_build_unsigned_when_only_building(tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "manifest.json").write_text("{}")
    r, out = run_block(tmp_path, "sign", current=A.pem, build_only=1)
    assert r.returncode == 0 and "not signed" in r.stdout and not (out / "manifest.json.sig").exists()


@needs_openssl
def test_script_refuses_to_sign_with_a_key_the_app_does_not_pin(tmp_path):
    k = tmp_path / "k.pem"
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "manifest.json").write_text("{}")
    k.write_text(C.private_pem())
    r, out = run_block(tmp_path, "sign", current=A.pem, spare=B.pem, signing=k)
    assert r.returncode == 1 and not (out / "manifest.json.sig").exists()
    k.write_text(B.private_pem())
    r, out = run_block(tmp_path, "sign", current=A.pem, spare=B.pem, signing=k)
    assert r.returncode == 0, r.stderr
    assert (out / "manifest.json.sig").read_text() == B.sign((out / "manifest.json").read_bytes())
    assert json.loads((out / "manifest.json").read_text())["update_keys"] == [A.raw, B.raw]


def test_only_building_is_asked_for_by_the_cached_builds(monkeypatch):
    monkeypatch.setenv("NEO_LEAK_ROSTER", "x")
    assert rj._desktop_env({"K": "v"})["NEO_DESKTOP_BUILD_ONLY"] == "1"
    s = PUBLISH.read_text()
    assert "--build-only) BUILD_ONLY=1" in s and '"${NEO_DESKTOP_BUILD_ONLY:-}" = 1' in s


def test_a_key_pinned_in_this_repo_is_a_real_public_one():
    """None until the owner commits the public files. pinned_keys() refuses a
    broken, private or repeated one; a blank file or a spare alone is caught here."""
    there = [n for n in dm.KEY_FILES if (DESK / n).exists()]
    assert there in ([], list(dm.KEY_FILES[:1]), list(dm.KEY_FILES))
    assert len(dm.pinned_keys(DESK)) == len(there)


def test_unreadable_keys_of_the_apps_out_there_stop_a_publish(env):
    """They demand a signature, and nothing here says by which key."""
    dest = serve_keyed(env, A)     # its archives are text files, so the list is all there is
    m = dest / "manifest.json"
    m.write_bytes(m.read_bytes()[:-3])
    assert dp.held_keys(dest) == (True, [])
    with pytest.raises(dp.PublishError, match="cannot be read"):
        dp.check(keyed_build(env, "0.9.1", B, signer=B), dest)
