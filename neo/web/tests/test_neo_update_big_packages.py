"""A package can be larger than the server's memory: it is downloaded, checked
and unpacked block by block, and nothing partial or unchecked is left behind."""
from __future__ import annotations

import collections
import errno
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [p for p in (str(ROOT), str(ROOT / "neo" / "web" / "tests")) if p not in sys.path]

import test_neo_update as T  # noqa: E402
from test_neo_update import env, first  # noqa: E402,F401 — env is a fixture

from neo.core import neo_feed_client as fc  # noqa: E402
from neo.core import neo_feed_proto as proto  # noqa: E402

nu = T.nu
OLD, NEW = "2026.11.09.1", "2026.11.09.2"
Usage = collections.namedtuple("Usage", "total used free")


class Feed:
    """A real local HTTP server. ``cut``: announce the whole package, send half,
    drop the line. ``chunked_cut``: the same without a Content-Length."""

    def __init__(self):
        self.files: dict[str, bytes | Path] = {}
        self.psig, self.cut, self.chunked_cut = "", False, False
        feed = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                body = feed.files.get(self.path)
                if body is None:
                    self.send_error(404)
                    return
                package = isinstance(body, Path)
                size = body.stat().st_size if package else len(body)
                self.send_response(200)
                if self.path.endswith("stable.json"):
                    self.send_header(proto.HDR_POINTER_SIG, feed.psig)
                if package and feed.chunked_cut:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"%x\r\n" % size + body.read_bytes()[:size // 2])
                    self.close_connection = True
                    return
                self.send_header("Content-Length", str(size))
                self.end_headers()
                if not package:
                    self.wfile.write(body)
                    return
                with open(body, "rb") as f:
                    if feed.cut:
                        self.wfile.write(f.read(size // 2))
                        self.close_connection = True
                    else:
                        shutil.copyfileobj(f, self.wfile, 1 << 20)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def offer(self, sign, tar: Path, sig: bytes, **over):
        ptr = {"version": NEW, "sha256": nu.sha256_file(tar), "url": f"/v1/artifacts/{tar.name}", **over}
        raw = json.dumps(ptr).encode()
        self.psig = sign(raw)
        self.files = {"/v1/channels/stable.json": raw, "/v1/channels/stable.json.sig": self.psig.encode(),
                      f"/v1/artifacts/{tar.name}": tar, f"/v1/artifacts/{tar.name}.sig": sig}


@pytest.fixture
def feed(monkeypatch):
    f = Feed()
    monkeypatch.setenv("NEO_FEED_URL", f.url)
    yield f
    f.srv.shutdown()
    f.srv.server_close()


def enroll(data: Path, url: str) -> None:
    c = fc.FeedClient(data)
    c._key(create=True)
    c._write_meta({"instance_id": "inst_" + "0" * 24, "feed_url": url, "channel": "stable"})


@pytest.fixture(params=["plain", "signed"])
def box(request, env, feed):  # noqa: F811
    first(env, OLD)
    if request.param == "signed":
        enroll(env.L.data, feed.url)
        assert isinstance(env.up._feed_client(), fc.FeedClient)
    env.ops.calls.clear()
    env.feed = feed
    return env


def as_zst(tar: Path, env) -> tuple[Path, bytes]:  # noqa: F811
    """The same package as .tar.zst, signed with the same key."""
    if not shutil.which("zstd"):
        pytest.skip("no zstd")
    out = tar.with_name(tar.name.replace(".tar.gz", ".tar.zst"))
    subprocess.run(f"gzip -dc '{tar}' | zstd -q -f -o '{out}'", shell=True, check=True)
    return out, env.sign_pointer(out.read_bytes()).encode()


def nothing_happened(env) -> None:  # noqa: F811
    """Still on OLD, never stopped, no package and no partial file left."""
    assert env.L.current_version() == OLD and env.ops.calls == []
    assert [p.name for p in env.L.releases.iterdir()] == [OLD]
    assert [p.name for p in env.L.downloads.iterdir() if not p.name.endswith(".sig")] == []


@pytest.mark.parametrize("zst", [False, True])
def test_a_normal_small_package_installs(box, zst):
    tar, sig = box.build(NEW)
    sigb = sig.read_bytes()
    if zst:
        tar, sigb = as_zst(tar, box)
    box.feed.offer(box.sign_pointer, tar, sigb)
    assert box.up.run_feed_update(honour_settings=False)["ok"]
    assert box.L.current_version() == NEW
    assert (box.L.downloads / tar.name).read_bytes() == tar.read_bytes()
    assert not list(box.L.downloads.glob("*.part")) and not list(box.L.releases.glob(".*"))


@pytest.mark.parametrize("how", ["cut", "chunked_cut"])
def test_a_server_that_drops_midway_installs_nothing(box, how):
    tar, sig = box.build(NEW)
    box.feed.offer(box.sign_pointer, tar, sig.read_bytes())
    setattr(box.feed, how, True)
    with pytest.raises(Exception, match="stopped early|IncompleteRead"):
        box.up.run_feed_update(honour_settings=False)
    nothing_happened(box)
    setattr(box.feed, how, False)  # and the next try is a clean one
    assert box.up.run_feed_update(honour_settings=False)["ok"]


def test_a_truncated_package_is_refused(box, tmp_path):
    """Short on the server itself, so its length header is right."""
    tar, sig = box.build(NEW)
    whole = nu.sha256_file(tar)
    os.truncate(tar, tar.stat().st_size // 2)
    box.feed.offer(box.sign_pointer, tar, sig.read_bytes(), sha256=whole)
    with pytest.raises(nu.UpdateError, match="sha256 mismatch"):
        box.up.run_feed_update(honour_settings=False)
    nothing_happened(box)


def test_a_wrong_checksum_is_refused_before_anything_is_unpacked(box, monkeypatch):
    tar, sig = box.build(NEW)
    box.feed.offer(box.sign_pointer, tar, sig.read_bytes(), sha256="0" * 64)
    monkeypatch.setattr(nu, "unpack", lambda *a, **k: pytest.fail("unpacked"))
    with pytest.raises(nu.UpdateError, match="sha256 mismatch"):
        box.up.run_feed_update(honour_settings=False)
    nothing_happened(box)


def test_a_wrong_signature_is_refused_before_anything_is_unpacked(box, monkeypatch):
    tar, _ = box.build(NEW, sign_with=T.ed25519.Ed25519PrivateKey.generate())
    box.feed.offer(box.sign_pointer, tar, Path(str(tar) + ".sig").read_bytes())
    monkeypatch.setattr(nu, "unpack", lambda *a, **k: pytest.fail("unpacked"))
    with pytest.raises(nu.UpdateError) as e:
        box.up.run_feed_update(honour_settings=False)
    assert e.value.kind == "bad-signature"
    assert box.L.current_version() == OLD and box.ops.calls == []
    assert [p.name for p in box.L.releases.iterdir()] == [OLD]


def test_the_bytes_checked_are_the_bytes_unpacked(env, monkeypatch):  # noqa: F811
    """The download is swapped after it was checked: the swap is not installed."""
    first(env, OLD)
    tar, sig = env.build(NEW)
    seen = []
    real = nu.verify_artifact

    def verify(t, *a):
        out = real(t, *a)
        tar.write_bytes(b"swapped")
        seen.append(t)
        return out
    monkeypatch.setattr(nu, "verify_artifact", verify)
    assert env.up.install_artifact(tar, sig, venvs=False)["ok"]
    assert seen and seen[0] != tar and env.L.current_version() == NEW


def test_no_disk_space_says_so_and_leaves_nothing(box, monkeypatch):
    tar, sig = box.build(NEW)
    box.feed.offer(box.sign_pointer, tar, sig.read_bytes())
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(10**10, 10**10, 10**8))
    with pytest.raises(nu.UpdateError, match="not enough free disk space") as e:
        box.up.run_feed_update(honour_settings=False)
    assert e.value.kind == "no-space"
    assert "Nothing was changed. Free some space" in nu.user_message(err=e.value, current=OLD)
    nothing_happened(box)


@pytest.mark.parametrize("after", range(6))
def test_a_disk_that_fills_at_any_later_point_leaves_nothing(env, monkeypatch, after):  # noqa: F811
    first(env, OLD)
    env.ops.calls.clear()
    tar, sigb = as_zst(env.build(NEW)[0], env)
    sig = tar.with_name(tar.name + ".sig")
    sig.write_bytes(sigb)
    calls = []

    def usage(p):
        calls.append(p)
        return Usage(10**12, 0, 10**12 if len(calls) <= after else 0)
    monkeypatch.setattr(shutil, "disk_usage", usage)
    with pytest.raises(nu.UpdateError) as e:
        env.up.install_artifact(tar, sig, venvs=False)
    assert e.value.kind == "no-space" and len(calls) == after + 1
    assert env.L.current_version() == OLD and env.ops.calls == []
    assert [p.name for p in env.L.releases.iterdir()] == [OLD]


def test_a_full_disk_errno_is_a_sentence():
    with pytest.raises(nu.UpdateError) as e, nu._plain_disk_full():
        raise OSError(errno.ENOSPC, "No space left on device")
    assert e.value.kind == "no-space"
    with pytest.raises(PermissionError), nu._plain_disk_full():
        raise PermissionError(errno.EACCES, "no")


def test_a_planted_link_is_not_written_through(box, tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("mine")
    tar, sig = box.build(NEW)
    box.feed.offer(box.sign_pointer, tar, sig.read_bytes())
    box.L.downloads.mkdir(exist_ok=True)
    for n in (tar.name, tar.name + ".part"):
        (box.L.downloads / n).symlink_to(victim)
    assert box.up.run_feed_update(honour_settings=False)["ok"]
    assert victim.read_text() == "mine"


def test_a_second_run_leaves_the_first_ones_download_alone(box):
    tar, sig = box.build(NEW)
    box.feed.offer(box.sign_pointer, tar, sig.read_bytes())
    box.L.downloads.mkdir(exist_ok=True)
    part = box.L.downloads / (tar.name + ".part")
    part.write_bytes(b"the first run is writing this")
    other = nu.Updater(box.L, ops=box.ops, log=lambda m: None)
    with other.lock(), pytest.raises(nu.Busy):
        box.up.run_feed_update(honour_settings=False)
    assert part.read_bytes() == b"the first run is writing this"
    assert box.up.status.install_active()  # not recorded as failed
    assert box.up.run_feed_update(honour_settings=False)["ok"] and not part.exists()


def test_a_corrupt_zst_is_an_error(env, tmp_path):  # noqa: F811
    tar, _ = as_zst(env.build(NEW)[0], env)
    os.truncate(tar, tar.stat().st_size - 8)
    with pytest.raises(nu.UpdateError, match="zstd failed"):
        nu.unpack(tar, env.L)
    assert list(env.L.releases.iterdir()) == []


# -- memory ------------------------------------------------------------------

BIG_MB, LIMIT_MB = 400, 300

UPDATE = r"""
import json, os, resource, sqlite3, sys
from pathlib import Path
root, box, url, limit = sys.argv[1:]
sys.path[:0] = [root, root + "/neo/web/tests"]
import test_neo_update as T
nu = T.nu
L = nu.Layout(box + "/opt", box + "/var", box + "/etc")
nu.DRAIN_SECS, nu.PROC = 0, Path(box) / "proc"
nu.ensure_venvs = lambda *a, **k: {}
os.environ["NEO_FEED_URL"] = url
up = nu.Updater(L, ops=T.FakeOps(L), log=lambda m: None)
resource.setrlimit(resource.RLIMIT_AS, (int(limit) << 20,) * 2)
res = up.run_feed_update(honour_settings=False)
# VmHWM, not ru_maxrss: the latter starts at the parent's size
peak = next(int(x.split()[1]) for x in open("/proc/self/status") if x.startswith("VmHWM"))
print(json.dumps({"ok": res["ok"], "peak_mb": peak // 1024}))
"""


@pytest.mark.parametrize("signed", [False, True])
def test_a_package_bigger_than_the_memory_installs(env, feed, tmp_path, signed):  # noqa: F811
    """The whole update, in a process that may not map as much memory as the
    package is large (random bytes, so the .zst is as large as the content)."""
    if not shutil.which("zstd"):
        pytest.skip("no zstd")
    first(env, OLD)
    if signed:
        enroll(env.L.data, feed.url)
    top = tmp_path / f"neo-{NEW}"
    top.mkdir()
    h = hashlib.sha256()
    with open(top / "app.zip", "wb") as f:
        for _ in range(BIG_MB):
            block = os.urandom(1 << 20)
            f.write(block)
            h.update(block)
    (top / "MANIFEST.json").write_text(json.dumps(
        {"name": "neo", "version": NEW, "migrations": [], "files_sha256": {"app.zip": h.hexdigest()}}))
    raw, tar = tmp_path / "p.tar", tmp_path / f"neo-{NEW}.tar.zst"
    with tarfile.open(raw, "w") as tf:
        tf.add(top, arcname=top.name)
    shutil.rmtree(top)
    subprocess.run(["zstd", "-q", "-1", "--rm", str(raw), "-o", str(tar)], check=True)
    # sign_pointer signs sha256(raw), the same form as a package signature
    feed.offer(env.sign_pointer, tar, env.sign_pointer(tar.read_bytes()).encode())
    assert tar.stat().st_size > LIMIT_MB << 20
    clean = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    try:
        r = subprocess.run([sys.executable, "-c", UPDATE, str(ROOT), str(tmp_path), feed.url, str(LIMIT_MB)],
                           capture_output=True, text=True, env=clean, timeout=300)
        assert r.returncode == 0, r.stderr[-2000:]
        out = json.loads(r.stdout.splitlines()[-1])
        print(out)
        assert out["ok"] and out["peak_mb"] < 150, out
        assert env.L.current_version() == NEW
    finally:
        for d in ("opt", "var"):  # pytest keeps tmp_path of the last runs
            shutil.rmtree(tmp_path / d, ignore_errors=True)
        tar.unlink(missing_ok=True)
