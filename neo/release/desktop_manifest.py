"""The desktop self-update manifest and the files it names.

tools/publish_desktop.sh used to write manifest.json from a heredoc and check
it with an inline script. It lives here so both halves are testable, and so the
one switch that decides whether the pre-0.7.0 "Echo" aliases are published
sits in one place.

LEGACY ECHO ALIASES (``NEO_DESKTOP_LEGACY_ECHO``, default ON):
  The app has been packaged as Neo since 0.7.0. Installs of 0.6.x only know the
  plain ``arm64`` / ``x64`` manifest keys and can only swap in an archive that
  holds Echo.app, so the deployment that shipped 0.6.x publishes Echo-shaped
  archives under those keys and under the Echo-* alias names. An instance that
  never shipped 0.6.x (every new deployment, every public build) has nobody to
  serve them to, and sets ``NEO_DESKTOP_LEGACY_ECHO=0``: then no Echo-* file is
  built or copied and the plain keys name the Neo archives. 0.7.0+ updaters
  read the ``neo`` key first (desktop/updater.js assetUrlFor), so they behave
  the same in both modes.

CLI (used by publish_desktop.sh):
  python3 -m neo.release.desktop_manifest legacy
      prints 1 or 0 from the environment
  python3 -m neo.release.desktop_manifest names --version V [--legacy 0|1]
      prints the archive prefixes to package / copy / prune, one per line
  python3 -m neo.release.desktop_manifest write --version V --out DIR [--legacy 0|1]
      writes DIR/manifest.json, then verifies every asset it names exists
  python3 -m neo.release.desktop_manifest verify --out DIR
  python3 -m neo.release.desktop_manifest keys --desk DIR
      prints how many update keys DIR pins; refuses a file that is not a key
  python3 -m neo.release.desktop_manifest add-keys --desk DIR --out DIR
      records those keys, and a pin for every download, in the manifest.
      Does nothing at all when no key is pinned.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import sys
from pathlib import Path

ENV = "NEO_DESKTOP_LEGACY_ECHO"
URL_PREFIX = "/static/desktop/"
_OFF = {"0", "false", "no", "off"}


def legacy_from_env(environ=None) -> bool:
    """True unless NEO_DESKTOP_LEGACY_ECHO is an explicit off value.

    Default ON: the deployment with 0.6.x installs in the field must never lose
    their update path because a variable was unset.
    """
    env = os.environ if environ is None else environ
    raw = (env.get(ENV) or "").strip().lower()
    return raw not in _OFF


def archive_names(legacy: bool) -> list[str]:
    """The archive name prefixes this publish builds, Neo always first."""
    return ["Neo", "Echo"] if legacy else ["Neo"]


def build(version: str, legacy: bool) -> dict:
    """The manifest dict for ``version``.

    Each platform section carries its own version (desktop/updater.js
    versionFor); the top-level one is for apps older than 0.6.4.
    """
    if not version or not isinstance(version, str):
        raise ValueError("a version is required")
    plain = "Echo" if legacy else "Neo"

    def url(name: str, suffix: str) -> str:
        return f"{URL_PREFIX}{name}-{version}-{suffix}.tgz"

    return {
        "version": version,
        "mac": {
            "version": version,
            "arm64": url(plain, "arm64"),
            "x64": url(plain, "x64"),
            "neo": {"arm64": url("Neo", "arm64"), "x64": url("Neo", "x64")},
        },
        "win": {
            "version": version,
            "x64": url(plain, "win-x64"),
            "neo": {"x64": url("Neo", "win-x64")},
        },
    }


def asset_urls(manifest: dict):
    """Every asset URL a platform section names (nested ``neo`` included)."""
    def walk(sect):
        for k, v in (sect or {}).items():
            if k == "version":
                continue
            if isinstance(v, dict):
                yield from walk(v)
            else:
                yield v
    for sect in ("mac", "win"):
        yield from walk(manifest.get(sect))


def missing_assets(manifest: dict, out: Path) -> list[str]:
    out = Path(out)
    return [u for u in asset_urls(manifest) if not (out / Path(u).name).exists()]


def verify(out: Path) -> None:
    """Raise SystemExit naming every manifest asset that is not on disk.

    A manifest that names a file we did not publish is a dead Install button.
    """
    data = json.loads((Path(out) / "manifest.json").read_text())
    missing = missing_assets(data, out)
    if missing:
        raise SystemExit("manifest points at missing assets: " + ", ".join(missing))


def write(version: str, out: Path, legacy: bool) -> Path:
    out = Path(out)
    path = out / "manifest.json"
    path.write_text(json.dumps(build(version, legacy), indent=2) + "\n")
    verify(out)
    return path


# ---------------------------------------------------------------- update keys
# desktop/updater.js reads the same two files. Standard library only: the
# build runs this with the system python.
KEY_FILES = ("update_pubkey.pem", "update_pubkey_spare.pem")
KEYS_FIELD = "update_keys"
_ED25519_PREFIX = bytes.fromhex("302a300506032b6570032100")
_PEM_RE = re.compile(r"-----BEGIN PUBLIC KEY-----\s+([A-Za-z0-9+/=\s]+?)\s*-----END PUBLIC KEY-----")
DOWNLOAD_RE = re.compile(r"^(Neo|Echo)-.+\.(tgz|zip|exe)$")


class KeyFileError(Exception):
    """A pinned key file that the app could never verify anything with."""


def raw_key(name: str, text: str) -> str:
    """The one ed25519 public key (raw, base64) in ``text``."""
    m = _PEM_RE.fullmatch(text.strip())
    try:
        der = base64.b64decode("".join(m[1].split()), validate=True) if m else b""
    except (binascii.Error, ValueError):
        der = b""
    if len(der) != 44 or not der.startswith(_ED25519_PREFIX):
        raise KeyFileError(f"{name} is not one ed25519 public key")
    return base64.b64encode(der[12:]).decode()


def pinned_keys(desk: Path) -> list[str]:
    """The raw public keys (base64) pinned in ``desk``, current one first.

    A missing or blank file pins nothing. Anything else must be exactly one
    ed25519 public key: an app built with a broken file would refuse every
    later update. The file's text is never quoted, in case it is a private key.
    """
    keys: list[str] = []
    for name in KEY_FILES:
        p = Path(desk) / name
        if p.is_symlink():
            raise KeyFileError(f"{name} is a link; it must be the key file itself")
        try:
            text = p.read_text().strip()
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            raise KeyFileError(f"{name} cannot be read ({type(e).__name__})") from None
        if not text:
            continue
        raw = raw_key(name, text)
        if raw in keys:
            raise KeyFileError(f"{name} repeats the other key; the spare must be a different one")
        keys.append(raw)
    return keys


def _pin(path: Path) -> dict:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return {"sha256": h.hexdigest(), "size": path.stat().st_size}


def pin_files(out: Path) -> int:
    """Pin sha256 + size of every archive the manifest names."""
    path = Path(out) / "manifest.json"
    data = json.loads(path.read_text())
    names = [Path(u).name for u in asset_urls(data)]
    data["files"] = {n: _pin(Path(out) / n) for n in names}
    path.write_text(json.dumps(data, indent=2) + "\n")
    return len(data["files"])


def add_keys(desk: Path, out: Path) -> int:
    """Record the pinned keys in the manifest, and pin the first-install
    downloads too, so one signature covers every file. No key: no change."""
    keys = pinned_keys(desk)
    if not keys:
        return 0
    path = Path(out) / "manifest.json"
    data = json.loads(path.read_text())
    files = data.setdefault("files", {})
    for p in sorted(Path(out).iterdir()):
        if p.is_file() and DOWNLOAD_RE.match(p.name) and p.name not in files:
            files[p.name] = _pin(p)
    data[KEYS_FIELD] = keys
    path.write_text(json.dumps(data, indent=2) + "\n")
    return len(keys)


def _legacy_arg(value):
    if value is None:
        return legacy_from_env()
    return str(value).strip().lower() not in _OFF


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="desktop_manifest")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("legacy")
    n = sub.add_parser("names")
    n.add_argument("--legacy")
    w = sub.add_parser("write")
    w.add_argument("--version", required=True)
    w.add_argument("--out", required=True)
    w.add_argument("--legacy")
    v = sub.add_parser("verify")
    v.add_argument("--out", required=True)
    k = sub.add_parser("keys")
    k.add_argument("--desk", required=True)
    ak = sub.add_parser("add-keys")
    ak.add_argument("--desk", required=True)
    ak.add_argument("--out", required=True)
    a = p.parse_args(argv)
    if a.cmd == "legacy":
        print(1 if legacy_from_env() else 0)
    elif a.cmd == "names":
        print("\n".join(archive_names(_legacy_arg(a.legacy))))
    elif a.cmd == "write":
        write(a.version, Path(a.out), _legacy_arg(a.legacy))
        print("manifest assets verified")
    elif a.cmd == "verify":
        verify(Path(a.out))
        print("manifest assets verified")
    elif a.cmd in ("keys", "add-keys"):
        try:
            print(len(pinned_keys(Path(a.desk))) if a.cmd == "keys"
                  else add_keys(Path(a.desk), Path(a.out)))
        except KeyFileError as e:
            print(f"desktop_manifest: {e}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
