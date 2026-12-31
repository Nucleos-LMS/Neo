"""Emit the one-line installer (``install.sh``) with its trust root embedded.

A fresh box runs::

    curl --proto '=https' --tlsv1.2 -fsSL https://<feed-host>/install.sh | sudo bash

and nothing else: no ``.sig``, no ``publisher.pub``, no version is copied by
hand. That only works if the script itself carries the two things a box would
otherwise have to be told — the publisher's public key and the feed address —
so the release job writes them INTO the script at publish time, from the
publisher's own keystore and config. Nothing here is org-specific; the
template (``neo/install/bootstrap.sh.in``) has placeholders only.

Outputs, in the feed directory (served by ``/install.sh`` etc.):

    install.sh             the rendered script (deterministic: same key + feed
                           => byte-identical file, so its sha256 is stable)
    install.sh.sig         ed25519 over the raw sha256 digest (same format as
                           artifact .sig files)
    install.sh.sha256      "<hex>  install.sh" (sha256sum -c compatible)
    install.sh.meta.json   {sha256, fingerprint, feed_url, emitted_at} for
                           Settings > Releases (NOT served publicly)

Two feed modes, fixed inside the signed script:

    invite  install.sh: the box redeems an invite, enrolls, and fetches the
            pointer + artifact with signed requests. Unchanged.
    open    install-open.sh (+ .sig/.sha256/.meta.json): no invite and no
            enrollment. The box fetches the public pointer + artifact under
            <feed>/v1/open/ and verifies both against the embedded key, the
            same check the invite path makes. Served only while the publisher
            has ``feed_open_channel`` on.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from neo.release import signing

TEMPLATE = Path(__file__).resolve().parents[1] / "install" / "bootstrap.sh.in"
FEED_API_PATH = "/api/neo/feed"
# No quotes, spaces, '$' or backticks can survive this, so the value is safe
# inside the template's single-quoted string.
FEED_URL_RE = re.compile(
    r"^https://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~-]+)*$")
HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?$")
NAMES = ("install.sh", "install.sh.sig", "install.sh.sha256")
META = "install.sh.meta.json"
MODES = ("invite", "open")
SCRIPT_NAMES = {"invite": "install.sh", "open": "install-open.sh"}
OPEN_NAMES = ("install-open.sh", "install-open.sh.sig", "install-open.sh.sha256")


def script_name(mode: str = "invite") -> str:
    if mode not in MODES:
        raise BootstrapError(f"unknown feed mode: {mode!r}")
    return SCRIPT_NAMES[mode]


class BootstrapError(ValueError):
    pass


def feed_url_for_host(host: str) -> str:
    host = (host or "").strip().lower()
    if host.startswith("http://"):
        raise BootstrapError("the feed host must be served over HTTPS")
    host = host.removeprefix("https://").rstrip("/")
    if not HOST_RE.match(host):
        raise BootstrapError(f"not a hostname: {host!r}")
    return f"https://{host}{FEED_API_PATH}"


def check_feed_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not url.startswith("https://"):
        raise BootstrapError("refusing a non-HTTPS feed URL; installs must verify TLS")
    if not FEED_URL_RE.match(url):
        raise BootstrapError(f"malformed feed URL: {url!r}")
    return url


def render(feed_url: str, pub_pem: bytes, mode: str = "invite") -> str:
    """The script text. Pure: no clock, no randomness."""
    script_name(mode)  # invite | open, or refuse
    feed_url = check_feed_url(feed_url)
    signing.load_public_key_bytes(pub_pem)  # ed25519 or refuse
    pem = pub_pem.decode("ascii").strip()
    if "NEO_PUBLISHER_PEM_END" in pem or "'" in pem:
        raise BootstrapError("public key PEM contains an unexpected marker")
    host = feed_url.removeprefix("https://").split("/", 1)[0]
    text = TEMPLATE.read_text()
    for k, v in (("@@NEO_PUBLISHER_PEM@@", pem), ("@@NEO_FEED_URL@@", feed_url),
                 ("@@NEO_FEED_HOST@@", host), ("@@NEO_FEED_MODE@@", mode),
                 ("@@NEO_KEY_FINGERPRINT@@", signing.fingerprint(pub_pem))):
        text = text.replace(k, v)
    if "@@NEO_" in text:
        raise BootstrapError("template has an unfilled placeholder")
    return text


def _atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def emit(feed_dir: os.PathLike, *, feed_url: str, key: Any, mode: str = "invite") -> dict:
    """Render + sign + checksum into ``feed_dir``. ``key`` is the publisher's
    Ed25519PrivateKey (the same one that signs artifacts and pointers).
    ``mode="open"`` writes install-open.sh and its siblings instead."""
    name = script_name(mode)
    out = Path(feed_dir)
    out.mkdir(parents=True, exist_ok=True)
    pub_pem = signing.public_pem(key.public_key())
    text = render(feed_url, pub_pem, mode).encode("utf-8")
    sha = signing.sha256_bytes(text)
    sig = signing.sign_digest(key, sha)
    fp = signing.fingerprint(pub_pem)
    # Signature and checksum land before the script, so a reader never sees a
    # new script next to an old .sig.
    _atomic_write(out / f"{name}.sig", (sig + "\n").encode())
    _atomic_write(out / f"{name}.sha256", f"{sha}  {name}\n".encode())
    _atomic_write(out / name, text, 0o644)
    meta = {"sha256": sha, "fingerprint": fp, "feed_url": check_feed_url(feed_url),
            "emitted_at": int(time.time()), "mode": mode}
    _atomic_write(out / f"{name}.meta.json",
                  (json.dumps(meta, indent=1, sort_keys=True) + "\n").encode())
    return {"ok": True, **meta, "path": str(out / name)}


def status(feed_dir: os.PathLike) -> dict:
    """What Settings > Releases shows. Re-hashes the live file, so a hand-edited
    install.sh shows up as a mismatch rather than a reassuring checksum."""
    d = Path(feed_dir)
    script = d / "install.sh"
    if not script.is_file():
        return {"present": False}
    try:
        meta = json.loads((d / META).read_text())
    except (OSError, ValueError):
        meta = {}
    live = signing.sha256_file(script)
    try:
        published = (d / "install.sh.sha256").read_text().split()[0]
    except (OSError, IndexError):
        published = None
    return {"present": True, "sha256": live, "fingerprint": meta.get("fingerprint"),
            "feed_url": meta.get("feed_url"), "emitted_at": meta.get("emitted_at"),
            "consistent": bool(published == live and meta.get("sha256") == live)}
