"""neo.release.desktop_sign: server-side signing config + the ditto-style zip
for the macOS browser download."""
from __future__ import annotations

import os
import stat
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.release import desktop_sign as ds  # noqa: E402


@pytest.fixture()
def tool(tmp_path):
    t = tmp_path / "rcodesign"
    t.write_text("#!/bin/sh\nexit 0\n")
    t.chmod(0o755)
    return str(t)


def test_default_is_adhoc_and_off_needs_no_tool(tool):
    p = ds.plan({"NEO_RCODESIGN": tool})
    assert p == {"mode": "adhoc", "notarize": False, "rcodesign": tool}
    assert ds.plan({"NEO_DESKTOP_SIGN": "off", "NEO_RCODESIGN": "/nope",
                    "PATH": ""})["mode"] == "off"
    with pytest.raises(ds.SignError, match="expected one of"):
        ds.plan({"NEO_DESKTOP_SIGN": "yolo"})


def test_missing_rcodesign_refuses_unless_off(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "DEFAULT_RCODESIGN", tmp_path / "absent")
    with pytest.raises(ds.SignError, match="rcodesign not found"):
        ds.plan({"NEO_RCODESIGN": "", "PATH": str(tmp_path)})


def test_adhoc_argv_carries_no_identity(tool, tmp_path):
    argv = ds.sign_argv(tmp_path / "Neo.app", {"NEO_RCODESIGN": tool})
    assert argv == [tool, "sign", str(tmp_path / "Neo.app")]


def test_developer_id_is_a_config_switch(tool, tmp_path):
    p12, pw, key = (tmp_path / "c.p12", tmp_path / "pw.txt", tmp_path / "key.json")
    for f in (p12, pw, key):
        f.write_text("not a real secret")
    env = {"NEO_RCODESIGN": tool, "NEO_DESKTOP_SIGN": "developer-id"}
    with pytest.raises(ds.SignError, match="NEO_DESKTOP_P12_FILE"):
        ds.plan(env)                      # no cert yet: refuse, never fall back silently
    env.update(NEO_DESKTOP_P12_FILE=str(p12), NEO_DESKTOP_P12_PASSWORD_FILE=str(pw))
    argv = ds.sign_argv(tmp_path / "Neo.app", env)
    assert argv[argv.index("--p12-file") + 1] == str(p12)
    assert argv[argv.index("--p12-password-file") + 1] == str(pw)
    assert "runtime" in argv
    assert "not a real secret" not in " ".join(argv)   # paths only, never contents
    assert ds.notarize_argv(tmp_path / "Neo.app", env) == []
    env["NEO_DESKTOP_NOTARIZE"] = "1"
    with pytest.raises(ds.SignError, match="NEO_DESKTOP_NOTARY_API_KEY"):
        ds.plan(env)
    env["NEO_DESKTOP_NOTARY_API_KEY"] = str(key)
    n = ds.notarize_argv(tmp_path / "Neo.app", env)
    assert n[1] == "notary-submit" and "--staple" in n
    assert n[n.index("--max-wait-seconds") + 1] == "3300"
    assert ds.plan(env)["notarize"] is True


def test_notarize_needs_developer_id(tool):
    with pytest.raises(ds.SignError, match="developer-id"):
        ds.plan({"NEO_RCODESIGN": tool, "NEO_DESKTOP_NOTARIZE": "1"})


def test_build_info_gatekeeper_flag_follows_notarization():
    a = ds.build_info(version="0.7.1", signed="adhoc", notarized=False,
                      zips={"arm64": "Neo-mac-AppleSilicon.zip"})
    assert a["gatekeeper_steps"] is True and a["mac_signature"] == "adhoc"
    b = ds.build_info(version="0.7.1", signed="developer-id", notarized=True, zips={})
    assert b["gatekeeper_steps"] is False and b["mac_notarized"] is True


def test_zip_keeps_symlinks_and_modes(tmp_path):
    app = tmp_path / "Neo.app"
    fw = app / "Contents" / "Frameworks" / "Electron Framework.framework"
    (fw / "Versions" / "A").mkdir(parents=True)
    (fw / "Versions" / "A" / "Electron Framework").write_bytes(b"\xcf\xfa\xed\xfe" + b"x" * 64)
    os.symlink("A", fw / "Versions" / "Current")
    os.symlink("Versions/Current/Electron Framework", fw / "Electron Framework")
    exe = app / "Contents" / "MacOS" / "Neo"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    out = ds.zip_app(app, tmp_path / "Neo-mac-AppleSilicon.zip")
    with zipfile.ZipFile(out) as zf:
        info = {i.filename: i for i in zf.infolist()}
        cur = info["Neo.app/Contents/Frameworks/Electron Framework.framework/Versions/Current"]
        assert stat.S_ISLNK(cur.external_attr >> 16)
        assert zf.read(cur) == b"A"
        assert stat.S_ISLNK(info["Neo.app/Contents/Frameworks/Electron Framework.framework/"
                                 "Electron Framework"].external_attr >> 16)
        m = info["Neo.app/Contents/MacOS/Neo"].external_attr >> 16
        assert stat.S_ISREG(m) and m & 0o111
        # the real file is stored once, not followed through the links
        assert sum(1 for n in info if n.endswith("Electron Framework")
                   and not stat.S_ISLNK(info[n].external_attr >> 16)) == 1
    assert not (tmp_path / "Neo-mac-AppleSilicon.zip.partial").exists()
    # deterministic: the same bundle zips to the same bytes
    again = ds.zip_app(app, tmp_path / "again.zip")
    assert again.read_bytes() == out.read_bytes()


def test_unzip_restores_symlinks(tmp_path):
    """What Archive Utility / ditto -x does with our entries, checked with
    Info-ZIP unzip (the same unix external_attr convention)."""
    import shutil
    import subprocess
    if not shutil.which("unzip"):
        pytest.skip("unzip not installed")
    app = tmp_path / "Neo.app"
    (app / "Contents" / "Versions" / "A").mkdir(parents=True)
    (app / "Contents" / "Versions" / "A" / "f").write_text("x")
    os.symlink("A", app / "Contents" / "Versions" / "Current")
    z = ds.zip_app(app, tmp_path / "n.zip")
    dest = tmp_path / "x"
    subprocess.run(["unzip", "-q", str(z), "-d", str(dest)], check=True)
    cur = dest / "Neo.app" / "Contents" / "Versions" / "Current"
    assert cur.is_symlink() and os.readlink(cur) == "A"
    assert (cur / "f").read_text() == "x"


def test_sign_app_refuses_a_non_bundle(tool, tmp_path):
    with pytest.raises(ds.SignError, match="not an app bundle"):
        ds.sign_app(tmp_path, {"NEO_RCODESIGN": tool})


def test_sign_app_requires_a_written_signature(tool, tmp_path):
    """rcodesign exiting 0 without a CodeResources is a failure, not a pass."""
    app = tmp_path / "Neo.app"
    (app / "Contents").mkdir(parents=True)
    _plist(app)
    with pytest.raises(ds.SignError, match="CodeResources"):
        ds.sign_app(app, {"NEO_RCODESIGN": tool})


# --- A stable designated requirement on the ad-hoc signature -----

def _plist(app, ident="com.neo.desktop", exe="Neo"):
    import plistlib
    (app / "Contents").mkdir(parents=True, exist_ok=True)
    with open(app / "Contents" / "Info.plist", "wb") as fh:
        plistlib.dump({"CFBundleExecutable": exe, "CFBundleIdentifier": ident}, fh)


# What `csreq -r '=identifier "com.neo.desktop"' -b` writes; rcodesign 0.29
# parse-code-signing-requirement reads it back as identifier "com.neo.desktop".
_CSREQ_NEO = bytes.fromhex(
    "fade0c00" "00000024" "00000001" "00000002" "0000000f"
    + "com.neo.desktop".encode().hex() + "00")


def test_identifier_requirement_is_the_compiled_csreq():
    assert ds.identifier_requirement("com.neo.desktop") == _CSREQ_NEO
    for bad in ("", "a b", 'x"y'):
        with pytest.raises(ds.SignError):
            ds.identifier_requirement(bad)


def test_adhoc_sign_carries_the_stable_requirement(tmp_path):
    """Without it macOS keys every grant to one build's cdhash, and each
    update voids Accessibility / Screen Recording / Full Disk Access."""
    log = tmp_path / "argv.txt"
    t = tmp_path / "rcodesign"
    t.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > {log}\n'
        'for a in "$@"; do case "$a" in *:*) cp "${a#*:}" ' + f'{tmp_path}/req.bin;; esac; done\n'
        'eval app=\\${$#}; mkdir -p "$app/Contents/_CodeSignature"; '
        'touch "$app/Contents/_CodeSignature/CodeResources"\n')
    t.chmod(0o755)
    app = tmp_path / "Neo.app"
    _plist(app, ident="com.neo.desktop.sample")
    assert ds.sign_app(app, {"NEO_RCODESIGN": str(t)})["signed"] == "adhoc"
    argv = log.read_text().split("\n")
    spec = argv[argv.index("--code-requirements-file") + 1]
    assert spec.startswith("Contents/MacOS/Neo:")
    assert (tmp_path / "req.bin").read_bytes() == ds.identifier_requirement("com.neo.desktop.sample")


def test_adhoc_sign_refuses_without_a_bundle_id(tool, tmp_path):
    app = tmp_path / "Neo.app"
    _plist(app, ident="")
    with pytest.raises(ds.SignError, match="CFBundleIdentifier"):
        ds.sign_app(app, {"NEO_RCODESIGN": tool})


def test_developer_id_keeps_rcodesigns_own_requirement(tool, tmp_path):
    p12, pw = tmp_path / "c.p12", tmp_path / "pw.txt"
    for f in (p12, pw):
        f.write_text("x")
    env = {"NEO_RCODESIGN": tool, "NEO_DESKTOP_SIGN": "developer-id",
           "NEO_DESKTOP_P12_FILE": str(p12), "NEO_DESKTOP_P12_PASSWORD_FILE": str(pw)}
    argv = ds.sign_argv(tmp_path / "Neo.app", env, ("Contents/MacOS/Neo", "/r"))
    assert "--code-requirements-file" not in argv


# --- Notarizable Developer ID signature -------------------------

_THIN = b"\xcf\xfa\xed\xfe" + b"\0" * 60          # 64-bit Mach-O header magic
_FAT = b"\xca\xfe\xba\xbe" + b"\0\0\0\x02" + b"\0" * 56
_JAVA = b"\xca\xfe\xba\xbe" + b"\0\0\0\x34" + b"\0" * 56   # class file, not Mach-O


def _electron_app(tmp_path):
    """A packaged-Electron-shaped bundle: main exe, 4 helpers, a framework
    with a Versions/Current symlink, a dylib, crashpad, a vendored binary."""
    app = tmp_path / "Neo.app"
    _plist(app)
    c = app / "Contents"
    files = {
        "MacOS/Neo": _THIN,
        "Frameworks/Neo Helper.app/Contents/MacOS/Neo Helper": _THIN,
        "Frameworks/Neo Helper (GPU).app/Contents/MacOS/Neo Helper (GPU)": _THIN,
        "Frameworks/Neo Helper (Renderer).app/Contents/MacOS/Neo Helper (Renderer)": _THIN,
        "Frameworks/Neo Helper (Plugin).app/Contents/MacOS/Neo Helper (Plugin)": _THIN,
        "Frameworks/Electron Framework.framework/Versions/A/Electron Framework": _THIN,
        "Frameworks/Electron Framework.framework/Versions/A/Libraries/libffmpeg.dylib": _THIN,
        "Frameworks/Electron Framework.framework/Versions/A/Helpers/chrome_crashpad_handler": _FAT,
        "Resources/app/vendor/cloudflared": _THIN,
        "Resources/app/lib/Thing.class": _JAVA,
        "Resources/app/main.js": b"console.log(1)\n",
    }
    for rel, data in files.items():
        f = c / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
    fw = c / "Frameworks" / "Electron Framework.framework"
    os.symlink("A", fw / "Versions" / "Current")
    os.symlink("Versions/Current/Electron Framework", fw / "Electron Framework")
    return app


def _devid_env(tool, tmp_path):
    p12, pw = tmp_path / "c.p12", tmp_path / "pw.txt"
    for f in (p12, pw):
        f.write_text("x")
    return {"NEO_RCODESIGN": tool, "NEO_DESKTOP_SIGN": "developer-id",
            "NEO_DESKTOP_P12_FILE": str(p12), "NEO_DESKTOP_P12_PASSWORD_FILE": str(pw)}


def _scoped(argv, flag):
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def test_developer_id_hardens_every_nested_macho(tool, tmp_path):
    """An unscoped runtime flag reached only the main executable (rcodesign
    does not copy it into nested code) and the notary rejects every other
    executable. --for-notarization + per-path runtime scopes cover them all."""
    app = _electron_app(tmp_path)
    argv = ds.sign_argv(app, _devid_env(tool, tmp_path))
    assert "--for-notarization" in argv
    flags = _scoped(argv, "--code-signature-flags")
    assert "runtime" in flags                                  # the main entity
    scoped = {f.rsplit(":", 1)[0] for f in flags if ":" in f}
    assert all(f.endswith(":runtime") for f in flags if ":" in f)
    assert scoped == {
        "Contents/Frameworks/Neo Helper.app/Contents/MacOS/Neo Helper",
        "Contents/Frameworks/Neo Helper (GPU).app/Contents/MacOS/Neo Helper (GPU)",
        "Contents/Frameworks/Neo Helper (Renderer).app/Contents/MacOS/Neo Helper (Renderer)",
        "Contents/Frameworks/Neo Helper (Plugin).app/Contents/MacOS/Neo Helper (Plugin)",
        "Contents/Frameworks/Electron Framework.framework/Versions/A/Electron Framework",
        "Contents/Frameworks/Electron Framework.framework/Versions/A/Libraries/libffmpeg.dylib",
        "Contents/Frameworks/Electron Framework.framework/Versions/A/Helpers/chrome_crashpad_handler",
        "Contents/Resources/app/vendor/cloudflared",
    }   # real paths only: no symlink aliases, no main exe, no Java class, no JS
    assert argv[-1] == str(app)


def test_developer_id_entitlements_reach_main_and_every_helper(tool, tmp_path):
    app = _electron_app(tmp_path)
    argv = ds.sign_argv(app, _devid_env(tool, tmp_path))
    ents = _scoped(argv, "--entitlements-xml-file")
    ent = str(ds.ENTITLEMENTS)
    assert ent in ents                                         # main executable
    helpers = sorted(e.rsplit(":", 1)[0] for e in ents if ":" in e)
    assert helpers == [
        "Contents/Frameworks/Neo Helper (GPU).app",
        "Contents/Frameworks/Neo Helper (Plugin).app",
        "Contents/Frameworks/Neo Helper (Renderer).app",
        "Contents/Frameworks/Neo Helper.app",
    ]
    assert all(e.endswith(":" + ent) for e in ents if ":" in e)


def test_developer_id_refuses_without_the_entitlements_plist(tool, tmp_path, monkeypatch):
    """Hardened runtime without allow-jit = an Electron app that will not run."""
    monkeypatch.setattr(ds, "ENTITLEMENTS", tmp_path / "missing.plist")
    with pytest.raises(ds.SignError, match="allow-jit"):
        ds.sign_argv(_electron_app(tmp_path), _devid_env(tool, tmp_path))


def test_adhoc_gets_no_hardened_runtime_or_entitlements(tool, tmp_path):
    argv = ds.sign_argv(_electron_app(tmp_path), {"NEO_RCODESIGN": tool})
    for flag in ("--for-notarization", "--code-signature-flags", "--entitlements-xml-file"):
        assert flag not in argv


def test_entitlements_plist_is_electrons_set():
    import plistlib
    with open(ds.ENTITLEMENTS, "rb") as fh:
        ent = plistlib.load(fh)
    assert ent == {
        "com.apple.security.cs.allow-jit": True,
        "com.apple.security.cs.allow-unsigned-executable-memory": True,
        "com.apple.security.automation.apple-events": True,
    }   # and nothing else: no get-task-allow (the notary refuses it)


def test_notary_wait_defaults_long_and_clamps(tmp_path):
    assert ds.notary_wait_secs({}) == 3300
    assert ds.notary_wait_secs({"NEO_DESKTOP_NOTARY_WAIT_SECS": "900"}) == 900
    assert ds.notary_wait_secs({"NEO_DESKTOP_NOTARY_WAIT_SECS": "99999"}) == ds.NOTARY_RUN_TIMEOUT - 60
    assert ds.notary_wait_secs({"NEO_DESKTOP_NOTARY_WAIT_SECS": "junk"}) == 3300
    assert ds.notary_wait_secs({"NEO_DESKTOP_NOTARY_WAIT_SECS": "5"}) == 60
