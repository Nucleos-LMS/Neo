"""The desktop updater must not install an archive it cannot
vouch for.

Before: the manifest could name any host (plain http too), and the archive was
untarred and swapped in with no hash, size or signature check. The new code
runs with every macOS grant the app holds and the bridge's device token.

Now (desktop/updater.js): the archive URL must be on the server's own origin,
the manifest must pin sha256+size per archive (checked before tar runs), and
when a build pins desktop/update_pubkey.pem the manifest must carry a valid
ed25519 signature over its exact bytes.
"""
import base64
import hashlib
import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DESK = REPO / "desktop"
UPDATER_JS = DESK / "updater.js"
PUBLISH = REPO / "tools" / "publish_desktop.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not UPDATER_JS.exists(),
    reason="node (or desktop/updater.js) not available",
)

HARNESS = """
const Module = require('module');
const origLoad = Module._load;
const electronStub = {
  app: { getVersion: () => '0.4.0', relaunch: () => {}, exit: () => {} },
  BrowserWindow: { getAllWindows: () => [] }
};
Module._load = function (request) {
  if (request === 'electron') return electronStub;
  return origLoad.apply(this, arguments);
};
const updater = require(process.env.UPDATER_JS);
const out = {};
const tryIt = (fn) => { try { return { ok: fn() }; } catch (e) { return { err: String(e.message) }; } };
const tryAsync = async (fn) => { try { return { ok: await fn() }; } catch (e) { return { err: String(e.message) }; } };
"""


def _node(body: str, tmp_path: Path, updater: Path = UPDATER_JS) -> dict:
    script = (HARNESS + "(async () => {\n"
              + textwrap.indent(textwrap.dedent(body), "  ")
              + "\n  console.log(JSON.stringify(out));\n"
              + "})().catch((e) => { console.error(e); process.exit(1); });\n")
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                         timeout=60,
                         env={"UPDATER_JS": str(updater), "HOME": str(tmp_path),
                              "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin"})
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


BASE = "https://neo.example.test"


def test_archive_url_must_be_on_the_servers_origin(tmp_path: Path) -> None:
    cases = {
        "rel": "/static/desktop/Neo-0.9.0-arm64.tgz",
        "same": BASE + "/static/desktop/Neo-0.9.0-arm64.tgz",
        "foreign": "https://evil.example/Neo-0.9.0-arm64.tgz",
        "plain": "http://neo.example.test/static/desktop/Neo-0.9.0-arm64.tgz",
        "protorel": "//evil.example/x.tgz",
        "backslash": "/\\\\evil.example/x.tgz",
        "creds": "https://u:p@neo.example.test/x.tgz",
        "file": "file:///etc/passwd",
        "empty": "",
    }
    out = _node(
        """
        const cases = %s;
        for (const [k, u] of Object.entries(cases)) out[k] = tryIt(() => updater.resolveAssetUrl(%r, u));
        """ % (json.dumps(cases), BASE),
        tmp_path,
    )
    assert out["rel"]["ok"] == BASE + "/static/desktop/Neo-0.9.0-arm64.tgz"
    assert out["same"]["ok"] == BASE + "/static/desktop/Neo-0.9.0-arm64.tgz"
    for k in ("foreign", "plain", "protorel", "backslash", "creds", "file", "empty"):
        assert "refused" in out[k].get("err", ""), (k, out[k])


def test_manifest_must_pin_a_digest_and_the_bytes_must_match(tmp_path: Path) -> None:
    blob = b"pretend archive bytes" * 10
    good = {"sha256": hashlib.sha256(blob).hexdigest(), "size": len(blob)}
    url = BASE + "/static/desktop/Neo-0.9.0-arm64.tgz"
    out = _node(
        """
        const blob = Buffer.from(%r, 'base64');
        const good = %s;
        const url = %r;
        out.none = tryIt(() => updater.expectedDigest({}, url));
        out.other = tryIt(() => updater.expectedDigest({ files: { 'x.tgz': good } }, url));
        out.badhash = tryIt(() => updater.expectedDigest({ files: { 'Neo-0.9.0-arm64.tgz': { sha256: 'zz', size: 3 } } }, url));
        const exp = updater.expectedDigest({ files: { 'Neo-0.9.0-arm64.tgz': good } }, url);
        out.exp = exp;
        out.match = tryIt(() => updater.checkDigest(blob, exp));
        const flipped = Buffer.from(blob); flipped[0] ^= 1;
        out.flipped = tryIt(() => updater.checkDigest(flipped, exp));
        out.longer = tryIt(() => updater.checkDigest(Buffer.concat([blob, Buffer.from('x')]), exp));
        out.noexp = tryIt(() => updater.checkDigest(blob, null));

        // downloadTo must not leave the file on disk when the bytes are wrong.
        global.fetch = async () => ({ ok: true, arrayBuffer: async () => flipped });
        const dest = require('path').join(process.env.HOME, 'u', 'a.tgz');
        out.dl = await tryAsync(() => updater.downloadTo(url, dest, exp));
        out.written = require('fs').existsSync(dest);
        global.fetch = async () => ({ ok: true, arrayBuffer: async () => blob });
        out.dlok = await tryAsync(() => updater.downloadTo(url, dest, exp));
        out.writtenok = require('fs').existsSync(dest);
        """ % (base64.b64encode(blob).decode(), json.dumps(good), url),
        tmp_path,
    )
    for k in ("none", "other", "badhash"):
        assert "pins no sha256" in out[k]["err"], (k, out[k])
    assert out["exp"] == good
    assert out["match"]["ok"] is True
    assert "sha256 does not match" in out["flipped"]["err"]
    assert "bytes" in out["longer"]["err"]
    assert "refused" in out["noexp"]["err"]
    assert "refused" in out["dl"]["err"] and out["written"] is False
    assert "ok" in out["dlok"] and out["writtenok"] is True


def _keypair(tmp_path: Path) -> tuple[Path, Path]:
    priv = tmp_path / "k.pem"
    pub = tmp_path / "pub.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(priv)], check=True)
    subprocess.run(["openssl", "pkey", "-in", str(priv), "-pubout", "-out", str(pub)], check=True)
    return priv, pub


def _sign(priv: Path, data: bytes, tmp_path: Path) -> str:
    f = tmp_path / "m.json"
    f.write_bytes(data)
    sig = subprocess.run(["openssl", "pkeyutl", "-sign", "-inkey", str(priv), "-rawin", "-in", str(f)],
                         check=True, capture_output=True).stdout
    return base64.b64encode(sig).decode()


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not available")
def test_pinned_key_requires_a_valid_manifest_signature(tmp_path: Path) -> None:
    priv, pub = _keypair(tmp_path)
    (tmp_path / "o").mkdir()
    other, _ = _keypair(tmp_path / "o")
    raw = json.dumps({"version": "0.9.0", "files": {}}).encode()
    sig = _sign(priv, raw, tmp_path)
    badsig = _sign(other, raw, tmp_path)

    # A copy of the desktop sources with the key pinned next to updater.js.
    copy = tmp_path / "desk"
    copy.mkdir()
    for js in DESK.glob("*.js"):
        shutil.copy(js, copy / js.name)
    (copy / "update_pubkey.pem").write_text(pub.read_text())

    body = """
    const raw = %r;
    const pem = require('fs').readFileSync(%r, 'utf8');
    out.good = updater.verifyManifestSignature(raw, %r, pem);
    out.wrongkey = updater.verifyManifestSignature(raw, %r, pem);
    out.tampered = updater.verifyManifestSignature(raw.replace('0.9.0', '9.9.9'), %r, pem);
    out.missing = updater.verifyManifestSignature(raw, '', pem);
    const serve = (sigText) => { global.fetch = async (u) => {
      if (u.endsWith('manifest.json')) return { ok: true, text: async () => raw };
      if (u.endsWith('manifest.json.sig')) return sigText === null ? { ok: false, status: 404 } : { ok: true, text: async () => sigText };
      throw new Error('unexpected ' + u);
    }; };
    serve(%r); out.fetchGood = await tryAsync(() => updater.fetchManifest(%r));
    serve(null); out.fetchNoSig = await tryAsync(() => updater.fetchManifest(%r));
    serve(%r); out.fetchBad = await tryAsync(() => updater.fetchManifest(%r));
    """ % (raw.decode(), str(pub), sig, badsig, sig, sig, BASE, BASE, badsig, BASE)
    out = _node(body, tmp_path, updater=copy / "updater.js")
    assert out["good"] is True
    assert out["wrongkey"] is False and out["tampered"] is False and out["missing"] is False
    assert out["fetchGood"]["ok"]["version"] == "0.9.0"
    assert "signature" in out["fetchNoSig"]["err"]
    assert "signature" in out["fetchBad"]["err"]


def test_install_checks_url_and_digest_before_downloading() -> None:
    src = UPDATER_JS.read_text()
    body = src[src.index("async function installUpdate("):]
    body = body[:body.index("\n}\n")]
    i_url = body.index("resolveAssetUrl(base, found.url)")
    i_exp = body.index("expectedDigest(manifest, url)")
    i_dl = body.index("downloadTo(url, tgz, expect)")
    i_tar = body.index("'-xzf'")
    assert i_url < i_dl and i_exp < i_dl < i_tar


def test_publish_pins_digests_and_signs_when_keyed() -> None:
    s = PUBLISH.read_text()
    assert 'data["files"] = files' in s and "hashlib.sha256" in s
    assert "NEO_DESKTOP_SIGNING_KEY" in s and "manifest.json.sig" in s
    assert "update_pubkey.pem is pinned but NEO_DESKTOP_SIGNING_KEY is unset" in s
