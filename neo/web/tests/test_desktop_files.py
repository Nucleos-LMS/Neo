"""The desktop apps are a separate, verified download: the release carries a
signed list, and the server gets each file the first time somebody needs it."""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from neo.core import desktop_files as df

ZIP = "Neo-mac-AppleSilicon.zip"
EXE = "Neo-Setup.exe"
TGZ = "Neo-0.9.1-arm64.tgz"
ALIAS = "Neo-mac-AppleSilicon.tgz"
REPO = Path(__file__).resolve().parents[3]
BROWSER = {"accept": "text/html,*/*", "sec-fetch-dest": "document"}


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def body(tag: str, n: int = 300_000) -> bytes:
    return (tag.encode() * (n // len(tag) + 1))[:n]


def entry(b: bytes, version: str = "0.9.1") -> dict:
    return {"platform": "mac", "arch": "arm64", "version": version, "size": len(b),
            "sha256": sha(b), "path": f"v1/desktop/{sha(b)}"}


def release(folder: Path, files: dict[str, bytes], version: str = "0.9.1",
            inside: bool = False, tgz: str = TGZ) -> Path:
    """A release folder: with a list, or (``inside``) with the files."""
    d = folder / df.REL_DIR
    d.mkdir(parents=True)
    (folder / "MANIFEST.json").write_text("{}")
    (d / "manifest.json").write_text(json.dumps(
        {"version": version, "mac": {"version": version, "arm64": f"/static/desktop/{tgz}",
                                     "neo": {"arm64": f"/static/desktop/{tgz}"}}}))
    if inside:
        for n, b in files.items():
            (d / n).write_bytes(b)
    else:
        (d / df.LIST_NAME).write_text(json.dumps(
            {"version": version, "files": {n: entry(b, version) for n, b in files.items()}}))
    return folder


class Feed:
    """A file server that can misbehave."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.hits: list[str] = []
        self.mode = "ok"
        self.gate = threading.Event()
        self.gate.set()
        feed = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                feed.hits.append(self.path)
                b = feed.files.get(self.path)
                if feed.mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", feed.other)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if b is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                if feed.mode != "nolength":
                    self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                try:
                    self.wfile.write(b[:len(b) // 2])
                    self.wfile.flush()
                    feed.gate.wait(20)
                    if feed.mode != "cut":
                        self.wfile.write(b[len(b) // 2:])
                except OSError:
                    pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.srv.server_port}/feed"
        self.other = ""
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()

    def put(self, *bodies: bytes) -> None:
        for b in bodies:
            self.files[f"/feed/v1/desktop/{sha(b)}"] = b

    def close(self) -> None:
        self.gate.set()
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def feed():
    f = Feed()
    yield f
    f.close()


@pytest.fixture
def box(tmp_path, monkeypatch, feed):
    """A server: releases/, data/, a feed, and nothing remembered."""
    from neo.web.routes import desktop_install as di

    data = tmp_path / "data"
    data.mkdir()
    home = tmp_path / "releases" / "new"

    monkeypatch.setattr(df.paths, "home", lambda: home)
    monkeypatch.setattr(df.paths, "static_dir", lambda: home / "neo/web/static")
    monkeypatch.setattr(df.paths, "data", lambda: data)
    monkeypatch.setattr(df.paths, "runtime_static_dir", lambda: data / "static")
    monkeypatch.setattr(di, "_DIR", data / "static/desktop")
    monkeypatch.setattr(di, "HOLD_SECS", 0)
    monkeypatch.setattr(df, "MIN_FREE_BYTES", 0)
    monkeypatch.setattr(df, "_jobs", {})
    monkeypatch.setattr(df, "_checked", {})
    monkeypatch.setattr(df, "_tidied", False)
    monkeypatch.setenv("NEO_FEED_URL", feed.base)
    monkeypatch.delenv("NEO_DESKTOP_FEED_URL", raising=False)

    class Box:
        pass

    b = Box()
    b.home, b.data, b.feed, b.di = home, data, feed, di
    b.store = data / "desktop-files"
    app = FastAPI()
    di.register_router(app)
    b.web = TestClient(app, follow_redirects=False)
    yield b
    feed.gate.set()
    settle()


def settle(timeout: float = 15) -> None:
    until = time.time() + timeout
    while any(j.running for j in list(df._jobs.values())):
        assert time.time() < until, "a download never ended"
        time.sleep(0.02)
    for t in threading.enumerate():  # it tidies after it said it was done
        if t.name.startswith("desktop-"):
            t.join(max(0, until - time.time()))
            assert not t.is_alive(), "a download never ended"


def wait_state(name: str) -> df.Answer:
    settle()
    return df.get(name, start=False)


# ------------------------------------------------------------ the normal way

def test_first_click_downloads_checks_and_serves(box):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.put(z)
    box.feed.gate.clear()
    r = box.web.get(f"/static/desktop/{ZIP}", headers=BROWSER)
    assert r.status_code == 200 and "Still downloading" in r.text
    assert 'http-equiv="refresh"' in r.text and "content-disposition" not in r.headers
    # The app-wide policy would strip the page's own style; it is allowed by hash.
    css = r.text.split("<style>")[1].split("</style>")[0]
    want = base64.b64encode(hashlib.sha256(css.encode()).digest()).decode()
    csp = r.headers["content-security-policy"]
    assert f"style-src 'sha256-{want}'" in csp and "default-src 'none'" in csp
    box.feed.gate.set()
    assert wait_state(ZIP).state == "ready"
    # The page that waited ends on its own words, then goes to the file.
    r = box.web.get(f"/static/desktop/{ZIP}?wait=1", headers=BROWSER)
    assert "Your download has started" in r.text and f"0;url=/static/desktop/{ZIP}" in r.text
    r = box.web.get(f"/static/desktop/{ZIP}", headers=BROWSER)
    assert r.content == z
    assert ZIP in r.headers["content-disposition"]
    assert r.headers["content-type"] == "application/octet-stream"
    assert box.feed.hits == [f"/feed/v1/desktop/{sha(z)}"]


def test_only_so_many_wait_at_once(box, monkeypatch):
    monkeypatch.setattr(box.di, "HOLD_SECS", 20)
    monkeypatch.setattr(box.di, "MAX_HELD", 0)
    t = body("tgz")
    release(box.home, {TGZ: t})
    box.feed.put(t)
    box.feed.gate.clear()
    try:
        r = box.web.get(f"/static/desktop/{TGZ}")
        assert r.status_code == 503 and "Still downloading" in r.text and box.di._held == 0
    finally:
        box.feed.gate.set()


def test_an_app_or_script_is_held_until_the_file_is_there(box, monkeypatch):
    monkeypatch.setattr(box.di, "HOLD_SECS", 20)
    t = body("tgz")
    release(box.home, {TGZ: t})
    box.feed.put(t)
    r = box.web.get(f"/static/desktop/{TGZ}")
    assert r.status_code == 200 and r.content == t


def test_scripts_get_plain_text_and_a_time_to_come_back(box):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.put(z)
    box.feed.gate.clear()
    r = box.web.get(f"/static/desktop/{ZIP}")
    assert r.status_code == 503 and r.headers["retry-after"] == "5"
    assert r.text.startswith("Still downloading. ")
    box.feed.gate.set()


def test_nothing_unchecked_is_ever_served(box):
    """While the bytes are arriving, and with a stored file that was changed
    afterwards, no byte of it goes out."""
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.put(z)
    box.feed.gate.clear()
    df.get(ZIP)
    until = time.time() + 10
    while not list(box.store.glob("*.part")) and time.time() < until:
        time.sleep(0.02)
    assert list(box.store.glob("*.part")) and not (box.store / sha(z)).exists()
    assert box.web.get(f"/static/desktop/{ZIP}").status_code == 503
    box.feed.gate.set()
    assert wait_state(ZIP).state == "ready"

    (box.store / sha(z)).write_bytes(body("bad", len(z)))  # same size, other bytes
    os.utime(box.store / sha(z), ns=(1, 1))
    box.feed.files.clear()
    r = box.web.get(f"/static/desktop/{ZIP}")
    assert r.status_code in (424, 503) and b"badbad" not in r.content
    assert not (box.store / sha(z)).exists()


def test_two_names_of_one_file_are_stored_once(box):
    t = body("tgz")
    release(box.home, {TGZ: t, ALIAS: t})
    box.feed.put(t)
    df.get(TGZ)
    settle()
    assert df.get(ALIAS).path == df.get(TGZ).path
    assert len(box.feed.hits) == 1
    assert [p.name for p in box.store.iterdir() if not p.name.endswith(".lock")] == [sha(t)]


# ------------------------------------------------------------ bad downloads

def _failed(box, name=ZIP) -> df.Answer:
    df.get(name)
    a = wait_state(name)
    assert a.state == "failed"
    assert [p for p in box.store.iterdir() if not p.name.endswith(".lock")] == []
    return a


def test_wrong_bytes_are_refused(box):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.files[f"/feed/v1/desktop/{sha(z)}"] = body("bad", len(z))
    a = _failed(box)
    assert "checksum" in a.reason and a.retry_in > 300
    r = box.web.get(f"/static/desktop/{ZIP}", headers=BROWSER)
    assert "Download failed" in r.text and "Try again" in r.text
    r = box.web.get(f"/static/desktop/{ZIP}")
    assert r.status_code == 424 and r.text.startswith("Download failed. ")


@pytest.mark.parametrize("mode,delta", [("ok", 1), ("ok", -1), ("nolength", 5000)])
def test_wrong_size_is_refused(box, mode, delta):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.mode = mode
    box.feed.files[f"/feed/v1/desktop/{sha(z)}"] = z + b"x" * delta if delta > 0 else z[:delta]
    a = _failed(box)
    assert "size" in a.reason or "larger" in a.reason


def test_an_endless_answer_stops_at_the_listed_size(box):
    z = body("zip", 100_000)
    release(box.home, {ZIP: z})
    box.feed.mode = "nolength"
    box.feed.files[f"/feed/v1/desktop/{sha(z)}"] = z + body("x", 40_000_000)
    assert "larger" in _failed(box).reason


def test_cut_off_download_can_be_tried_again(box, monkeypatch):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.put(z)
    box.feed.mode = "cut"
    a = _failed(box)
    assert "cut off" in a.reason
    box.feed.mode = "ok"
    assert df.get(ZIP).state == "failed" and len(box.feed.hits) == 1  # still paused
    df._jobs[sha(z)].retry_at = 0
    df.get(ZIP)
    assert wait_state(ZIP).state == "ready"


def test_repeated_requests_cannot_repeat_failing_downloads(box):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.files[f"/feed/v1/desktop/{sha(z)}"] = body("bad", len(z))
    pauses = []
    for _ in range(3):
        df.get(ZIP)
        settle()
        for _ in range(20):
            box.web.get(f"/static/desktop/{ZIP}")
        pauses.append(df.get(ZIP).retry_in)
        df._jobs[sha(z)].retry_at = 0
    assert len(box.feed.hits) == 3
    assert pauses[0] < pauses[1] < pauses[2]


def test_feed_without_the_file_and_feed_down(box, monkeypatch):
    release(box.home, {ZIP: body("zip"), EXE: body("exe")})
    assert "does not have this file" in _failed(box).reason
    monkeypatch.setenv("NEO_FEED_URL", "http://127.0.0.1:9/feed")
    assert "could not reach" in _failed(box, EXE).reason


def test_redirects_are_never_followed(box):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.put(z)
    other = Feed()
    try:
        other.put(z)
        box.feed.other = f"{other.base}/v1/desktop/{sha(z)}"
        box.feed.mode = "redirect"
        assert "302" in _failed(box).reason
        assert other.hits == []
    finally:
        other.close()


def test_no_disk_space(box, monkeypatch):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.put(z)
    monkeypatch.setattr(df, "MIN_FREE_BYTES", 1 << 62)
    assert "disk space" in _failed(box).reason
    assert box.feed.hits == []


def test_disk_filling_up_halfway(box, monkeypatch):
    z = body("zip", 12_000_000)
    release(box.home, {ZIP: z})
    box.feed.put(z)
    monkeypatch.setattr(df, "room", lambda *a: None)
    monkeypatch.setattr(df, "MIN_FREE_BYTES", 1 << 62)
    assert "disk space" in _failed(box).reason


# ------------------------------------------------------------ at the same time

def test_two_people_at_once_make_one_download(box):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.put(z)
    box.feed.gate.clear()
    out = []
    ts = [threading.Thread(target=lambda: out.append(df.get(ZIP).state)) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out == ["downloading"] * 12
    box.feed.gate.set()
    assert wait_state(ZIP).state == "ready"
    assert len(box.feed.hits) == 1


def test_two_processes_at_once_make_one_download(box):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.put(z)
    box.feed.gate.clear()
    code = ("import json,sys\nfrom pathlib import Path\nfrom neo.core import desktop_files as d\n"
            "d.store_dir=lambda: Path(sys.argv[1])\nd._other_sources=lambda: []\nd.MIN_FREE_BYTES=0\n"
            "print(d.obtain(sys.argv[2], json.loads(sys.argv[3]), sys.argv[4]).name)\n")
    ps = [subprocess.Popen([sys.executable, "-c", code, str(box.store), ZIP,
                            json.dumps(entry(z)), box.feed.base],
                           cwd=REPO, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    until = time.time() + 20
    while not box.feed.hits and time.time() < until:
        time.sleep(0.05)
    time.sleep(1)
    box.feed.gate.set()
    assert [p.communicate(timeout=30)[0].strip() for p in ps] == [sha(z)] * 2
    assert len(box.feed.hits) == 1


# ------------------------------------------------------------ what may be fetched

@pytest.mark.parametrize("path", [
    "/static/desktop/Neo-9.9.9-arm64.tgz",
    "/static/desktop/Neo-Setup-..%2f..%2fx.exe",
    "/static/desktop/..%2f..%2f..%2fMANIFEST.json",
    "/static/desktop/%2e%2e/%2e%2e/MANIFEST.json",
    "/static/desktop/Neo-Setup.exe%0a",
    "/static/desktop/Neo-Setup.exe%00",
    "/static/desktop/downloads.json.part",
    "/static/desktop/" + "a" * 64,
])
def test_only_listed_names_reach_the_feed(box, path):
    release(box.home, {ZIP: body("zip")})
    r = box.web.get(path)
    assert r.status_code == 404
    assert box.feed.hits == [] and not box.store.exists()


def test_a_head_request_starts_nothing(box):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.put(z)
    assert box.web.head(f"/static/desktop/{ZIP}").status_code == 503
    assert df._jobs == {} and box.feed.hits == []


@pytest.mark.parametrize("bad", [
    {"path": "../../etc/passwd"}, {"path": "https://evil.example/x"},
    {"path": "v1/desktop/" + "0" * 64}, {"sha256": "../x"}, {"sha256": None}, {"size": 0},
    {"size": -1}, {"size": True}, {"size": "9"}, {"size": 1 << 50},
])
def test_odd_list_entries_are_ignored(bad):
    good = entry(b"a")
    assert df.parse_list({"files": {ZIP: good}}) == {ZIP: good}
    assert df.parse_list({"files": {ZIP: {**good, **bad}}}) == {}


def test_odd_lists_and_names_are_ignored():
    for doc in ({}, {"files": None}, {"files": []}, {"files": {ZIP: "x"}}):
        assert df.parse_list(doc) == {}
    for n in ("../Neo-Setup.exe", "Neo-Setup.exe\n", "evil.exe", "", "Neo-Setup.exe/x"):
        assert df.parse_list({"files": {n: entry(b"a")}}) == {}


@pytest.mark.parametrize("base,ok", [
    ("https://updates.example.org/api/neo/feed", True), ("http://127.0.0.1:8000/x", True),
    ("http://updates.example.org/x", False), ("https://u:p@updates.example.org/x", False),
    ("https://updates.example.org/x?y=1", False), ("file:///etc", False),
    ("ftp://updates.example.org", False), ("", False), ("https://", False),
    ("https://h:notaport/x", False)])
def test_feed_address(base, ok):
    assert (df.check_base(base) is not None) is ok


def test_planted_links_are_not_followed(box, tmp_path):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.put(z)
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep me")
    box.store.mkdir()
    (box.store / sha(z)).symlink_to(victim)
    (box.store / f"{sha(z)}.part").symlink_to(victim)
    df.get(ZIP)
    assert wait_state(ZIP).path.read_bytes() == z
    assert victim.read_bytes() == b"keep me"
    assert not (box.store / sha(z)).is_symlink()


def test_a_link_with_the_right_bytes_is_still_not_served(box, tmp_path):
    z = body("zip")
    release(box.home, {ZIP: z})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_bytes(z)
    box.store.mkdir()
    (box.store / sha(z)).symlink_to(elsewhere)
    assert df.verified(entry(z)) is None


def test_store_or_lock_that_is_a_link_is_refused(box, tmp_path):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.put(z)
    away = tmp_path / "away"
    away.mkdir()
    box.store.symlink_to(away)
    df.get(ZIP)
    assert wait_state(ZIP).state == "failed"
    assert list(away.iterdir()) == [] and box.feed.hits == []
    box.store.unlink()
    box.store.mkdir()
    (box.store / f"{sha(z)}.lock").symlink_to(tmp_path / "made")
    df._jobs.clear()
    df.get(ZIP)
    assert wait_state(ZIP).state == "failed"
    assert not (tmp_path / "made").exists()


# ------------------------------------------------------------ not available

def test_a_release_that_lists_nothing(box):
    release(box.home, {})
    r = box.web.get(f"/static/desktop/{ZIP}", headers=BROWSER)
    assert r.status_code == 404 and "Not available for this server" in r.text
    assert box.web.get(f"/static/desktop/{ZIP}").text.startswith("Not available for this server.")
    av = box.web.get("/static/desktop/available.json").json()
    assert av["mac_zip_arm64"] is None and av["win_installer"] is None and av["version"] is None
    assert box.feed.hits == []


def test_no_feed_and_no_bundle_is_not_available(box, monkeypatch):
    monkeypatch.delenv("NEO_FEED_URL")
    release(box.home, {ZIP: body("zip")})
    assert df.get(ZIP).state == "unavailable"
    assert box.web.get("/static/desktop/available.json").json()["mac_zip_arm64"] is None
    assert box.web.get("/static/desktop/manifest.json").status_code == 404


def test_the_page_offers_listed_apps_before_they_are_here(box):
    release(box.home, {ZIP: body("zip"), EXE: body("exe")})
    av = box.web.get("/static/desktop/available.json").json()
    assert av["mac_zip_arm64"] == ZIP and av["version"] == "0.9.1"
    assert box.feed.hits == []  # looking at the page downloads nothing


def test_windows_is_offered_from_a_release_only_when_signed(box, monkeypatch):
    from neo.web.routes import desktop_install as di
    release(box.home, {ZIP: body("zip"), EXE: body("exe")})
    av = box.web.get("/static/desktop/available.json").json()
    assert av["win"] is False and av["win_installer"] is None
    real = di._json
    monkeypatch.setattr(di, "_json", lambda n: {**real(n), "windows_signed": True})
    assert di.availability()["win_installer"] == EXE


# ------------------------------------------------------------ no internet

@pytest.mark.parametrize("by_hash", [False, True])
def test_offline_bundle(box, monkeypatch, by_hash):
    monkeypatch.delenv("NEO_FEED_URL")
    z = body("zip")
    release(box.home, {ZIP: z})
    b = box.data / "desktop-bundle"
    b.mkdir()
    (b / (sha(z) if by_hash else ZIP)).write_bytes(z)
    df.get(ZIP)
    assert wait_state(ZIP).path.read_bytes() == z


def test_offline_bundle_with_the_wrong_file_or_a_link(box, monkeypatch, tmp_path):
    monkeypatch.delenv("NEO_FEED_URL")
    z = body("zip")
    release(box.home, {ZIP: z})
    b = box.data / "desktop-bundle"
    b.mkdir()
    (b / ZIP).write_bytes(body("bad", len(z)))
    assert "desktop-bundle" in _failed(box).reason
    (b / ZIP).unlink()
    (tmp_path / "x").write_bytes(z)
    (b / ZIP).symlink_to(tmp_path / "x")
    assert df.get(ZIP).state == "unavailable"


def test_bundle_command(box, tmp_path, capsys):
    z, t = body("zip"), body("tgz")
    release(box.home, {ZIP: z, TGZ: t, ALIAS: t})
    box.feed.put(z, t)
    out = tmp_path / "out"
    lst = box.home / df.REL_DIR / df.LIST_NAME
    assert df.main(["fetch", "--feed", box.feed.base, "--list", str(lst), "--out", str(out)]) == 0
    assert {p.name for p in out.iterdir()} == {sha(z), sha(t)}
    box.feed.files[f"/feed/v1/desktop/{sha(z)}"] = body("bad", len(z))
    (out / sha(z)).unlink()
    assert df.main(["fetch", "--feed", box.feed.base, "--list", str(lst), "--out", str(out)]) == 1
    assert {p.name for p in out.iterdir()} == {sha(t)}
    assert df.main(["status"]) == 0
    assert "not downloaded yet" in capsys.readouterr().out


# ------------------------------------------------------------ updates

OLD_TGZ = "Neo-0.9.0-arm64.tgz"


def test_older_apps_stay_on_offer_until_the_new_ones_are_here(box):
    old, new = body("old"), body("new")
    release(box.home.parent / "old", {OLD_TGZ: old, ZIP: old}, "0.9.0", inside=True, tgz=OLD_TGZ)
    release(box.home, {TGZ: new, ZIP: new})
    box.feed.put(new)
    box.feed.gate.clear()
    m = box.web.get("/static/desktop/manifest.json").json()  # an app's own check
    assert m["version"] == "0.9.0"
    assert box.web.get(m["mac"]["arm64"]).content == old
    assert box.web.get(f"/static/desktop/{ZIP}").content == old
    assert box.web.get("/static/desktop/available.json").json()["version"] == "0.9.0"
    box.feed.gate.set()  # that check started the new download
    settle()
    m = box.web.get("/static/desktop/manifest.json").json()
    assert m["version"] == "0.9.1"
    assert box.web.get(m["mac"]["arm64"]).content == new


def test_the_signature_an_app_gets_belongs_to_the_list_it_gets(box):
    """An app with an update key built in takes the list only with its own
    signature: another server has to pass both on, always from one release."""
    old, new = body("old"), body("new")
    release(box.home.parent / "old", {OLD_TGZ: old}, "0.9.0", inside=True, tgz=OLD_TGZ)
    release(box.home, {TGZ: new})
    (box.home.parent / "old" / df.REL_DIR / "manifest.json.sig").write_text("sig 0.9.0")
    (box.home / df.REL_DIR / "manifest.json.sig").write_text("sig 0.9.1")
    box.feed.put(new)
    box.feed.gate.clear()

    def served():
        m = box.web.get("/static/desktop/manifest.json")
        return m.json()["version"], box.web.get("/static/desktop/manifest.json.sig").text

    assert served() == ("0.9.0", "sig 0.9.0")
    box.feed.gate.set()
    settle()
    assert served() == ("0.9.1", "sig 0.9.1")
    assert box.web.get("/static/desktop/manifest.json").content == \
        (box.home / df.REL_DIR / "manifest.json").read_bytes()  # the signed bytes


def test_a_rolled_back_server_never_offers_the_newer_apps(box):
    release(box.home.parent / "newer", {"Neo-0.9.9-arm64.tgz": body("n")}, "0.9.9",
            inside=True, tgz="Neo-0.9.9-arm64.tgz")
    release(box.home, {TGZ: body("t")})
    assert df.offered_manifest()["version"] == "0.9.1"


def test_an_unchanged_app_is_taken_from_the_older_release(box, monkeypatch):
    monkeypatch.delenv("NEO_FEED_URL")
    t = body("same")
    release(box.home.parent / "old", {TGZ: t}, inside=True)
    release(box.home, {TGZ: t})
    df.get(TGZ)
    settle()
    assert (box.store / sha(t)).read_bytes() == t and box.feed.hits == []


def test_a_package_with_the_apps_inside_still_works(box):
    t = body("tgz")
    release(box.home, {TGZ: t, ZIP: t}, inside=True)
    assert box.web.get(f"/static/desktop/{TGZ}").content == t
    assert box.web.get("/static/desktop/manifest.json").json()["version"] == "0.9.1"
    av = box.web.get("/static/desktop/available.json").json()
    assert av["mac_zip_arm64"] == ZIP and av["version"] == "0.9.1"
    assert box.feed.hits == []


def test_apps_put_in_place_on_the_server_win(box):
    release(box.home, {TGZ: body("tgz"), ZIP: body("zip")})
    d = box.data / "static/desktop"
    d.mkdir(parents=True)
    (d / "manifest.json").write_text('{"version": "7.0.0"}')
    (d / ZIP).write_bytes(b"mine")
    assert box.web.get("/static/desktop/manifest.json").json() == {"version": "7.0.0"}
    assert box.web.get(f"/static/desktop/{ZIP}").content == b"mine"
    assert box.web.get(f"/static/desktop/{TGZ}").status_code == 404
    av = box.web.get("/static/desktop/available.json").json()
    assert av["version"] == "7.0.0" and av["mac_arm64"] is False
    assert box.feed.hits == []


def test_a_devices_update_starts_the_download_and_is_offered(box, monkeypatch):
    from neo.core import devices
    monkeypatch.setattr(devices, "DESKTOP_MANIFEST", box.data / "static/desktop/manifest.json")
    t = body("tgz")
    release(box.home, {TGZ: t})
    box.feed.put(t)
    assert devices.latest_app_version("darwin", "arm64") == "0.9.1"
    df.prefetch("darwin", "arm64")
    settle()
    assert (box.store / sha(t)).is_file()
    df.prefetch("linux", None)
    df.prefetch(None, None)


def test_tidy_deletes_unused_files_never_the_offered_ones(box):
    old, new = body("old"), body("new")
    release(box.home.parent / "old", {OLD_TGZ: old}, "0.9.0", tgz=OLD_TGZ)
    release(box.home, {TGZ: new})
    stale = sha(b"stale")
    box.store.mkdir()
    for n, b in ((sha(old), old), (stale, b"stale"), (f"{stale}.part", b"x"), (f"{sha(new)}.part", b"x")):
        (box.store / n).write_bytes(b)
    (box.store / "notes.txt").write_text("not ours")
    assert df.tidy() == [stale]  # 0.9.0 is still what this server offers
    assert {p.name for p in box.store.iterdir() if not p.name.endswith(".lock")} \
        == {sha(old), "notes.txt"}
    box.feed.put(new)
    df.get(TGZ)
    settle()  # a finished download tidies
    assert not (box.store / sha(old)).exists() and (box.store / sha(new)).exists()


def test_tidy_with_an_unreadable_list_deletes_nothing(box):
    release(box.home, {})
    (box.home / df.REL_DIR / df.LIST_NAME).write_text("{broken")
    box.store.mkdir()
    (box.store / sha(b"x")).write_bytes(b"x")
    assert df.tidy() == []
    assert (box.store / sha(b"x")).exists()


def test_tidy_leaves_a_running_download_alone(box):
    z = body("zip")
    release(box.home, {ZIP: z})
    box.feed.put(z)
    box.feed.gate.clear()
    df.get(ZIP)
    until = time.time() + 10
    while not list(box.store.glob("*.part")) and time.time() < until:
        time.sleep(0.02)
    df.tidy()
    assert list(box.store.glob("*.part"))
    box.feed.gate.set()
    assert wait_state(ZIP).state == "ready"


# ------------------------------------------------------------ the install command

def _install_sh(tmp_path, answers: list[tuple[int, str]]):
    """Run install.sh up to its download with a curl that gives ``answers``."""
    text = (REPO / "neo/web/static/desktop/install.sh").read_text()
    a, b = text.index('echo "Downloading Neo ($ARCH)..."'), text.index('mkdir -p "$TMP/x"')
    fake = tmp_path / "bin"
    fake.mkdir()
    (tmp_path / "answers").write_text("".join(f"{c}|{t}\n" for c, t in answers))
    (fake / "curl").write_text(f"""#!/bin/bash
echo "$*" >> {tmp_path}/calls
line=$(head -n 1 {tmp_path}/answers); sed -i 1d {tmp_path}/answers
while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; shift; done
echo "${{line#*|}}" > "$out"; printf %s "${{line%%|*}}"
""")
    (fake / "sleep").write_text("#!/bin/bash\n")
    for n in ("curl", "sleep"):
        (fake / n).chmod(0o755)
    return subprocess.run(
        ["bash", "-euc", f"TMP={tmp_path}; ARCH=arm64; BASE=http://h; TGZ={ALIAS}\n" + text[a:b]],
        env={"PATH": f"{fake}:/usr/bin:/bin"}, capture_output=True, text=True, timeout=30)


def test_install_command_waits_then_installs(tmp_path):
    r = _install_sh(tmp_path, [(503, "Still downloading. 1 of 2"), (503, "Still downloading. 2 of 2"),
                               (200, "APP")])
    assert r.returncode == 0, r.stderr
    assert r.stdout.count("Still downloading") == 2
    assert (tmp_path / "neo.tgz").read_text() == "APP\n"


def test_install_command_says_when_the_download_failed(tmp_path):
    r = _install_sh(tmp_path, [(424, "Download failed. Try again in 2 minutes.")])
    assert r.returncode == 1 and "Download failed" in r.stderr


# ------------------------------------------------------------ pins

def test_names_match_the_release_tool():
    sys.path.insert(0, str(REPO / "tools"))
    import neo_release as nr
    assert df.APP_NAME_RE.pattern.replace(r"\Z", "$") == nr.DESKTOP_ASSET_RE.pattern


def test_download_links_do_not_save_the_waiting_page():
    """A link with the ``download`` attribute saves whatever comes back."""
    for f in ("DesktopApp", "InstallPrompt", "SetupChecklist"):
        text = (REPO / f"web/src/components/{f}.tsx").read_text()
        for tag in text.split("<")[1:]:
            if tag.startswith(("a ", "AccentButton", "GhostButton")):
                assert "download" not in tag.split(">")[0].replace("-download", "").replace(
                    "b.download", "").split() , f
