"""The one-line installer, end to end, against a LOCAL HTTPS feed.

The emitted ``install.sh`` (neo/release/bootstrap.py + neo/install/bootstrap.sh.in)
runs in a real bash against the real feed routes (neo/web/routes/neo_feed.py over
uvicorn with a throwaway self-signed certificate). The only test affordances in
the script are ``NEO_TEST_CA_BUNDLE`` (an extra CA for curl — verification stays
ON, there is no -k) and the ``NEO_PREFIX`` / ``NEO_DATA`` / ``NEO_ETC``
path overrides, so nothing touches /opt, /var/lib or /etc. The release artifact is
a tiny tarball whose neo/install/install.sh only records how it was called.

Each refusal test asserts that the hand-off NEVER happened — "nothing from an
unverified artifact ran" is the property, not just a non-zero exit.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from neo.release import bootstrap, signing  # noqa: E402

pytestmark = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("openssl") and shutil.which("curl")),
    reason="needs bash, openssl and curl")

VERSION = "2026.11.10.1"
ART = f"neo-{VERSION}.tar.gz"
EMPTY = hashlib.sha256(b"").hexdigest()
ADMIN = "admin@example.org"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _artifact(version: str = VERSION) -> bytes:
    """A release tarball whose installer records its argv + environment."""
    script = (
        "#!/usr/bin/env bash\n"
        "set -eu\n"
        'printf "%s\\n" "$@" > "$NEO_E2E_RECORD"\n'
        'env > "$NEO_E2E_RECORD.env"\n'
    ).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        ti = tarfile.TarInfo(f"neo-{version}/neo/install/install.sh")
        ti.size = len(script)
        ti.mode = 0o755
        t.addfile(ti, io.BytesIO(script))
    return buf.getvalue()


class Feed:
    """Publisher side: keys, feed dir, a TLS uvicorn running the real routes."""

    def __init__(self, tmp: Path, monkeypatch):
        self.tmp = tmp
        self.key = Ed25519PrivateKey.generate()
        self.feed_dir = tmp / "feed"
        (self.feed_dir / "v1" / "channels").mkdir(parents=True)
        (self.feed_dir / "artifacts").mkdir()
        monkeypatch.setenv("NEO_STATE_DB", str(tmp / "pub-state.db"))
        monkeypatch.setenv("NEO_FEED_DIR", str(self.feed_dir))
        monkeypatch.setenv("NEO_DATA", str(tmp / "pub-data"))
        (tmp / "pub-data").mkdir()
        self.cert, self.certkey = tmp / "cert.pem", tmp / "certkey.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
             "-nodes", "-keyout", str(self.certkey), "-out", str(self.cert), "-days", "1",
             "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
            check=True, capture_output=True)
        self.port = _free_port()
        self.url = f"https://127.0.0.1:{self.port}/api/neo/feed"
        self.hits: list[str] = []
        self._serve()

    def _serve(self):
        import uvicorn
        from fastapi import FastAPI, Request

        from neo.core import org_config
        from neo.web.routes import neo_feed as r_feed

        app = FastAPI()

        @app.middleware("http")
        async def _count(request: Request, call_next):
            self.hits.append(f"{request.method} {request.url.path}")
            return await call_next(request)

        r_feed.register_router(app)
        org_config.set("publisher_enabled", True, by="test")
        cfg = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error",
                             ssl_certfile=str(self.cert), ssl_keyfile=str(self.certkey),
                             lifespan="off")
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(200):
            if self.server.started:
                return
            time.sleep(0.02)
        raise RuntimeError("feed server did not start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=5)

    # -- publishing ------------------------------------------------------
    def put_artifact(self, data: bytes, name: str = ART, sign_with=None) -> str:
        p = self.feed_dir / "artifacts" / name
        p.write_bytes(data)
        signing.sign_file(sign_with or self.key, p)
        return (p.with_name(name + ".sig")).read_text().strip()

    def put_pointer(self, ptr: dict, *, sign_with=None, channel: str = "stable") -> bytes:
        body = (json.dumps(ptr, indent=1, sort_keys=True) + "\n").encode()
        d = self.feed_dir / "v1" / "channels"
        (d / f"{channel}.json").write_bytes(body)
        sig = signing.sign_digest(sign_with or self.key, signing.sha256_bytes(body))
        (d / f"{channel}.json.sig").write_text(sig + "\n")
        return body

    def publish(self, version: str = VERSION, data: bytes | None = None, **extra) -> dict:
        data = _artifact(version) if data is None else data
        name = f"neo-{version}.tar.gz"
        sig = self.put_artifact(data, name)
        now = int(time.time())
        ptr = {"channel": "stable", "version": version,
               "url": f"/api/neo/feed/v1/artifacts/{name}",
               "sha256": hashlib.sha256(data).hexdigest(), "sig": sig,
               "manifest": {"version": version}, "published_at": "2026-11-10T00:00:00Z",
               "issued_at": now,
               "publisher_key": signing.fingerprint(signing.public_pem(self.key.public_key()))}
        ptr.update(extra)
        self.put_pointer(ptr)
        return ptr

    def emit(self, key=None) -> Path:
        bootstrap.emit(self.feed_dir, feed_url=self.url, key=key or self.key)
        return self.feed_dir / "install.sh"

    def invite(self, channel: str = "stable") -> str:
        from neo.core import neo_feed as feed

        return feed.create_invite(channel, by="root@example.org")["code"]

    def email_invite(self, email: str = ADMIN, channel: str = "stable") -> None:
        from neo.core import neo_feed as feed

        assert feed.create_invite(channel, by="root@example.org", email=email)["code"] is None

    def installations(self) -> list[dict]:
        from neo.core import neo_feed as feed

        with feed._conn(None) as c:
            return [dict(r) for r in c.execute("SELECT * FROM neo_installations")]

    def invites(self) -> list[dict]:
        from neo.core import neo_feed as feed

        return feed.list_invites()


@pytest.fixture()
def pub(tmp_path, monkeypatch):
    f = Feed(tmp_path, monkeypatch)
    yield f
    f.stop()


class Box:
    """The fresh machine: private /opt, /var/lib, /etc stand-ins + argv logging shims."""

    def __init__(self, tmp: Path, pub: Feed):
        self.tmp, self.pub = tmp, pub
        self.root, self.data, self.etc = tmp / "opt-neo", tmp / "var-lib-neo", tmp / "etc-neo"
        self.record = tmp / "handoff.args"
        self.argv_log = tmp / "argv.log"
        self.shims = tmp / "shims"
        self.shims.mkdir(exist_ok=True)
        # Every external tool the installer might hand the invite to logs its argv.
        for tool in ("curl", "openssl", "python3", "tar", "base64"):
            real = shutil.which(tool)
            sh = self.shims / tool
            sh.write_text(f'#!/bin/bash\nprintf "%s\\0" {tool} "$@" >> "{self.argv_log}"\n'
                          f'printf "\\n" >> "{self.argv_log}"\nexec {real} "$@"\n')
            sh.chmod(0o755)

    def env(self, **extra) -> dict:
        e = {"PATH": f"{self.shims}:/usr/local/bin:/usr/bin:/bin", "HOME": str(self.tmp),
             "NEO_PREFIX": str(self.root), "NEO_DATA": str(self.data),
             "NEO_ETC": str(self.etc), "NEO_TEST_CA_BUNDLE": str(self.pub.cert),
             "NEO_BOOTSTRAP_ALLOW_NONROOT": "1", "NEO_E2E_RECORD": str(self.record),
             "TMPDIR": str(self.tmp), "NEO_EMAIL": ADMIN}
        e.update(extra)
        return {k: v for k, v in e.items() if v is not None}

    def run(self, script: Path | bytes, *args: str, stdin_script: bool = False, **env):
        """``stdin_script`` runs it exactly like ``curl ... | bash``."""
        body = script if isinstance(script, bytes) else script.read_bytes()
        if stdin_script:
            return subprocess.run(["bash", "-s", "--", *args], input=body, env=self.env(**env),
                                  capture_output=True, timeout=120, start_new_session=True)
        p = self.tmp / "install.sh"
        p.write_bytes(body)
        return subprocess.run(["bash", str(p), *args], stdin=subprocess.DEVNULL,
                              env=self.env(**env), capture_output=True, timeout=120,
                              start_new_session=True)

    @property
    def handed_off(self) -> bool:
        return self.record.exists()

    def args(self) -> list[str]:
        return self.record.read_text().splitlines()


@pytest.fixture()
def box(tmp_path, pub):
    d = tmp_path / "box"
    d.mkdir()
    return Box(d, pub)


def _out(r) -> str:
    return (r.stdout + r.stderr).decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# happy path + enroll once
# ---------------------------------------------------------------------------

def test_happy_path_piped_like_curl_bash(pub, box):
    pub.publish()
    script = pub.emit()
    code = pub.invite()
    r = box.run(script, "--yes", stdin_script=True, NEO_INVITE=code)
    assert r.returncode == 0, _out(r)
    assert box.handed_off, _out(r)
    args = box.args()
    # handed the LOCAL verified artifact, the EMBEDDED key and the embedded feed
    art = Path(args[args.index("--artifact") + 1])
    assert art.name == ART
    pem = Path(args[args.index("--pubkey") + 1])
    assert args[args.index("--feed") + 1] == pub.url
    assert "--yes" in args  # onboarding flags pass through
    assert "--invite" not in args
    # the one answer goes on to the installer, which pins it for the setup link
    assert args[args.index("--admin-email") + 1] == ADMIN
    # a code invite redeemed WITH an address binds the enrollment to it
    assert [i["email"] for i in pub.installations()] == [ADMIN]
    # the release installer's environment never sees the invite
    assert code not in (box.record.with_name(box.record.name + ".env")).read_text()
    # enrollment: root-only key, instance id where the updater reads it
    fc = box.data / "feed-client"
    assert stat.S_IMODE((fc / "instance.key").stat().st_mode) == 0o600
    assert (fc / "instance.key").stat().st_size == 32
    meta = json.loads((fc / "instance.json").read_text())
    assert meta["instance_id"].startswith("inst_") and meta["feed_url"] == pub.url
    # the invite is now spent
    assert [i["status"] for i in pub.invites()] == ["redeemed"]
    # and never appeared in output or on ANY process's argv
    assert code not in _out(r)
    assert code.encode() not in box.argv_log.read_bytes()
    # every network call pins the protocol to HTTPS and TLS 1.2+, never -k
    curls = [ln.split(b"\0")[1:-1] for ln in box.argv_log.read_bytes().split(b"\n")
             if ln.startswith(b"curl\0")]
    assert len(curls) >= 3  # redeem, pointer, artifact
    for argv in curls:
        assert argv[:2] == [b"--proto", b"=https"] and b"--tlsv1.2" in argv, argv
        assert not {b"-k", b"--insecure", b"--proto-redir"} & set(argv), argv
        assert all(a.startswith(b"https://") for a in argv if b"://" in a), argv
    del pem


def test_enrollment_key_is_the_one_the_updater_uses(pub, box):
    """The updater's FeedClient signs with what the installer stored."""
    from neo.core import neo_feed_client as fc

    pub.publish()
    r = box.run(pub.emit(), NEO_INVITE=pub.invite())
    assert r.returncode == 0, _out(r)
    st = fc.FeedClient(box.data).status()
    assert st["enrolled"] and st["feed_url"] == pub.url


def test_rerun_reuses_enrollment_and_never_burns_an_invite(pub, box):
    pub.publish()
    script = pub.emit()
    r1 = box.run(script, NEO_INVITE=pub.invite())
    assert r1.returncode == 0, _out(r1)
    iid = json.loads((box.data / "feed-client" / "instance.json").read_text())["instance_id"]
    n_redeems = sum(1 for h in pub.hits if h.endswith("/v1/redeem"))
    box.record.unlink()
    # No invite, no terminal: only possible because it reuses the enrollment.
    r2 = box.run(script)
    assert r2.returncode == 0, _out(r2)
    assert "already enrolled" in _out(r2)
    assert box.handed_off
    assert sum(1 for h in pub.hits if h.endswith("/v1/redeem")) == n_redeems
    assert json.loads((box.data / "feed-client" / "instance.json").read_text())["instance_id"] == iid


def test_invite_file_and_argv_warning(pub, box):
    pub.publish()
    script = pub.emit()
    f = box.tmp / "invite.txt"
    f.write_text(pub.invite() + "\n")
    r = box.run(script, "--invite-file", str(f))
    assert r.returncode == 0, _out(r)
    assert "WARNING" not in _out(r)

    (box.tmp / "b2").mkdir()
    box2 = Box(box.tmp / "b2", pub)
    code = pub.invite()
    r = box2.run(script, "--invite", code)
    assert r.returncode == 0, _out(r)
    assert "WARNING: --invite puts the code in your shell history" in _out(r)
    assert code not in _out(r)


def test_refused_invite_is_redacted_and_one_answer(pub, box):
    pub.publish()
    script = pub.emit()
    bogus = "neo-inv-" + "A" * 32
    r = box.run(script, NEO_INVITE=bogus)
    assert r.returncode != 0
    assert "refused the invite (invalid, already used, revoked or expired)" in _out(r)
    assert bogus not in _out(r)
    assert not box.handed_off


def test_no_email_and_no_terminal_refuses(pub, box):
    pub.publish()
    r = box.run(pub.emit(), NEO_EMAIL=None)
    assert r.returncode != 0 and "no email address and no terminal" in _out(r)
    assert not any("/v1/redeem" in h for h in pub.hits)
    assert not box.handed_off


# ---------------------------------------------------------------------------
# email invites: the address is the only answer
# ---------------------------------------------------------------------------

CONTINUES = "If admin@example.org has a Neo invite, the install continues..."


def test_email_invite_installs_with_only_the_address(pub, box):
    pub.publish()
    pub.email_invite(ADMIN)
    r = box.run(pub.emit(), stdin_script=True)
    assert r.returncode == 0, _out(r)
    assert box.handed_off
    assert CONTINUES in _out(r)
    assert any(h.endswith("/v1/redeem-email") for h in pub.hits)
    assert not any(h.endswith("/v1/redeem") for h in pub.hits)
    args = box.args()
    assert args[args.index("--admin-email") + 1] == ADMIN
    assert args.count("--admin-email") == 1
    assert [i["status"] for i in pub.invites()] == ["redeemed"]
    assert [i["email"] for i in pub.installations()] == [ADMIN]


def test_no_invite_for_the_address_fails_closed_with_the_same_words(pub, box):
    """The line printed before the answer is identical either way; the refusal
    is generic and nothing is handed off."""
    pub.publish()
    pub.email_invite("someone-else@example.org")
    r = box.run(pub.emit())
    assert r.returncode != 0
    assert CONTINUES in _out(r)
    assert "no usable Neo invite for admin@example.org" in _out(r)
    assert not box.handed_off
    assert [i["status"] for i in pub.invites()] == ["open"]


def test_email_flag_is_normalized_and_passed_once(pub, box):
    pub.publish()
    pub.email_invite(ADMIN)
    r = box.run(pub.emit(), "--email", "  Admin@Example.ORG ", NEO_EMAIL=None)
    assert r.returncode == 0, _out(r)
    args = box.args()
    assert args.count("--admin-email") == 1 and args[args.index("--admin-email") + 1] == ADMIN
    assert "--email" not in args


@pytest.mark.parametrize("bad", ["not-an-email", "a@b", "a b@example.org", 'x"@example.org',
                                 "a@example.org,b@example.org", "a@-example.org"])
def test_malformed_email_refused_before_any_network(pub, box, bad):
    pub.publish()
    pub.email_invite(ADMIN)
    r = box.run(pub.emit(), NEO_EMAIL=bad)
    assert r.returncode != 0 and "not an email address" in _out(r)
    assert not any("/v1/redeem" in h for h in pub.hits)
    assert not box.handed_off


# ---------------------------------------------------------------------------
# refusals: nothing from an unverified release runs
# ---------------------------------------------------------------------------

def test_tampered_artifact_refused(pub, box):
    pub.publish()
    # swap the bytes after the pointer was signed (sha no longer matches)
    (pub.feed_dir / "artifacts" / ART).write_bytes(_artifact() + b"evil")
    r = box.run(pub.emit(), NEO_INVITE=pub.invite())
    assert r.returncode != 0
    assert "sha256 MISMATCH" in _out(r)
    assert not box.handed_off


def test_artifact_with_matching_sha_but_bad_signature_refused(pub, box):
    """sha256 alone is not enough: the artifact's own signature must verify."""
    data = _artifact()
    rogue = Ed25519PrivateKey.generate()
    pub.publish(data=data)
    bad_sig = signing.sign_digest(rogue, hashlib.sha256(data).hexdigest())
    ptr = json.loads((pub.feed_dir / "v1" / "channels" / "stable.json").read_text())
    ptr["sig"] = bad_sig
    pub.put_pointer(ptr)  # pointer validly signed by the publisher, sig field rogue
    r = box.run(pub.emit(), NEO_INVITE=pub.invite())
    assert r.returncode != 0
    assert "signature does NOT verify" in _out(r)
    assert not box.handed_off


def test_tampered_pointer_refused(pub, box):
    pub.publish()
    p = pub.feed_dir / "v1" / "channels" / "stable.json"
    p.write_bytes(p.read_bytes().replace(b'"channel"', b'"channel" ', 1))
    r = box.run(pub.emit(), NEO_INVITE=pub.invite())
    assert r.returncode != 0
    assert "pointer's signature does NOT verify" in _out(r)
    assert not box.handed_off


def test_unsigned_pointer_refused(pub, box):
    pub.publish()
    (pub.feed_dir / "v1" / "channels" / "stable.json.sig").unlink()
    r = box.run(pub.emit(), NEO_INVITE=pub.invite())
    assert r.returncode != 0 and "UNSIGNED" in _out(r)
    assert not box.handed_off


def test_wrong_key_refused(pub, box):
    """A bootstrap whose embedded key is not the one signing the feed."""
    pub.publish()
    script = pub.emit(key=Ed25519PrivateKey.generate())
    r = box.run(script, NEO_INVITE=pub.invite())
    assert r.returncode != 0
    assert "does NOT verify against publisher key" in _out(r)
    assert not box.handed_off


def test_different_pinned_publisher_key_refused_before_redeem(pub, box):
    pub.publish()
    box.etc.mkdir()
    (box.etc / "publisher.pub").write_bytes(
        signing.public_pem(Ed25519PrivateKey.generate().public_key()))
    r = box.run(pub.emit(), NEO_INVITE=pub.invite())
    assert r.returncode != 0 and "DIFFERENT publisher key" in _out(r)
    assert not any(h.endswith("/v1/redeem") for h in pub.hits)  # invite not burned
    assert not box.handed_off


def test_rollback_refused(pub, box):
    pub.publish()
    (box.root / "releases" / "2026.12.01.1").mkdir(parents=True)
    r = box.run(pub.emit(), NEO_INVITE=pub.invite())
    assert r.returncode != 0
    assert "refusing to roll back" in _out(r)
    assert not box.handed_off


def test_same_version_reinstall_allowed(pub, box):
    pub.publish()
    (box.root / "releases" / VERSION).mkdir(parents=True)
    (box.root / "releases" / "2026.11.09.3").mkdir(parents=True)
    r = box.run(pub.emit(), NEO_INVITE=pub.invite())
    assert r.returncode == 0, _out(r)


@pytest.mark.parametrize("url", [
    "/api/neo/feed/v1/artifacts/../../../etc/passwd",
    f"/api/neo/feed/v1/artifacts/..%2f{ART}",
    "/api/neo/feed/v1/artifacts/neo-2026.11.10.1.tar.gz/../x.tar.gz",
    "/api/neo/feed/v1/artifacts/evil.tar.gz",
])
def test_traversal_or_foreign_filename_refused(pub, box, url):
    pub.publish(url=url)
    r = box.run(pub.emit(), NEO_INVITE=pub.invite())
    assert r.returncode != 0
    assert "failed validation" in _out(r)
    assert not box.handed_off
    assert not any("/artifacts/" in h for h in pub.hits)


@pytest.mark.parametrize("field,value", [("sha256", None), ("version", None),
                                         ("sha256", "abc"), ("version", "1.0/../x"),
                                         ("channel", "beta")])
def test_pointer_missing_or_malformed_fields_refused(pub, box, field, value):
    ptr = pub.publish()
    if value is None:
        ptr.pop(field)
    else:
        ptr[field] = value
    pub.put_pointer(ptr)
    r = box.run(pub.emit(), NEO_INVITE=pub.invite())
    assert r.returncode != 0 and "failed validation" in _out(r)
    assert not box.handed_off


def test_expired_pointer_refused(pub, box):
    now = int(time.time())
    pub.publish(issued_at=now - 10 * 86400, expires_at=now - 60)
    r = box.run(pub.emit(), NEO_INVITE=pub.invite())
    assert r.returncode != 0 and "EXPIRED" in _out(r)
    assert not box.handed_off


def test_http_feed_refused(pub, box):
    pub.publish()
    text = pub.emit().read_bytes().replace(b"https://127.0.0.1", b"http://127.0.0.1")
    r = box.run(text, NEO_INVITE=pub.invite())
    assert r.returncode != 0 and "non-HTTPS" in _out(r)
    assert not box.handed_off
    assert pub.hits == []


def test_untrusted_certificate_refused(pub, box):
    """Without the test CA the self-signed feed is NOT accepted: nothing skips TLS."""
    pub.publish()
    env = box.env(NEO_INVITE=pub.invite())
    env.pop("NEO_TEST_CA_BUNDLE")
    p = box.tmp / "install.sh"
    p.write_bytes(pub.emit().read_bytes())
    r = subprocess.run(["bash", str(p)], env=env, capture_output=True, stdin=subprocess.DEVNULL,
                       timeout=60)
    assert r.returncode != 0 and "could not reach" in _out(r)
    assert not box.handed_off


def test_truncated_script_runs_nothing(pub, box):
    """Cut the download at every line boundary and mid-line: nothing executes."""
    pub.publish()
    full = pub.emit().read_bytes()
    cuts = set()
    pos = 0
    for line in full.split(b"\n")[:-1]:
        start = pos
        pos += len(line) + 1
        cuts.update({pos, pos - 1, pos - max(1, len(line) // 2)})
        # Only top-level lines can execute in a functions-only script, so cut
        # those after every token (`main` alone would run the whole install).
        if line[:1] not in (b"", b" ", b"\t", b"#"):
            cuts.update(start + i for i, ch in enumerate(line) if ch in b" ;{}")
    # and every byte of the tail, where the one real call lives
    cuts.update(range(len(full) - 80, len(full)))
    cuts = sorted(c for c in cuts if 0 < c < len(full) - 1)
    assert len(cuts) > 300
    for c in cuts:
        r = box.run(full[:c], stdin_script=True, NEO_INVITE=pub.invite())
        assert r.returncode != 0 or not r.stdout, (c, _out(r))
        assert pub.hits == [], (c, full[max(0, c - 60):c])
        assert not box.handed_off and not box.data.exists() and not box.argv_log.exists(), c
    # the complete script (with and without its final newline) does run
    r = box.run(full.rstrip(b"\n"), stdin_script=True, NEO_INVITE=pub.invite())
    assert r.returncode == 0, _out(r)


def test_default_path_asks_only_the_email_on_the_tty(pub, box):
    """`curl | sudo bash` with no flags: ONE question at /dev/tty, the address."""
    import fcntl
    import pty
    import select
    import termios

    pub.publish()
    script = box.tmp / "install.sh"
    script.write_bytes(pub.emit().read_bytes())
    pub.email_invite(ADMIN)
    master, slave = pty.openpty()

    def _ctty():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen(["bash", str(script)], stdin=slave, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=box.env(NEO_EMAIL=None), preexec_fn=_ctty)
    os.close(slave)
    seen = b""
    sent = False
    deadline = time.time() + 60
    watch = select.poll()       # select() cannot take a descriptor above 1023
    watch.register(master, select.POLLIN)
    while time.time() < deadline:
        r = watch.poll(200)
        if r:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            seen += chunk
            if not sent and b"Your email address: " in seen:
                os.write(master, ADMIN.encode() + b"\n")
                sent = True
        if proc.poll() is not None and not r:
            break
    out, err = proc.communicate(timeout=60)
    os.close(master)
    assert sent, seen
    assert proc.returncode == 0, (out + err).decode()
    assert box.handed_off
    # exactly one question was asked, and it was the address
    assert seen.count(b"Your email address") == 1 and b"Invite code" not in seen
    assert CONTINUES.encode() in out + err
    args = box.args()
    assert args[args.index("--admin-email") + 1] == ADMIN


def test_die_redacts_the_invite(pub, box):
    """Belt and braces: even an error that quotes the invite prints [redacted]."""
    text = pub.emit().read_text()
    body = text.rstrip("\n").rsplit("\n", 1)[0]  # every function, no `main` call
    lib = box.tmp / "lib.sh"
    lib.write_text(body)
    code = "neo-inv-" + "Z" * 30
    r = subprocess.run(["bash", "-c", f'source "{lib}"; INVITE={code}; die "bad answer for {code}!"'],
                       capture_output=True, env=box.env())
    assert r.returncode == 1
    assert code not in _out(r) and "bad answer for [redacted]!" in _out(r)


# ---------------------------------------------------------------------------
# open channel: install-open.sh, no invite, signatures still mandatory
# ---------------------------------------------------------------------------

def _open_on(on: bool = True) -> None:
    from neo.core import org_config

    org_config.set("feed_open_channel", on, by="test")


def _emit_open(pub, key=None) -> Path:
    bootstrap.emit(pub.feed_dir, feed_url=pub.url, key=key or pub.key, mode="open")
    return pub.feed_dir / "install-open.sh"


def _no_enrollment_calls(pub) -> None:
    assert not any("/v1/redeem" in h for h in pub.hits), pub.hits
    assert not any(h.startswith("GET /api/neo/feed/v1/channels/") for h in pub.hits), pub.hits
    assert not any(h.startswith("GET /api/neo/feed/v1/artifacts/") for h in pub.hits), pub.hits


def test_open_channel_installs_with_no_invite_piped_like_curl_bash(pub, box):
    _open_on()
    pub.publish()
    r = box.run(_emit_open(pub), "--yes", stdin_script=True)
    assert r.returncode == 0, _out(r)
    assert box.handed_off, _out(r)
    args = box.args()
    assert Path(args[args.index("--artifact") + 1]).name == ART
    assert "--pubkey" in args and "--yes" in args
    assert args[args.index("--admin-email") + 1] == ADMIN
    # not enrolled, so no feed for the release installer, and no instance key made
    assert "--feed" not in args and "--invite" not in args
    assert not (box.data / "feed-client").exists()
    _no_enrollment_calls(pub)
    assert pub.installations() == [] and pub.invites() == []
    assert any(h == f"GET /api/neo/feed/v1/open/artifacts/{ART}" for h in pub.hits), pub.hits
    # it verified the pinned key, and still pins it the HTTPS way
    assert "no invite needed" in _out(r)
    curls = [ln.split(b"\0")[1:-1] for ln in box.argv_log.read_bytes().split(b"\n")
             if ln.startswith(b"curl\0")]
    assert len(curls) >= 2
    for argv in curls:
        assert argv[:2] == [b"--proto", b"=https"] and b"--tlsv1.2" in argv, argv
        assert not {b"-k", b"--insecure"} & set(argv), argv


def test_open_channel_beta_and_bad_channel(pub, box):
    _open_on()
    ptr = pub.publish()
    ptr["channel"] = "beta"
    pub.put_pointer(ptr, channel="beta")
    script = _emit_open(pub)
    r = box.run(script, "--channel", "beta")
    assert r.returncode == 0, _out(r)
    assert any(h == "GET /api/neo/feed/v1/open/channels/beta.json" for h in pub.hits)
    box.record.unlink()
    r = box.run(script, "--channel", "nightly")
    assert r.returncode != 0 and "--channel must be stable or beta" in _out(r)
    assert not box.handed_off


def test_open_channel_is_404_until_the_publisher_turns_it_on(pub, box):
    pub.publish()
    script = _emit_open(pub)
    _open_on(False)
    r = box.run(script)
    assert r.returncode != 0
    assert "could not fetch the stable channel pointer" in _out(r)
    assert not box.handed_off
    import urllib.request, ssl
    ctx = ssl.create_default_context(cafile=str(pub.cert))
    for path in ("/install-open.sh", "/api/neo/feed/v1/open/channels/stable.json",
                 f"/api/neo/feed/v1/open/artifacts/{ART}"):
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(f"https://127.0.0.1:{pub.port}{path}", context=ctx)
        assert ei.value.code == 404, path


def test_open_channel_does_not_open_the_invite_routes(pub, box):
    """Turning the open channel on leaves the invite channel's reads signed-only."""
    _open_on()
    pub.publish()
    import urllib.request, ssl
    ctx = ssl.create_default_context(cafile=str(pub.cert))
    for path in ("/api/neo/feed/v1/channels/stable.json", f"/api/neo/feed/v1/artifacts/{ART}"):
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(f"https://127.0.0.1:{pub.port}{path}", context=ctx)
        assert ei.value.code in (401, 403), path


def test_open_installer_refuses_an_invite(pub, box):
    _open_on()
    pub.publish()
    r = box.run(_emit_open(pub), NEO_INVITE=pub.invite())
    assert r.returncode != 0 and "needs no invite" in _out(r)
    assert not box.handed_off
    assert not any("/v1/redeem" in h for h in pub.hits)


def test_invite_installer_unchanged_by_open_mode(pub, box):
    """install.sh stays the invite installer: it still redeems, and --channel is refused."""
    _open_on()
    pub.publish()
    script = pub.emit()
    assert "feed mode      invite" in script.read_text()
    r = box.run(script, "--channel", "beta", NEO_INVITE=pub.invite())
    assert r.returncode != 0 and "--channel is only for the open installer" in _out(r)
    r = box.run(script, NEO_INVITE=pub.invite())
    assert r.returncode == 0, _out(r)
    assert box.args()[box.args().index("--feed") + 1] == pub.url
    assert sum(1 for h in pub.hits if h.endswith("/v1/redeem")) == 1


def test_open_and_invite_scripts_differ_only_by_mode(pub):
    pem = signing.public_pem(pub.key.public_key())
    inv = bootstrap.render(pub.url, pem)
    opn = bootstrap.render(pub.url, pem, "open")
    assert inv == bootstrap.render(pub.url, pem, "invite")
    assert "neo_embedded_mode() { printf '%s' 'open'; }" in opn
    assert "neo_embedded_mode() { printf '%s' 'invite'; }" in inv
    assert inv.replace("'invite'", "'open'").replace("feed mode      invite",
                                                     "feed mode      open") == opn
    with pytest.raises(bootstrap.BootstrapError):
        bootstrap.render(pub.url, pem, "anything")
    res = bootstrap.emit(pub.feed_dir, feed_url=pub.url, key=pub.key, mode="open")
    assert res["mode"] == "open" and Path(res["path"]).name == "install-open.sh"
    for n in bootstrap.OPEN_NAMES:
        assert (pub.feed_dir / n).is_file()
    sig = (pub.feed_dir / "install-open.sh.sig").read_text().strip()
    assert signing.verify_file(pub.key.public_key(), pub.feed_dir / "install-open.sh", sig)


def test_release_cli_emits_both_installers(pub):
    import importlib.util
    spec = importlib.util.spec_from_file_location("neo_release_cli", _ROOT / "tools" / "neo_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    res = mod.emit_bootstrap(feed=pub.feed_dir, feed_url=pub.url, key=pub.key)
    assert Path(res["path"]).name == "install.sh" and res["mode"] == "invite"
    assert Path(res["open"]["path"]).name == "install-open.sh"


# -- the refusals, in open mode: nothing from an unverified release runs --

def test_open_tampered_artifact_refused(pub, box):
    _open_on()
    pub.publish()
    (pub.feed_dir / "artifacts" / ART).write_bytes(_artifact() + b"evil")
    r = box.run(_emit_open(pub))
    assert r.returncode != 0
    assert "sha256 MISMATCH" in _out(r)
    assert not box.handed_off


def test_open_artifact_with_matching_sha_but_bad_signature_refused(pub, box):
    _open_on()
    data = _artifact()
    rogue = Ed25519PrivateKey.generate()
    pub.publish(data=data)
    ptr = json.loads((pub.feed_dir / "v1" / "channels" / "stable.json").read_text())
    ptr["sig"] = signing.sign_digest(rogue, hashlib.sha256(data).hexdigest())
    pub.put_pointer(ptr)
    r = box.run(_emit_open(pub))
    assert r.returncode != 0
    assert "signature does NOT verify" in _out(r)
    assert not box.handed_off


def test_open_artifact_sidecar_signature_is_checked_too(pub, box):
    """No sig in the pointer: the .sig file is fetched, and a rogue one is refused."""
    _open_on()
    data = _artifact()
    ptr = pub.publish(data=data)
    ptr.pop("sig")
    pub.put_pointer(ptr)
    rogue = Ed25519PrivateKey.generate()
    (pub.feed_dir / "artifacts" / f"{ART}.sig").write_text(
        signing.sign_digest(rogue, hashlib.sha256(data).hexdigest()) + "\n")
    r = box.run(_emit_open(pub))
    assert r.returncode != 0 and "signature does NOT verify" in _out(r)
    assert not box.handed_off
    assert any(h == f"GET /api/neo/feed/v1/open/artifacts/{ART}.sig" for h in pub.hits)


def test_open_tampered_pointer_refused(pub, box):
    _open_on()
    pub.publish()
    p = pub.feed_dir / "v1" / "channels" / "stable.json"
    p.write_bytes(p.read_bytes().replace(b'"channel"', b'"channel" ', 1))
    r = box.run(_emit_open(pub))
    assert r.returncode != 0
    assert "pointer's signature does NOT verify" in _out(r)
    assert not box.handed_off


def test_open_pointer_with_a_bad_signature_refused(pub, box):
    _open_on()
    pub.publish()
    ptr = json.loads((pub.feed_dir / "v1" / "channels" / "stable.json").read_text())
    pub.put_pointer(ptr, sign_with=Ed25519PrivateKey.generate())
    r = box.run(_emit_open(pub))
    assert r.returncode != 0
    assert "pointer's signature does NOT verify" in _out(r)
    assert not box.handed_off


def test_open_unsigned_pointer_refused(pub, box):
    _open_on()
    pub.publish()
    (pub.feed_dir / "v1" / "channels" / "stable.json.sig").unlink()
    r = box.run(_emit_open(pub))
    assert r.returncode != 0 and "UNSIGNED" in _out(r)
    assert not box.handed_off


def test_open_wrong_embedded_key_refused(pub, box):
    _open_on()
    pub.publish()
    r = box.run(_emit_open(pub, key=Ed25519PrivateKey.generate()))
    assert r.returncode != 0 and "does NOT verify" in _out(r)
    assert not box.handed_off


def test_open_different_pinned_publisher_key_refused(pub, box):
    _open_on()
    pub.publish()
    box.etc.mkdir(parents=True)
    other = Ed25519PrivateKey.generate()
    (box.etc / "publisher.pub").write_bytes(signing.public_pem(other.public_key()))
    r = box.run(_emit_open(pub))
    assert r.returncode != 0 and "DIFFERENT publisher key" in _out(r)
    assert not box.handed_off


def test_open_rollback_refused(pub, box):
    _open_on()
    pub.publish()
    (box.root / "releases" / "2026.12.01.1").mkdir(parents=True)
    r = box.run(_emit_open(pub))
    assert r.returncode != 0 and "refusing to roll back" in _out(r)
    assert not box.handed_off


def test_self_host_doc_has_the_open_one_liner():
    doc = (_ROOT / "docs" / "SELF-HOST.md").read_text()
    assert ("curl --proto '=https' --tlsv1.2 -fsSL https://<feed-host>/install-open.sh"
            " | sudo bash") in doc
    assert "feed_open_channel" in doc and "--channel beta" in doc
    assert "—" not in doc and "–" not in doc
