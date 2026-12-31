"""Publish a desktop build whose update list was signed somewhere else.

An app that pins update keys (desktop/update_pubkey.pem and the spare,
desktop/update_pubkey_spare.pem) takes an update only when manifest.json is
signed by one of them. The private keys belong on another machine, so:

1. this server builds (tools/publish_desktop.sh --build-only; the automatic
   builds always work that way) and stops;
2. someone signs the build's manifest.json elsewhere, ed25519 over its exact
   bytes, base64: what ``openssl pkeyutl -sign -rawin | base64`` writes;
3. ``publish`` (or ``attach``, then the ordinary update or release job) checks
   that signature here before anything is served.

This check stops mistakes: a wrong key, a changed file, a key change that would
strand the installed apps. It is NOT what stops an intruder on this server, who
could skip it; the app's own check is.

With no key pinned, nothing here asks for anything.

  python3 -m neo.release.desktop_publish check   --build DIR
  python3 -m neo.release.desktop_publish attach  --build DIR --sig FILE
  python3 -m neo.release.desktop_publish publish --build DIR --sig FILE
DIR may be the short name a waiting job shows. Exit 0 fine, 1 refused, 3 still
waiting for a signature.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path

from neo.release import desktop_manifest as dm

MANIFEST = "manifest.json"
SIG = "manifest.json.sig"


class PublishError(Exception):
    """This build must not be published."""


class SignatureNeeded(PublishError):
    """Nothing is wrong with the build; it has not been signed yet."""


def fingerprint(raw_b64: str) -> str:
    return hashlib.sha256(base64.b64decode(raw_b64)).hexdigest()[:16]


def _keys(manifest) -> list[str]:
    v = manifest.get(dm.KEYS_FIELD) if isinstance(manifest, dict) else None
    if v is None:
        return []
    if not isinstance(v, list) or not v or not all(isinstance(k, str) for k in v):
        raise PublishError("the update list's keys are unreadable")
    return v


def _load(d: Path) -> tuple[bytes, dict]:
    try:
        raw = (Path(d) / MANIFEST).read_bytes()
        data = json.loads(raw)
    except (OSError, ValueError) as e:
        raise PublishError(f"no readable {MANIFEST} ({type(e).__name__})") from None
    if not isinstance(data, dict):
        raise PublishError(f"{MANIFEST} is not an object")
    return raw, data


_APP_KEY_RE = re.compile(r"(?:^|/)(?:Contents/Resources|resources)/app/(%s)$"
                         % "|".join(re.escape(n) for n in dm.KEY_FILES))


def _app_keys(path: Path) -> dict[str, str] | None:
    """{key file name: text} inside one app download; None when the file is not
    a readable app (no device can run it either)."""
    found: dict[str, str] = {}

    def add(name: str, body: bytes | None) -> None:
        # Anything but plain text is kept as a key nobody can parse: refused.
        text = "unreadable" if body is None else body.decode("utf-8", "replace")
        if text.strip():
            found[name] = text
    try:
        if path.suffix == ".zip":
            with zipfile.ZipFile(path) as z:
                for i in z.infolist():
                    if m := _APP_KEY_RE.search(i.filename):
                        link = (i.external_attr >> 16) & 0o170000 == 0o120000
                        add(m[1], None if link or i.file_size > 65536 else z.read(i))
        else:
            with tarfile.open(path, "r:gz") as t:
                for i in t:
                    if m := _APP_KEY_RE.search(i.name):
                        add(m[1], t.extractfile(i).read()
                            if i.isreg() and i.size <= 65536 else None)
    except (OSError, EOFError, RuntimeError, NotImplementedError, tarfile.TarError,
            zipfile.BadZipFile, zlib.error):
        return found or None
    return found


def _check_built_in(d: Path, listed: list[str]) -> None:
    """The keys inside every app must be the ones the update list names. The
    list alone is not proof: apps with a key and a list without one would be
    published unsigned, and every device would refuse the next update."""
    seen: set[str] = set()
    for p in sorted(Path(d).iterdir()):
        if not dm.DOWNLOAD_RE.match(p.name) or p.suffix not in (".tgz", ".zip"):
            continue
        digest = dm._pin(p)["sha256"]
        if digest in seen:  # the plain names are copies of the versioned ones
            continue
        seen.add(digest)
        inside = _app_keys(p)
        if inside is None:
            continue
        try:
            keys = [dm.raw_key(n, inside[n]) for n in dm.KEY_FILES if n in inside]
        except dm.KeyFileError as e:
            raise PublishError(f"the update key inside {p.name} is unusable ({e})") from None
        if keys != listed:
            raise PublishError(f"the update keys inside {p.name} are not the ones the update "
                               "list names; build it again")


def _signer(raw: bytes, sig_text: str, keys: list[str]) -> str | None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        sig = base64.b64decode("".join(sig_text.split()), validate=True)
    except ValueError:
        return None
    for k in keys:
        try:
            Ed25519PublicKey.from_public_bytes(base64.b64decode(k, validate=True)).verify(sig, raw)
            return k
        except (InvalidSignature, ValueError):
            continue
    return None


def _check_files(d: Path, manifest: dict) -> None:
    pins = manifest.get("files")
    pins = pins if isinstance(pins, dict) else {}
    present = {p.name for p in Path(d).iterdir() if dm.DOWNLOAD_RE.match(p.name)}
    named = {Path(u).name for u in dm.asset_urls(manifest)}
    for n in sorted(present | named | set(pins)):
        if n not in present:
            raise PublishError(f"{n} is on the signed list but not in the build")
        if n not in pins or dm._pin(Path(d) / n) != pins[n]:
            raise PublishError(f"{n} is not the file the signed list describes")


_VERSION_RE = re.compile(r"^(?:Neo|Echo)-(?:Setup-)?(\d+(?:\.\d+)+)")


def _has_signature(served: Path) -> bool:
    try:
        text = (Path(served) / SIG).read_text()
        return len(base64.b64decode("".join(text.split()), validate=True)) == 64
    except (OSError, ValueError):
        return False


def _keys_in_apps(served: Path) -> tuple[bool, list[str]]:
    """(a key is built in, the usable ones) for the newest apps in a served
    folder that can be opened. A name without a version may be a leftover of any
    age: it counts only when no other can be opened. When the newest cannot be
    opened, a signature beside them says that they had a key."""
    by_version: dict[tuple, list[Path]] = {}
    try:
        for p in sorted(Path(served).iterdir()):
            if dm.DOWNLOAD_RE.match(p.name) and p.suffix in (".tgz", ".zip"):
                m = _VERSION_RE.match(p.name)
                v = (0, *map(int, m[1].split("."))) if m else (-1,)
                by_version.setdefault(v, []).append(p)
    except OSError:
        return False, []
    signed = False
    for v in sorted(by_version, reverse=True):
        for p in by_version[v]:
            try:
                inside = _app_keys(p)
            except Exception:  # noqa: BLE001 - an old download nobody can open
                inside = None
            if inside is None:
                continue
            keys = []
            for n in dm.KEY_FILES:
                try:
                    keys += [dm.raw_key(n, inside[n])] if n in inside else []
                except dm.KeyFileError:
                    pass
            return bool(inside) or signed, keys
        signed = signed or _has_signature(served)
    return signed, []


def held_keys(served: Path) -> tuple[bool, list[str]]:
    """(the apps being served demand a signature, the keys they hold). The
    update list says so; where it is damaged or missing, what is left does."""
    try:
        data = _load(served)[1]
        keys = _keys(data)
        if keys or (data.get("version") and dm.KEYS_FIELD not in data):
            return bool(keys), keys
    except PublishError:
        pass
    had, keys = _keys_in_apps(served)
    try:
        had = had or b'"%s"' % dm.KEYS_FIELD.encode() in (Path(served) / MANIFEST).read_bytes()
    except OSError:
        pass
    return had, keys


def check(build: Path, served: Path | None = None, *, sig_text: str | None = None) -> dict:
    """{"required": False} when no key is involved; {"required": True,
    "signer": ...} when the build is properly signed; raises otherwise."""
    raw, new = _load(build)
    new_keys = _keys(new)
    _check_built_in(build, new_keys)
    had_keys, old_keys = held_keys(served) if served is not None else (False, [])
    if not new_keys and not had_keys:
        return {"required": False}
    if not new_keys:
        raise PublishError("this build pins no update key but the one being served does; "
                           "publishing it would switch signature checks off")
    if sig_text is None:
        try:
            sig_text = (Path(build) / SIG).read_text()
        except FileNotFoundError:
            raise SignatureNeeded("this build needs a signature made with one of its "
                                  "pinned update keys") from None
        except (OSError, ValueError) as e:
            raise PublishError(f"{SIG} cannot be read ({type(e).__name__})") from None
    signer = _signer(raw, sig_text, new_keys)
    if signer is None:
        raise PublishError("the signature matches none of the keys this build pins")
    if had_keys and not old_keys:
        raise PublishError("the apps being served demand a signature, but the keys they hold "
                           "cannot be read here, so nothing shows they would accept this one; "
                           "put the last good manifest.json back, then publish")
    if old_keys and signer not in old_keys:
        raise PublishError("the signature is by a key the installed apps do not already hold, "
                           "so they would refuse this update; sign with one they already hold")
    _check_files(build, new)
    return {"required": True, "signer": fingerprint(signer)}


def _out_root() -> Path:
    from neo.release import job
    return job.out_dir()


def describe(build: Path) -> dict:
    """What a waiting job shows: the build's short name and what to sign."""
    b = Path(build)
    try:
        name = b.resolve().relative_to(_out_root().resolve()).as_posix()
    except ValueError:
        name = b.name
    return {"build": name, "manifest_sha256": hashlib.sha256((b / MANIFEST).read_bytes()).hexdigest()}


def build_dir(build: str | os.PathLike) -> Path:
    p = Path(build)
    if not p.is_absolute():
        p = _out_root() / p
    if not p.is_dir():
        raise PublishError(f"no such build: {build}")
    return p


def attach(build: str | os.PathLike, sig: str | os.PathLike, served: Path | None = None) -> dict:
    """Check the signature in ``sig`` against the build, then keep it there."""
    d = build_dir(build)
    try:
        text = Path(sig).read_text()
    except (OSError, ValueError) as e:
        raise PublishError(f"the signature file cannot be read ({type(e).__name__})") from None
    r = check(d, served, sig_text=text)
    if r["required"]:
        tmp = d / f".{SIG}.{os.getpid()}"
        tmp.write_text("".join(text.split()))
        os.replace(tmp, d / SIG)
    return r


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="desktop_publish")
    p.add_argument("cmd", choices=("check", "attach", "publish"))
    p.add_argument("--build", required=True)
    p.add_argument("--sig")
    a = p.parse_args(argv)
    if a.cmd != "check" and not a.sig:
        p.error(f"{a.cmd} needs --sig FILE")
    from neo.release import desktop_local
    try:
        d = build_dir(a.build)
        if a.cmd == "check":
            r = check(d, desktop_local.served_dir())
        elif a.cmd == "attach":
            r = attach(d, a.sig)
        else:
            attach(d, a.sig, desktop_local.served_dir())
            r = desktop_local.install(d)
    except SignatureNeeded as e:
        print(f"waiting: {e}", file=sys.stderr)
        return 3
    except (PublishError, desktop_local.SyncError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    print(json.dumps(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
