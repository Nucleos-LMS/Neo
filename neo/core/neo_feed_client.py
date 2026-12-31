"""Instance side of the Neo update feed: identity, redeem, check, opt-in report.

Used by the updater (``neo/install/neo_update.py``) and the Settings > Updates
panel. Everything an instance ever sends the publisher goes through here, so
the privacy rule lives here too:

    ``report()`` makes NO network call at all unless the org setting
    ``share_usage_stats`` is ON (default OFF). It does not send a "sharing is
    off" ping either — off means silence. Update checks (``check`` /
    ``download``) work regardless and carry only the request signature.

Identity: an ed25519 keypair generated on first use, private key at
``$NEO_DATA/feed-client/instance.key`` (0600, never printed or sent),
``instance.json`` beside it records {instance_id, feed_url, channel}.

CLI (installer / operators):
    python3 -m neo.core.neo_feed_client redeem --feed <url> --invite <code>
    python3 -m neo.core.neo_feed_client check [--channel beta]
    python3 -m neo.core.neo_feed_client status
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
import os
import secrets
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from neo.core import neo_feed_proto as proto
from neo.core import paths, safe_files

TIMEOUT = 30
USER_AGENT = "neo-feed-client/1"
MAX_ANSWER = 16 * 1024 * 1024  # any answer but a package: root reads these too
MIN_FREE_BYTES = 256 * 1024 * 1024  # a download never takes the disk below this


class FeedClientError(Exception):
    def __init__(self, msg: str, status: Optional[int] = None):
        super().__init__(msg)
        self.status = status


def share_usage_stats_enabled() -> bool:
    """The ONE gate on telemetry. Anything but an explicit True is off —
    including an unreadable settings store."""
    try:
        from neo.core import org_config  # noqa: WPS433

        return org_config.get("share_usage_stats", False) is True
    except Exception:  # noqa: BLE001
        return False


class FeedClient:
    def __init__(self, data_dir_: Optional[os.PathLike] = None,
                 urlopen: Optional[Callable[..., Any]] = None):
        self.dir = Path(data_dir_ or paths.data()) / "feed-client"
        self._urlopen = urlopen  # tests inject; default resolved per call

    # -- identity ----------------------------------------------------------
    @property
    def key_path(self) -> Path:
        return self.dir / "instance.key"

    @property
    def meta_path(self) -> Path:
        return self.dir / "instance.json"

    def _key_present(self) -> bool:
        try:
            return self.key_path.is_file()
        except OSError:  # e.g. the web user cannot traverse a root-held dir
            return False

    def _key(self, create: bool = False):
        try:
            if self.key_path.is_file():
                return proto.load_private(safe_files.plain_bytes(self.key_path))
        except PermissionError:
            # The one-line installer enrolls as root and keeps the key root-only
            # (0600): the updater, which runs as root, signs feed calls; a
            # web-facing process does not get the instance credential.
            raise FeedClientError("instance key is held by the updater (root); "
                                  "this process cannot sign feed calls") from None
        if not create:
            raise FeedClientError("no instance key — redeem an invite first")
        key = proto.new_private_key()
        d = self._open_dir()
        try:
            os.fchmod(d, 0o700)
            fd = os.open(self.key_path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=d)
            with os.fdopen(fd, "wb") as f:
                f.write(proto.private_bytes(key))
        finally:
            os.close(d)
        return key

    def meta(self) -> dict:
        try:
            m = json.loads(safe_files.plain_text(self.meta_path))
        except (OSError, ValueError, RecursionError):
            return {}
        return m if isinstance(m, dict) else {}

    def _open_dir(self) -> int:
        """The folder itself, never a link to another one: the installer enrolls as
        root, in a folder of the account Neo runs as."""
        self.dir.mkdir(parents=True, exist_ok=True)
        return os.open(self.dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def _write_meta(self, meta: dict) -> None:
        name = self.meta_path.name
        tmp = f"{name}.{secrets.token_hex(8)}.tmp"
        d = self._open_dir()
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=d)
            try:
                with os.fdopen(fd, "w") as f:
                    f.write(json.dumps(meta, indent=2, sort_keys=True))
                    os.fchmod(f.fileno(), 0o640)
                os.replace(tmp, name, src_dir_fd=d, dst_dir_fd=d)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp, dir_fd=d)
                raise
        finally:
            os.close(d)

    def public_key(self) -> str:
        return proto.public_b64(self._key(create=True))

    def enrolled(self) -> bool:
        """Only this folder is read, never the settings database: root asks this
        too, and root must not open a database the service user can swap."""
        return bool(self.meta().get("instance_id")) and self._key_present()

    def status(self) -> dict:
        m = self.meta()
        return {"enrolled": self.enrolled(),
                "instance_id": m.get("instance_id"), "feed_url": m.get("feed_url"),
                "channel": m.get("channel"), "redeemed_at": m.get("redeemed_at"),
                "share_usage_stats": share_usage_stats_enabled()}

    # -- transport ---------------------------------------------------------
    def _open(self, req: urllib.request.Request):
        opener = self._urlopen or urllib.request.urlopen
        return opener(req, timeout=TIMEOUT)

    def _url(self, rel: str) -> str:
        base = str(self.meta().get("feed_url") or "").rstrip("/")
        if not base:
            raise FeedClientError("not enrolled: no feed_url")
        if not base.lower().startswith(("https://", "http://")):
            raise FeedClientError("feed_url is not a web address")
        if rel.startswith("http://") or rel.startswith("https://"):
            return rel
        if rel.startswith("/"):
            p = urllib.parse.urlsplit(base)
            return f"{p.scheme}://{p.netloc}{rel}"
        return f"{base}/{rel}"

    def _signed(self, method: str, url: str, body: bytes = b"") -> urllib.request.Request:
        m = self.meta()
        iid = m.get("instance_id")
        if not iid:
            raise FeedClientError("not enrolled: no instance_id")
        path = urllib.parse.urlsplit(url).path
        headers = proto.sign_request(self._key(), iid, method, path, body, int(time.time()))
        headers["User-Agent"] = USER_AGENT
        if body:
            headers["Content-Type"] = "application/json"
        return urllib.request.Request(url, data=body or None, method=method, headers=headers)

    def _call(self, req, read: Callable[[Any], Any] = lambda r: r.read(MAX_ANSWER)) -> tuple[int, dict, Any]:
        try:
            with self._open(req) as r:
                return r.status, dict(r.headers.items()), read(r)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read(1200).decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001
                pass
            raise FeedClientError(f"HTTP {e.code} {detail}".strip(), status=e.code) from None
        except urllib.error.URLError as e:
            raise FeedClientError(f"feed unreachable: {e.reason}") from None

    # -- operations ----------------------------------------------------------
    def redeem(self, feed_url: str, invite: str = "", *, email: str = "") -> dict:
        """Enroll. ``invite`` is a legacy code invite (``email`` optional,
        bound into the proof); with only ``email`` the publisher redeems the
        pending invite issued to that address (``/v1/redeem-email``)."""
        if self.meta().get("instance_id"):
            raise FeedClientError("already enrolled; delete feed-client/ to re-enroll")
        invite, email = (invite or "").strip(), (email or "").strip().lower()
        if not invite and not email:
            raise FeedClientError("an invite code or an email address is required")
        key = self._key(create=True)
        if invite:
            payload = {"invite": invite, "instance_pubkey": proto.public_b64(key),
                       "proof": proto.sign(key, proto.redeem_message(invite, email))}
            if email:
                payload["email"] = email
            url = feed_url.rstrip("/") + "/v1/redeem"
        else:
            payload = {"email": email, "instance_pubkey": proto.public_b64(key),
                       "proof": proto.sign(key, proto.redeem_email_message(email))}
            url = feed_url.rstrip("/") + "/v1/redeem-email"
        body = json.dumps(payload).encode()
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json", "User-Agent": USER_AGENT})
        _st, _h, raw = self._call(req)
        out = json.loads(raw)
        self._write_meta({"instance_id": out["instance_id"], "channel": out.get("channel"),
                          "feed_url": feed_url.rstrip("/"), "redeemed_at": int(time.time())})
        return {"instance_id": out["instance_id"], "channel": out.get("channel")}

    def check_open(self, feed_url: str, channel: Optional[str] = None) -> dict:
        """The channel of a feed that needs no invite. What the updater installs is
        checked against the publisher's key there; this only says what is offered."""
        ch = channel or "stable"
        if ch not in proto.CHANNELS:
            raise FeedClientError(f"unknown channel {ch}")
        base = feed_url.rstrip("/") + "/v1"
        for path in ("open/channels", "channels"):
            try:
                req = urllib.request.Request(f"{base}/{path}/{ch}.json", headers={"User-Agent": USER_AGENT})
                _st, _h, raw = self._call(req)
                break
            except FeedClientError as e:
                err = e
        else:
            raise err
        sig = None
        with contextlib.suppress(FeedClientError):
            sig = self._call(urllib.request.Request(f"{base}/{path}/{ch}.json.sig",
                                                    headers={"User-Agent": USER_AGENT}))[2].decode().strip()
        return {"channel": ch, "pointer": json.loads(raw), "raw": raw, "pointer_sig": sig}

    def check(self, channel: Optional[str] = None) -> dict:
        ch = channel or self.meta().get("channel") or "stable"
        if ch not in proto.CHANNELS:
            raise FeedClientError(f"unknown channel {ch}")
        url = self._url(f"v1/channels/{ch}.json")
        _st, headers, raw = self._call(self._signed("GET", url))
        sig = None
        for k, v in headers.items():
            if k.lower() == proto.HDR_POINTER_SIG.lower():
                sig = v
        return {"channel": ch, "pointer": json.loads(raw), "raw": raw, "pointer_sig": sig}

    @staticmethod
    def _save(r, part: Path) -> str:
        """Response R -> PART one block at a time (a package can be larger than
        the memory). Returns its sha256. A body shorter than announced is an
        error: read(n) does not raise for it."""
        def room(need: int) -> None:
            free = shutil.disk_usage(part.parent).free
            if free < need + MIN_FREE_BYTES:
                raise OSError(errno.ENOSPC, f"not enough free disk space in {part.parent}: the download "
                              f"needs {(need + MIN_FREE_BYTES) / 1e9:.1f} GB and {free / 1e9:.1f} GB is free")
        size = str(r.headers.get("Content-Length") or "")
        h, n = hashlib.sha256(), 0
        room(int(size) if size.isdigit() else 0)
        part.unlink(missing_ok=True)
        with open(part, "xb") as f:
            while chunk := r.read(1 << 20):
                room(len(chunk))
                f.write(chunk)
                h.update(chunk)
                n += len(chunk)
        if size.isdigit() and n != int(size):
            raise FeedClientError(f"the download stopped early: {n} of {size} bytes")
        return h.hexdigest()

    def download(self, url: str, dest: os.PathLike) -> Path:
        """URL -> DEST; ``last_sha256`` is then the hash of what was written."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        full = self._url(url)
        self.last_sha256 = None
        tmp = dest.with_name(dest.name + ".part")
        try:
            _st, _h, digest = self._call(self._signed("GET", full), lambda r: self._save(r, tmp))
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        self.last_sha256 = digest
        try:  # the detached signature, when the publisher has one
            _st, _h, sig = self._call(self._signed("GET", full + ".sig"))
            dest.with_name(dest.name + ".sig").write_bytes(sig)
        except FeedClientError:
            pass
        return dest

    def report(self, version: str, health: str, update_result: Optional[str] = None) -> bool:
        """Send version/health ONLY when share_usage_stats is on. Returns
        whether a report was sent. Off => returns False before ANY I/O."""
        if not share_usage_stats_enabled():
            return False
        body = json.dumps({"shared": True, "version": version, "health": health,
                           "update_result": update_result}).encode()
        self._call(self._signed("POST", self._url("v1/report"), body))
        return True


def verify_pointer(raw: bytes, sig_b64: Optional[str], pubkey_path: os.PathLike) -> bool:
    """Check a channel pointer's signature against the pinned publisher key.
    Accepts a raw-base64 or PEM ed25519 public key file; the signed message is
    sha256(raw) (digest bytes, or its hex — whichever the builder used)."""
    if not sig_b64:
        return False
    try:
        text = Path(pubkey_path).read_bytes()
    except OSError:
        return False
    try:
        if b"BEGIN" in text:
            from cryptography.hazmat.primitives import serialization  # noqa: WPS433

            k = serialization.load_pem_public_key(text)
            pub = proto.b64e(k.public_bytes(serialization.Encoding.Raw,
                                            serialization.PublicFormat.Raw))
        else:
            pub = text.decode().strip()
    except Exception:  # noqa: BLE001
        return False
    d = hashlib.sha256(raw).digest()
    return proto.verify(pub, d, sig_b64) or proto.verify(pub, d.hex().encode(), sig_b64)


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="neo_feed_client")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("redeem")
    r.add_argument("--feed", required=True)
    r.add_argument("--invite", default="")
    r.add_argument("--email", default="")
    c = sub.add_parser("check")
    c.add_argument("--channel")
    sub.add_parser("status")
    a = ap.parse_args(argv)
    cl = FeedClient()
    try:
        if a.cmd == "redeem":
            print(json.dumps(cl.redeem(a.feed, a.invite, email=a.email)))
        elif a.cmd == "check":
            out = cl.check(a.channel)
            print(json.dumps({"channel": out["channel"], "pointer": out["pointer"],
                              "signed": bool(out["pointer_sig"])}))
        else:
            print(json.dumps(cl.status()))
    except FeedClientError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
