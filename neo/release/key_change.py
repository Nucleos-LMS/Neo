"""May this release follow the last one, as far as the apps' update keys go?

An installed desktop app takes an update only when its list is signed by a key
the app already holds (desktop/update_pubkey.pem and the spare). A release whose
apps hold other keys can therefore strand every app installed from the release
before it, and only a hand install brings them back. So before a channel moves,
and before the release job builds anything, the new keys are compared with the
ones in the last release:

* no key pinned before: nothing to compare, the release goes on;
* no key in common, or no key at all any more: refused, whatever is set;
* a key added, dropped or replaced: refused unless NEO_DESKTOP_UPDATE_KEY_CHANGE
  names exactly that change. The refusal prints the value to set;
* the list must be signed by a key the last release's apps hold.

"The last release" is read from the packages on the feed, not from a note about
them. When it cannot be read the answer is no, never a guess.

Like desktop_publish, this stops mistakes. It does not stop an intruder on this
server, who could skip it; the check inside the apps does.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

from neo.release import desktop_manifest as dm
from neo.release import desktop_publish as dp
from neo.release import signing

ENV = "NEO_DESKTOP_UPDATE_KEY_CHANGE"
_LIST = "neo/web/static/desktop/" + dp.MANIFEST
_OLD_LIST = "vulcan/static/desktop/" + dp.MANIFEST  # where releases before the rename keep it
_WANTED = ("MANIFEST.json", _LIST, _LIST + ".sig", _OLD_LIST, _OLD_LIST + ".sig")
_MAX = 64 << 20
_BY_HAND = "Those apps would refuse this release and every one after it, until each is installed again by hand"


class KeyChangeError(Exception):
    """This release must not follow the last one. Plain words, for a person."""


class _Unreadable(Exception):
    pass


def _members(path: Path, top: str) -> dict[str, bytes]:
    """The few files of a package this needs; the last copy wins, as on unpacking."""
    found: dict[str, bytes] = {}
    names = {f"{top}/{n}": n for n in _WANTED}
    proc = None
    if path.name.endswith(".zst") and not shutil.which("zstd"):
        raise _Unreadable("the program zstd, which opens it, is not installed here")
    try:
        if path.name.endswith(".zst"):
            proc = subprocess.Popen(["zstd", "-dc", "-q", str(path)], stdout=subprocess.PIPE)
            tar = tarfile.open(fileobj=proc.stdout, mode="r|")
        else:
            tar = tarfile.open(path, mode="r|gz")
        with tar:
            for m in tar:
                if n := names.get(m.name):
                    if not m.isreg() or m.size > _MAX:
                        raise _Unreadable(f"{n} in {path.name} is not a plain file")
                    found[n] = tar.extractfile(m).read()
            while proc and proc.stdout.read(1 << 20):
                pass
        if proc and proc.wait(timeout=60):
            raise _Unreadable(f"{path.name} does not unpack")
    except (OSError, EOFError, ValueError, tarfile.TarError, subprocess.SubprocessError) as e:
        raise _Unreadable(f"{path.name} does not unpack ({type(e).__name__})") from None
    finally:
        if proc:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait()
    return found


def app_list(package: Path, version: str) -> tuple[bytes, str, list[str]] | None:
    """(update list, its signature, the keys it names) of the desktop apps in a
    package; None when it has no apps."""
    got = _members(package, f"neo-{version}")
    try:
        manifest = json.loads(got["MANIFEST.json"])
        has_apps = bool(manifest.get("desktop"))
    except (KeyError, ValueError, AttributeError):
        raise _Unreadable(f"{package.name} has no readable MANIFEST.json") from None
    at = _LIST if _LIST in got else _OLD_LIST
    if at not in got:
        if has_apps:
            raise _Unreadable(f"{package.name} has desktop apps but no update list")
        return None
    try:
        listed = json.loads(got[at])
        if not isinstance(listed, dict):
            raise ValueError
        keys = dp._keys(listed)
        if dm.KEYS_FIELD in listed and not keys:
            raise ValueError
        if any(len(base64.b64decode(k, validate=True)) != 32 for k in keys):
            raise ValueError
    except (ValueError, dp.PublishError):
        raise _Unreadable(f"the desktop apps' update list in {package.name} is damaged") from None
    return got[at], got.get(at + ".sig", b"").decode("ascii", "replace"), keys


def _entry(text: str, what: str) -> tuple[str, str]:
    try:
        d = json.loads(text)
        version, sha = d["version"], d["sha256"]
        if re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+_-]*", version) and re.fullmatch(r"[0-9a-f]{64}", sha):
            return version, sha
    except (ValueError, KeyError, TypeError):
        pass
    raise _Unreadable(f"{what} is damaged")


def _published(feed: Path, channel: str) -> list[tuple[str, str]]:
    """(version, sha256) of what the channel held, newest first."""
    ch = Path(feed) / "v1" / "channels"

    def read(name: str) -> str | None:
        try:
            return (ch / name).read_text()
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            raise _Unreadable(f"{name} on the feed cannot be opened ({type(e).__name__})") from None

    pointer, history = read(f"{channel}.json"), read(f"{channel}.history.jsonl")
    past = [_entry(ln, f"{channel}.history.jsonl on the feed")
            for ln in (history or "").splitlines() if ln.strip()]
    if pointer is None:
        if past:
            raise _Unreadable(f"{channel}.json is missing from the feed, yet releases were "
                              "published there")
        return []
    return list(dict.fromkeys([_entry(pointer, f"{channel}.json on the feed"), *reversed(past)]))


def last_keys(feed: Path, channel: str) -> tuple[str, list[str]] | None:
    """(version, update keys) of the newest release on ``channel`` that has
    desktop apps; None when there never was one."""
    try:
        for version, sha in _published(feed, channel):
            for ext in (".tar.zst", ".tar.gz"):
                p = Path(feed) / "artifacts" / f"neo-{version}{ext}"
                if p.is_file():
                    break
            else:
                raise _Unreadable(f"the package of {version} is not on the feed")
            try:
                same = signing.sha256_file(p) == sha
            except OSError as e:
                raise _Unreadable(f"{p.name} cannot be opened ({type(e).__name__})") from None
            if not same:
                raise _Unreadable(f"{p.name} is not the file that was published")
            if (apps := app_list(p, version)) is not None:
                return version, apps[2]
    except _Unreadable as e:
        raise KeyChangeError(
            f"the last {channel} release cannot be read, so nobody can tell whether its desktop "
            f"apps would accept this one: {e}. Fix that (a changed or missing file: put the original "
            "back), then try again") from None
    return None


def _named(old: list[str], new: list[str]) -> str:
    return ",".join([f"drop:{dp.fingerprint(k)}" for k in old if k not in new]
                    + [f"add:{dp.fingerprint(k)}" for k in new if k not in old])


def _parts(change: str) -> frozenset[str]:
    return frozenset(change.replace(",", " ").lower().split())


def names(keys: list[str]) -> str:
    return " or ".join(dp.fingerprint(k) for k in keys)


def check(feed: Path, channel: str, new: list[str]) -> list[str] | None:
    """The keys that may sign a release with ``new`` built in, or None when no
    earlier app cares. Raises KeyChangeError. A beta becomes stable unchanged,
    so it must suit the apps of both."""
    signers = None
    changes: list[str] = []
    for ch in dict.fromkeys((channel, "stable")):
        last = last_keys(feed, ch)
        if last is None or not last[1]:
            continue
        version, old = last
        if not set(new) & set(old):
            raise KeyChangeError(
                f"the desktop apps of the last {ch} release ({version}) hold the update key "
                f"{names(old)}, and this release has "
                + (f"only {names(new)}" if new else "no update key")
                + f". {_BY_HAND}. No setting allows that: keep one of the old keys in desktop/")
        signers = [k for k in (new if signers is None else signers) if k in old]
        if (change := _named(old, new)) and change not in changes:
            changes.append(change)
    if signers is None:
        return None
    if not signers:
        raise KeyChangeError("no single update key of this release is held by the apps of both the "
                             f"last beta and the last stable release. {_BY_HAND}")
    allowed = [_parts(c) for c in os.environ.get(ENV, "").split(";")]
    if any(_parts(c) not in allowed for c in changes):
        raise KeyChangeError(
            "this release changes the desktop apps' update keys. If that is meant, set "
            f"{ENV}='{';'.join(changes)}' where the release is started (for a release started from "
            f"the web page: in the web service's settings) and start again; sign the update list with {names(signers)}. "
            "An app that skips this release may need a hand install later. If it is not meant, "
            "put the key files in desktop/ back")
    return signers


def check_package(feed: Path, channel: str, package: Path, version: str) -> None:
    """The release tool's check of a finished package. No apps in it: no check."""
    try:
        apps = app_list(package, version)
    except _Unreadable as e:
        raise KeyChangeError(f"this release cannot be read: {e}") from None
    if apps is None:
        return
    raw, sig, new = apps
    signers = check(feed, channel, new)
    if signers is not None and dp._signer(raw, sig, signers) is None:
        raise KeyChangeError("the desktop apps' update list must be signed with a key the last "
                             f"release's apps hold: {names(signers)}")
