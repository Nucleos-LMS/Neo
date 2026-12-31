"""Sign and zip the packaged macOS Neo.app on the server.

WHY. The desktop app is packaged on Linux. @electron/packager rewrites
Info.plist and renames the executable, which breaks the signature Electron's
own binaries came with, and Apple Silicon refuses to launch native code that
carries no valid signature. A copy downloaded by a BROWSER is also
quarantined, so an unsigned or broken-signature app is reported as "damaged"
and the only way past that is Terminal. install.sh / the self-updater dodge it
by re-signing on the Mac (``codesign --sign -``); a plain download cannot.

So the server signs. ``rcodesign`` (indygreg/apple-platform-rs, a static Rust
binary, installed to the service user's ~/bin/rcodesign) produces a real Apple code
signature from Linux:

  * mode "adhoc" (the DEFAULT, what ships until Apple approves the developer
    account): an ad-hoc signature. The app is validly signed and launches
    once the person clicks "Open Anyway" in System Settings (the Gatekeeper
    steps the download pane shows).
  * mode "developer-id": a Developer ID signature from a .p12, with the
    hardened runtime on every nested Mach-O (rcodesign --for-notarization)
    and desktop/entitlements.mac.plist on the main executable and every
    helper app. Turned on by config only:
        NEO_DESKTOP_SIGN=developer-id
        NEO_DESKTOP_P12_FILE=/path/cert.p12
        NEO_DESKTOP_P12_PASSWORD_FILE=/path/password.txt
    and, to notarize + staple (then the Gatekeeper steps disappear):
        NEO_DESKTOP_NOTARIZE=1
        NEO_DESKTOP_NOTARY_API_KEY=/path/app-store-connect-key.json
          (the JSON from `rcodesign encode-app-store-connect-api-key`)
  * mode "off": no signing and NO .zip (a download that macOS would call
    damaged is worse than no download; the pane then falls back to the
    install command).

Nothing here prints a password, a key, or the contents of a key file; only
paths of the APP being signed appear in logs.

The zip is "ditto-style": symlinks are stored AS symlinks and unix modes are
kept. Electron's frameworks are full of ``Versions/Current`` symlinks, and a
zip that follows them doubles the size and breaks the bundle's seal. Bundle
signatures live in files (``_CodeSignature/``, the Mach-O itself), not in
extended attributes, so no AppleDouble entries are needed.

CLI (tools/publish_desktop.sh calls it)::

    python3 -m neo.release.desktop_sign sign APP.app
    python3 -m neo.release.desktop_sign zip APP.app OUT.zip
    python3 -m neo.release.desktop_sign status   # JSON: mode, notarize, rcodesign found
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEFAULT_RCODESIGN = Path.home() / "bin" / "rcodesign"  # the running user's ~/bin
ENTITLEMENTS = REPO / "desktop" / "entitlements.mac.plist"
MODES = ("adhoc", "developer-id", "off")


class SignError(Exception):
    """Signing could not be done the way the config asks; the build refuses."""


# ---------------------------------------------------------------- config

def mode(env: dict | None = None) -> str:
    e = os.environ if env is None else env
    m = (e.get("NEO_DESKTOP_SIGN") or "adhoc").strip().lower()
    if m not in MODES:
        raise SignError(f"NEO_DESKTOP_SIGN={m!r}: expected one of {', '.join(MODES)}")
    return m


def notarize_enabled(env: dict | None = None) -> bool:
    e = os.environ if env is None else env
    return (e.get("NEO_DESKTOP_NOTARIZE") or "").strip().lower() in ("1", "true", "yes", "on")


def rcodesign_path(env: dict | None = None) -> str | None:
    e = os.environ if env is None else env
    cand = (e.get("NEO_RCODESIGN") or "").strip()
    for c in ([cand] if cand else []) + [str(DEFAULT_RCODESIGN)]:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return shutil.which("rcodesign")


def _require_file(env: dict, var: str) -> str:
    p = (env.get(var) or "").strip()
    if not p or not os.path.isfile(p):
        raise SignError(f"{var} must name an existing file for this signing mode")
    return p


def plan(env: dict | None = None) -> dict:
    """What a build with this config does. Raises SignError on a config that
    cannot work (developer-id without a cert, notarize without a Developer ID)."""
    e = dict(os.environ if env is None else env)
    m = mode(e)
    notarize = notarize_enabled(e)
    out = {"mode": m, "notarize": False, "rcodesign": None}
    if m == "off":
        if notarize:
            raise SignError("NEO_DESKTOP_NOTARIZE needs NEO_DESKTOP_SIGN=developer-id")
        return out
    tool = rcodesign_path(e)
    if not tool:
        raise SignError("rcodesign not found (NEO_RCODESIGN, ~/bin/rcodesign, PATH); "
                        "set NEO_DESKTOP_SIGN=off to build an unsigned app on purpose")
    out["rcodesign"] = tool
    if m == "developer-id":
        _require_file(e, "NEO_DESKTOP_P12_FILE")
        _require_file(e, "NEO_DESKTOP_P12_PASSWORD_FILE")
    if notarize:
        if m != "developer-id":
            raise SignError("NEO_DESKTOP_NOTARIZE needs NEO_DESKTOP_SIGN=developer-id "
                            "(Apple does not notarize ad-hoc signatures)")
        _require_file(e, "NEO_DESKTOP_NOTARY_API_KEY")
        out["notarize"] = True
    return out


# ---------------------------------------------------------------- argv

# ---------------------------------------------------------------- the DR
#
# WHY THIS EXISTS. macOS privacy grants (TCC:
# Accessibility, Screen Recording, Full Disk Access, Automation) are stored
# against the app's DESIGNATED REQUIREMENT. An ad-hoc signature carries none,
# so macOS synthesises one from the cdhash: "this exact build". Every Neo
# update is a new build, so every grant went stale on every update while the
# switch in System Settings still showed ON (both of Avery's Macs
# reported Accessibility + Screen Recording "not granted" with the toggles on).
# Since 0.8.3 the desktop app follows every promotion, so that was most days.
#
# The fix: sign ad-hoc WITH an explicit designated requirement naming the
# bundle id, ``identifier "com.neo.desktop"``. Every build of the app
# satisfies it, so a grant made once survives updates. (Developer ID mode gets
# the proper certificate-anchored requirement from rcodesign itself; that is
# still the durable fix, because an identifier-only requirement is satisfied by
# ANY ad-hoc app claiming the same bundle id.)

def identifier_requirement(identifier: str) -> bytes:
    """Compiled code requirement ``identifier "<identifier>"`` (the bytes
    ``csreq -r '=identifier "<id>"' -b`` writes): a Requirement blob, magic
    0xfade0c00, expression form, one opIdent with a 4-byte-padded string."""
    ident = (identifier or "").strip()
    if not ident or any(c.isspace() or c == '"' for c in ident):
        raise SignError(f"bad bundle identifier for the designated requirement: {identifier!r}")
    raw = ident.encode("utf-8")
    data = struct.pack(">I", len(raw)) + raw + b"\0" * ((-len(raw)) % 4)
    body = struct.pack(">I", 1) + struct.pack(">I", 2) + data   # kind=expr, opIdent
    return struct.pack(">II", 0xFADE0C00, 8 + len(body)) + body


def bundle_ids(app: Path) -> tuple[str, str]:
    """(CFBundleExecutable, CFBundleIdentifier) of a .app, or SignError."""
    try:
        with open(Path(app) / "Contents" / "Info.plist", "rb") as fh:
            info = plistlib.load(fh)
    except Exception as exc:  # noqa: BLE001 - any unreadable plist refuses the build
        raise SignError(f"{Path(app).name}: Info.plist unreadable ({exc})") from exc
    exe, ident = info.get("CFBundleExecutable"), info.get("CFBundleIdentifier")
    if not exe or not ident:
        raise SignError(f"{Path(app).name}: Info.plist has no CFBundleExecutable/CFBundleIdentifier")
    return str(exe), str(ident)


def sign_argv(app: Path, env: dict | None = None,
              requirement: tuple[str, str] | None = None) -> list[str]:
    """The rcodesign command for this config (no secrets in argv: the p12
    password travels as a FILE path). ``requirement`` = (bundle-relative
    main executable, path of the compiled DR) applies the stable designated
    requirement to the main executable in ad-hoc mode."""
    e = dict(os.environ if env is None else env)
    p = plan(e)
    if p["mode"] == "off":
        return []
    argv = [p["rcodesign"], "sign"]
    if p["mode"] == "adhoc" and requirement:
        exe_rel, req_path = requirement
        argv += ["--code-requirements-file", f"{exe_rel}:{req_path}"]
    if p["mode"] == "developer-id":
        # --for-notarization (rcodesign 0.29): hardened runtime on EVERY
        # Mach-O it signs, nested ones included, plus a Developer ID cert and
        # a secure timestamp are required. A bare `--code-signature-flags
        # runtime` reached only the main executable (scoped settings are not
        # copied into nested code), so the Electron Framework, the helpers,
        # crashpad and vendor/cloudflared went to the notary without it and
        # the notary rejects any executable lacking the hardened runtime.
        argv += ["--p12-file", _require_file(e, "NEO_DESKTOP_P12_FILE"),
                 "--p12-password-file", _require_file(e, "NEO_DESKTOP_P12_PASSWORD_FILE"),
                 "--for-notarization",
                 "--code-signature-flags", "runtime"]
        argv += runtime_argv(app)
        argv += entitlements_argv(app)
    argv.append(str(app))
    return argv


_MACHO_MAGICS = {b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe",   # thin, little-endian
                 b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce"}   # thin, big-endian
_FAT_MAGICS = {b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"}


def _is_macho(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
    except OSError:
        return False
    if head[:4] in _MACHO_MAGICS:
        return True
    # 0xcafebabe is also a Java class file; a fat Mach-O's next word is a
    # small architecture count, a class file's is its (large) version.
    return head[:4] in _FAT_MAGICS and len(head) == 8 and 0 < struct.unpack(">I", head[4:])[0] < 32


def nested_machos(app: Path) -> list[str]:
    """Bundle-relative paths of every real (non-symlink) Mach-O file inside
    ``app`` except the main executable, by magic number, at their REAL paths
    (``...framework/Versions/A/...``; rcodesign matches scopes against those,
    a scope on the framework bundle itself did not reach its binaries)."""
    app = Path(app)
    try:
        main_exe = f"Contents/MacOS/{bundle_ids(app)[0]}"
    except SignError:
        main_exe = None
    out = []
    for root, dirs, files in os.walk(app, followlinks=False):
        for f in files:
            full = Path(root) / f
            if full.is_symlink() or not _is_macho(full):
                continue
            rel = full.relative_to(app).as_posix()
            if rel != main_exe:
                out.append(rel)
    return sorted(out)


def runtime_argv(app: Path) -> list[str]:
    """``--code-signature-flags <path>:runtime`` for every nested Mach-O.
    Belt and braces next to --for-notarization: an unscoped flag reaches only
    the main executable, and the notary rejects ANY executable without the
    hardened runtime (Electron Framework, the helpers, chrome_crashpad_handler,
    Squirrel's ShipIt, vendor/cloudflared). Checked against rcodesign 0.29 on
    a real packaged Neo.app: all 16 Mach-O came out flagged RUNTIME."""
    out = []
    for rel in nested_machos(app):
        if ":" in rel:
            raise SignError(f"nested Mach-O path may not contain ':' (rcodesign scope syntax): {rel}")
        out += ["--code-signature-flags", f"{rel}:runtime"]
    return out


def helper_apps(app: Path) -> list[str]:
    """Bundle-relative paths of Electron's helper apps ("<Name> Helper.app",
    "<Name> Helper (GPU|Renderer|Plugin).app") under Contents/Frameworks."""
    fw = Path(app) / "Contents" / "Frameworks"
    if not fw.is_dir():
        return []
    return sorted(f"Contents/Frameworks/{d.name}" for d in fw.iterdir()
                  if d.is_dir() and d.suffix == ".app" and " Helper" in d.name)


def entitlements_argv(app: Path, entitlements: Path | None = None) -> list[str]:
    """Entitlements for a Developer ID (hardened runtime) signature: on the
    main executable (unscoped = the main entity) AND, scoped by path, on every
    helper app, because rcodesign does not copy entitlements into nested
    bundles and the Renderer/GPU/Plugin helpers run V8 too (no allow-jit there
    = a blank or crashing window). Refuses when the plist is missing: under
    the hardened runtime an Electron app without allow-jit will not run."""
    ent = Path(entitlements or ENTITLEMENTS)
    if not ent.is_file():
        raise SignError(f"developer-id signing needs {ent} (Electron will not run "
                        "under the hardened runtime without allow-jit)")
    if ":" in str(ent):
        raise SignError(f"entitlements path may not contain ':' (rcodesign scope syntax): {ent}")
    out = ["--entitlements-xml-file", str(ent)]
    for rel in helper_apps(app):
        if ":" in rel:
            raise SignError(f"helper path may not contain ':': {rel}")
        out += ["--entitlements-xml-file", f"{rel}:{ent}"]
    return out


NOTARY_RUN_TIMEOUT = 3600


def notarize_argv(app: Path, env: dict | None = None) -> list[str]:
    e = dict(os.environ if env is None else env)
    p = plan(e)
    if not p["notarize"]:
        return []
    return [p["rcodesign"], "notary-submit",
            "--api-key-file", _require_file(e, "NEO_DESKTOP_NOTARY_API_KEY"),
            "--max-wait-seconds", str(notary_wait_secs(e)),
            "--staple", str(app)]


def notary_wait_secs(env: dict | None = None) -> int:
    """How long notary-submit waits on Apple. rcodesign's own default is 600s,
    and Apple's queue took 1-3h, so a slow day failed the publish.
    NEO_DESKTOP_NOTARY_WAIT_SECS overrides; clamped under the 3600s run timeout."""
    e = os.environ if env is None else env
    try:
        n = int(str(e.get("NEO_DESKTOP_NOTARY_WAIT_SECS", "") or 3300))
    except ValueError:
        n = 3300
    return max(60, min(n, NOTARY_RUN_TIMEOUT - 60))


# ---------------------------------------------------------------- actions

def _run(argv: list[str], what: str, timeout: int) -> None:
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        tail = (p.stderr or p.stdout or "").strip().splitlines()[-5:]
        raise SignError(f"{what} failed (rc={p.returncode}): " + " | ".join(tail))


def sign_app(app: Path, env: dict | None = None) -> dict:
    """Sign (and, if configured, notarize + staple) one .app bundle in place."""
    app = Path(app)
    if not (app / "Contents" / "Info.plist").is_file():
        raise SignError(f"{app.name}: not an app bundle (no Contents/Info.plist)")
    p = plan(env)
    if p["mode"] == "off":
        return {"app": app.name, "signed": None, "notarized": False}
    if p["mode"] == "adhoc":
        exe, ident = bundle_ids(app)
        with tempfile.TemporaryDirectory(prefix="neo-dr-") as td:
            req = Path(td) / "designated.csreq"
            req.write_bytes(identifier_requirement(ident))
            _run(sign_argv(app, env, (f"Contents/MacOS/{exe}", str(req))),
                 f"rcodesign sign {app.name}", timeout=1200)
    else:
        _run(sign_argv(app, env), f"rcodesign sign {app.name}", timeout=1200)
    if not (app / "Contents" / "_CodeSignature" / "CodeResources").is_file():
        raise SignError(f"{app.name}: rcodesign exited 0 but wrote no _CodeSignature/CodeResources")
    notarized = False
    if p["notarize"]:
        _run(notarize_argv(app, env), f"rcodesign notary-submit {app.name}",
             timeout=NOTARY_RUN_TIMEOUT)
        notarized = True
    return {"app": app.name, "signed": p["mode"], "notarized": notarized}


def zip_app(app: Path, out_zip: Path) -> Path:
    """Zip ``app`` (as its own top-level entry) the way ditto -c -k
    --keepParent would: symlinks stored as links, modes kept, dirs included."""
    app = Path(app)
    out_zip = Path(out_zip)
    if not app.is_dir():
        raise SignError(f"zip: {app} is not a directory")
    tmp = out_zip.with_name(out_zip.name + ".partial")
    tmp.unlink(missing_ok=True)
    parent = app.parent
    # Fixed timestamp: the same bundle zips to the same bytes.
    stamp = (2020, 1, 1, 0, 0, 0)
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for root, dirs, files in os.walk(app, followlinks=False):
            dirs.sort()
            rootp = Path(root)
            entries = []
            for d in list(dirs):
                full = rootp / d
                if full.is_symlink():
                    dirs.remove(d)          # a dir symlink is an entry, not a walk
                    entries.append(full)
                else:
                    rel = full.relative_to(parent).as_posix() + "/"
                    zi = zipfile.ZipInfo(rel, stamp)
                    zi.create_system = 3
                    zi.external_attr = (stat.S_IFDIR | (full.lstat().st_mode & 0o7777)) << 16 | 0x10
                    zf.writestr(zi, b"")
            entries += [rootp / f for f in sorted(files)]
            for full in entries:
                rel = full.relative_to(parent).as_posix()
                st = full.lstat()
                zi = zipfile.ZipInfo(rel, stamp)
                zi.create_system = 3            # unix: external_attr carries the mode
                if stat.S_ISLNK(st.st_mode):
                    zi.external_attr = (stat.S_IFLNK | 0o755) << 16
                    zi.compress_type = zipfile.ZIP_STORED
                    zf.writestr(zi, os.readlink(full))
                else:
                    zi.external_attr = (stat.S_IFREG | (st.st_mode & 0o7777)) << 16
                    zi.compress_type = zipfile.ZIP_DEFLATED
                    with open(full, "rb") as fh, zf.open(zi, "w") as dst:
                        shutil.copyfileobj(fh, dst, 1 << 20)
    os.replace(tmp, out_zip)
    return out_zip


def build_info(*, version: str, signed: str | None, notarized: bool,
               zips: dict[str, str]) -> dict:
    """desktop-build.json: what the download pane reads (through
    /static/desktop/available.json). ``gatekeeper_steps`` is the flag that
    shows the "Open Anyway" instructions; it turns itself off when the build
    is notarized."""
    return {
        "version": version,
        "mac_signature": signed or "none",
        "mac_notarized": bool(notarized),
        "gatekeeper_steps": not notarized,
        "mac_zip": zips,
        "built_at": int(time.time()),
    }


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="neo.release.desktop_sign")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sign")
    s.add_argument("app")
    z = sub.add_parser("zip")
    z.add_argument("app")
    z.add_argument("out")
    sub.add_parser("status")
    i = sub.add_parser("build-info")
    i.add_argument("--version", required=True)
    i.add_argument("--signed", default="")
    i.add_argument("--notarized", action="store_true")
    i.add_argument("--zip", action="append", default=[], help="arch=filename")
    i.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "sign":
            res = sign_app(Path(a.app))
        elif a.cmd == "zip":
            res = {"zip": str(zip_app(Path(a.app), Path(a.out)))}
        elif a.cmd == "status":
            res = plan()
        else:
            zips = dict(kv.split("=", 1) for kv in a.zip)
            info = build_info(version=a.version, signed=a.signed or None,
                              notarized=a.notarized, zips=zips)
            Path(a.out).write_text(json.dumps(info, indent=1, sort_keys=True) + "\n")
            res = info
    except SignError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 3
    print(json.dumps(res))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(REPO))
    raise SystemExit(main())
