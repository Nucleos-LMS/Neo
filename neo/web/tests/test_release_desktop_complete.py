"""The release job never calls an incomplete desktop build a success.

tools/publish_desktop.sh only warns when the Windows installer maker, a tunnel
program or Mac signing is missing. That is fine for a server's own copy; a
release built that way would reach every user without those parts.

These run the REAL publish_desktop.sh and the REAL desktop_sign.py through the
release job, in a scratch repo, with small stand-ins for npm, the packager,
makensis, rcodesign and the tunnel programs. No network, no real key.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import pwd
import re
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from neo.release import desktop_sign
from neo.release import job as rj

_spec = importlib.util.spec_from_file_location(
    "_publish_harness", Path(__file__).with_name("test_desktop_legacy_echo_switch.py"))
harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(harness)
VER = harness.VER

ARM = b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01 arm64 tunnel"
INTEL = b"\xcf\xfa\xed\xfe\x07\x00\x00\x01 x64 tunnel"
WIN = b"MZ windows tunnel"
CACHE = {"cloudflared-darwin-arm64": ARM, "cloudflared-darwin-amd64": INTEL,
         "cloudflared-windows-amd64.exe": WIN}
OPTION = "NEO_RELEASE_ALLOW_UNSIGNED_MAC"

# Lays the app out like the real packager: vendor/ inside the app's code.
_PACKAGER = r"""
import json, pathlib, plistlib, shutil, sys
args = sys.argv[1:]
name = args[2]
opt = dict(a[2:].split("=", 1) for a in args[3:] if a.startswith("--") and "=" in a)
plat, arch = opt["platform"], opt["arch"]
d = pathlib.Path(opt["out"]) / f"{name}-{plat}-{arch}"
shutil.rmtree(d, ignore_errors=True)
if plat == "darwin":
    c = d / f"{name}.app" / "Contents"
    code = c / "Resources" / "app"
    code.mkdir(parents=True)
    (c / "Info.plist").write_bytes(plistlib.dumps(
        {"CFBundleExecutable": name, "CFBundleIdentifier": "com.neo.desktop"}))
else:
    code = d / "resources" / "app"
    code.mkdir(parents=True)
    (d / f"{name}.exe").write_text("MZ")
(code / "main.js").write_text("1;\n")
if pathlib.Path("vendor").is_dir():
    shutil.copytree("vendor", code / "vendor")
"""
_MAKENSIS = harness._MAKENSIS.replace('"setup"', '"MZ setup"')
_RCODESIGN = """#!/bin/sh
for app; do :; done
mkdir -p "$app/Contents/_CodeSignature"
echo signed > "$app/Contents/_CodeSignature/CodeResources"
"""


def _git(repo: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                           "-c", "user.email=t@example.org", *a],
                          check=True, capture_output=True, text=True).stdout.strip()


class Box:
    """A publisher with every tool in place; a test takes one away."""

    def __init__(self, tmp: Path, monkeypatch):
        self.repo, env = harness._scratch_repo(tmp)
        bin_ = tmp / "bin"
        harness._exe(bin_ / "node-packager", _PACKAGER)
        # Only this box's home is searched, not the test machine's accounts.
        harness._exe(bin_ / "getent", "#!/bin/sh\nexit 2\n")

        def nobody(name):
            raise KeyError(name)
        monkeypatch.setattr(pwd, "getpwnam", nobody)
        release = self.repo / "neo" / "release"
        shutil.copy2(harness.REPO / "neo" / "release" / "desktop_sign.py", release)
        (release / "win_exe.py").write_text("")
        (self.repo / "desktop" / "entitlements.mac.plist").write_text("<plist/>")
        (self.repo / ".gitignore").write_text("desktop/vendor-cache/\n")
        (self.repo / "tools" / "cloudflared.sha256").write_text("# made up\n" + "".join(
            f"{hashlib.sha256(b).hexdigest()} {n} 1.0\n" for n, b in CACHE.items()))
        _git(self.repo, "init", "-q")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "x")
        self.sha = _git(self.repo, "rev-parse", "HEAD")
        self.vendor = self.repo / "desktop" / "vendor-cache"
        for name, body in CACHE.items():
            (self.vendor / name).write_bytes(body)
        self.home = Path(env["HOME"])
        self.nsis = self.home / ".cache" / "electron-builder" / "nsis"
        harness._exe(self.nsis / "nsis-9.9.9" / "linux" / "makensis", _MAKENSIS)
        self.rcodesign = self.home / "bin" / "rcodesign"
        harness._exe(self.rcodesign, _RCODESIGN)
        monkeypatch.setattr(desktop_sign, "DEFAULT_RCODESIGN", self.rcodesign)
        for f in ("cert.p12", "password.txt"):
            (tmp / f).write_text("not a real one")
        for k in ("NEO_RCODESIGN", "NEO_DESKTOP_NOTARIZE", "NEO_DESKTOP_SIGNING_KEY",
                  "NEO_DESKTOP_LEGACY_ECHO", "NEO_RELEASE_DESKTOP", OPTION, "NEO_USER"):
            monkeypatch.delenv(k, raising=False)
        for k in ("PATH", "HOME"):
            monkeypatch.setenv(k, env[k])
        monkeypatch.setenv("NEO_DATA", str(tmp / "data"))
        monkeypatch.setenv("NEO_RELEASE_OUT", str(tmp / "builds"))
        monkeypatch.setenv("NEO_PUBLISHER_JOBS", str(tmp / "jobs"))
        monkeypatch.setenv("NEO_DESKTOP_SIGN", "developer-id")
        monkeypatch.setenv("NEO_DESKTOP_P12_FILE", str(tmp / "cert.p12"))
        monkeypatch.setenv("NEO_DESKTOP_P12_PASSWORD_FILE", str(tmp / "password.txt"))
        monkeypatch.setattr(rj, "REPO", self.repo)

    def kept(self, kind: str = "desktop-cache") -> list[str]:
        d = rj.out_dir() / kind
        return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


@pytest.fixture()
def box(tmp_path, monkeypatch):
    return Box(tmp_path, monkeypatch)


def test_a_complete_build_passes_and_is_reused(box):
    out, reused = rj.build_desktop(box.sha)
    assert reused is False and box.kept() == [out.name]
    for f in ("Neo-mac-AppleSilicon.zip", "Neo-mac-Intel.zip", "Neo-Setup.exe",
              f"Neo-{VER}-arm64.tgz", f"Neo-{VER}-x64.tgz", f"Neo-{VER}-win-x64.tgz"):
        assert (out / f).is_file(), f
    assert rj.build_desktop(box.sha) == (out, True)


# ---------------------------------------------- one tool missing at a time

@pytest.mark.parametrize("tool, says", [
    ("makensis", ("makensis", ".cache/electron-builder/nsis")),
    *((n, (n, "desktop/vendor-cache")) for n in CACHE),
])
def test_a_missing_tool_stops_the_release_before_building(box, tool, says):
    if tool == "makensis":
        shutil.rmtree(box.nsis)
    else:
        (box.vendor / tool).unlink()
    with pytest.raises(rj.DesktopBuildError) as e:
        rj.build_desktop(box.sha)
    for s in says:
        assert s in str(e.value), str(e.value)
    assert box.kept() == []
    assert not (box.home / "tools-dir").exists(), "the build had already started"


def test_no_tunnel_folder_at_all_stops_the_release(box):
    shutil.rmtree(box.vendor)
    with pytest.raises(rj.DesktopBuildError) as e:
        rj.build_desktop(box.sha)
    assert all(n in str(e.value) for n in CACHE), str(e.value)


@pytest.mark.parametrize("body", [b"", b"<html>not found</html>", INTEL])
def test_a_wrong_tunnel_file_stops_the_release(box, body):
    """An empty file, a saved error page, or the other Mac's program."""
    (box.vendor / "cloudflared-darwin-arm64").write_bytes(body)
    with pytest.raises(rj.DesktopBuildError, match="cloudflared-darwin-arm64"):
        rj.build_desktop(box.sha)
    assert box.kept() == []


@pytest.mark.parametrize("name", CACHE)
def test_another_tunnel_version_never_reaches_a_users_computer(box, name):
    """A real program for that system, but not the one the pin file names."""
    (box.vendor / name).write_bytes(CACHE[name] + b" altered")
    with pytest.raises(rj.DesktopBuildError, match=f"{name} in the version"):
        rj.build_desktop(box.sha)
    # and a server's own copy, which skips that check, refuses in the script
    with pytest.raises(rj.DesktopBuildError, match=f"REFUSED.*{name}"):
        rj.build_desktop(box.sha, neutral=False, cache_suffix="s", env_extra={
            "NEO_PUBLIC_BASE_URL": "https://neo.example.test",
            "NEO_DESKTOP_REG_VENDOR": "Example", "NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES": "1"})
    assert box.kept() == []


def test_the_real_pins_name_every_tunnel_program_and_no_latest():
    tools = Path(__file__).resolve().parents[3] / "tools"
    pins = [line.split() for line in (tools / "cloudflared.sha256").read_text().splitlines()
            if not line.startswith("#")]
    assert {n for _, n, _ in pins} == set(CACHE)
    assert all(re.fullmatch(r"[0-9a-f]{64}", h) and re.fullmatch(r"[\d.]+", v)
               for h, _, v in pins)
    assert "releases/latest" not in (tools / "publish_desktop.sh").read_text()


def test_missing_rcodesign_says_where_to_put_it(box):
    box.rcodesign.unlink()
    with pytest.raises(rj.DesktopBuildError) as e:
        rj.build_desktop(box.sha)
    assert str(box.rcodesign) in str(e.value) and "NEO_RCODESIGN" in str(e.value)
    assert not (box.home / "tools-dir").exists(), "the build had already started"


@pytest.mark.parametrize("mode", [None, "adhoc", "off"])
def test_mac_apps_without_developer_id_stop_the_release(box, monkeypatch, mode):
    if mode is None:
        monkeypatch.delenv("NEO_DESKTOP_SIGN")
    else:
        monkeypatch.setenv("NEO_DESKTOP_SIGN", mode)
    with pytest.raises(rj.DesktopBuildError, match="NEO_DESKTOP_SIGN=developer-id"):
        rj.build_desktop(box.sha)
    assert box.kept() == []


def test_a_missing_certificate_stops_the_release(box, monkeypatch):
    monkeypatch.delenv("NEO_DESKTOP_P12_FILE")
    with pytest.raises(rj.DesktopBuildError, match="NEO_DESKTOP_P12_FILE"):
        rj.build_desktop(box.sha)


def test_everything_missing_is_named_at_once_and_fails_the_job(box, monkeypatch):
    shutil.rmtree(box.nsis)
    shutil.rmtree(box.vendor)
    monkeypatch.delenv("NEO_DESKTOP_SIGN")
    monkeypatch.setattr(rj, "check_gates", lambda: {})
    monkeypatch.setattr(rj, "installed_test", lambda sha: {"passed": 1})
    monkeypatch.setattr(rj, "_run_cli", lambda *a, **k: pytest.fail("released anyway"))
    j = rj.run("cut-beta", sha=box.sha)
    assert j["state"] == "failed" and j["desktop"] == {"built": False}
    for s in ("makensis", *CACHE, "NEO_DESKTOP_SIGN=developer-id"):
        assert s in j["error"], j["error"]


# ---------------------------------------------- the finished files

def _drop_from_tgz(path: Path, name: str) -> None:
    with tarfile.open(path) as t:
        kept = [(m, t.extractfile(m).read() if m.isfile() else None)
                for m in t.getmembers() if not m.name.endswith(name)]
    import io
    with tarfile.open(path, "w:gz") as t:
        for m, data in kept:
            t.addfile(m, io.BytesIO(data) if data is not None else None)


def _drop_from_zip(path: Path, name: str) -> None:
    with zipfile.ZipFile(path) as z:
        kept = [(i, z.read(i)) for i in z.infolist() if not i.filename.endswith(name)]
    with zipfile.ZipFile(path, "w") as z:
        for i, data in kept:
            z.writestr(i, data)


DAMAGE = {
    "Neo-mac-AppleSilicon.zip": Path.unlink,
    "Neo-mac-Intel.zip": lambda p: _drop_from_zip(p, "vendor/cloudflared"),
    "Neo-Setup.exe": Path.unlink,
    f"Neo-{VER}-arm64.tgz": lambda p: _drop_from_tgz(p, "vendor/cloudflared"),
    f"Neo-{VER}-x64.tgz": lambda p: p.write_bytes(b"not an archive"),
    f"Neo-{VER}-win-x64.tgz": lambda p: _drop_from_tgz(p, "vendor/cloudflared.exe"),
}


@pytest.mark.parametrize("name", DAMAGE)
def test_a_stored_incomplete_build_is_rebuilt_not_reused(box, name):
    """An older version may have stored one; its key is still the same."""
    out, _ = rj.build_desktop(box.sha)
    DAMAGE[name](out / name)
    again, reused = rj.build_desktop(box.sha)
    assert (again, reused) == (out, False)
    assert rj.build_desktop(box.sha) == (out, True)


@pytest.mark.parametrize("name", DAMAGE)
def test_a_build_that_leaves_something_out_is_refused(box, monkeypatch, name):
    """Every tool is there, yet the script's output is not complete."""
    real = subprocess.run

    def run(cmd, *a, **k):
        p = real(cmd, *a, **k)
        if "--out" in cmd:
            DAMAGE[name](Path(cmd[cmd.index("--out") + 1]) / name)
        return p
    monkeypatch.setattr(rj.subprocess, "run", run)
    with pytest.raises(rj.DesktopBuildError) as e:
        rj.build_desktop(box.sha)
    assert name in str(e.value), str(e.value)
    assert box.kept() == []


# ---------------------------------------------- the rehearsal option

def test_unsigned_mac_apps_only_with_the_option_and_said_out_loud(box, monkeypatch, capsys):
    monkeypatch.setenv("NEO_DESKTOP_SIGN", "adhoc")
    monkeypatch.setenv(OPTION, "1")
    monkeypatch.setattr(rj, "check_gates", lambda: {})
    monkeypatch.setattr(rj, "installed_test", lambda sha: {"passed": 1})
    monkeypatch.setattr(rj, "_run_cli", lambda *a, **k: {"rc": 0, "result": {}, "stderr": ""})
    assert rj.main(["cut-beta", "--sha", box.sha, "--job", "rehearsal"]) == 0
    said = capsys.readouterr().out
    assert "NOT Developer ID signed" in said and OPTION in said
    assert "NOT Developer ID signed" in rj.read_job("rehearsal")["desktop"]["warning"]
    # Without the option the stored rehearsal build is not good enough.
    monkeypatch.delenv(OPTION)
    with pytest.raises(rj.DesktopBuildError, match="developer-id"):
        rj.build_desktop(box.sha)


@pytest.mark.parametrize("value", ["", "0", "off", "yes please"])
def test_the_option_is_off_unless_it_is_exactly_1(box, monkeypatch, value):
    monkeypatch.setenv("NEO_DESKTOP_SIGN", "adhoc")
    monkeypatch.setenv(OPTION, value)
    with pytest.raises(rj.DesktopBuildError, match="developer-id"):
        rj.build_desktop(box.sha)


def test_the_option_excuses_nothing_but_the_signature(box, monkeypatch):
    monkeypatch.setenv(OPTION, "1")
    monkeypatch.setenv("NEO_DESKTOP_SIGN", "off")      # makes no Mac download at all
    with pytest.raises(rj.DesktopBuildError, match="NEO_DESKTOP_SIGN"):
        rj.build_desktop(box.sha)
    monkeypatch.setenv("NEO_DESKTOP_SIGN", "adhoc")
    shutil.rmtree(box.nsis)
    with pytest.raises(rj.DesktopBuildError, match="makensis"):
        rj.build_desktop(box.sha)


def test_the_option_reaches_the_detached_job(box, monkeypatch, tmp_path):
    monkeypatch.setenv(OPTION, "1")
    seen = {}

    def run(cmd, **k):
        seen.update(k["env"])
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(rj.subprocess, "run", run)
    rj.launch_detached("cut-beta", sha=box.sha)
    assert seen[OPTION] == "1"


# ---------------------------------------------- a server's own copy

def test_a_servers_own_copy_still_only_warns_but_is_not_reused(box, monkeypatch, capsys):
    shutil.rmtree(box.nsis)
    box.rcodesign.unlink()
    monkeypatch.delenv("NEO_DESKTOP_SIGN")
    extra = {"NEO_PUBLIC_BASE_URL": "https://neo.example.test", "NEO_DESKTOP_REG_VENDOR": "Example",
             "NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES": "1"}

    def own():
        return rj.build_desktop(box.sha, neutral=False, cache_suffix="s", env_extra=extra)
    out, reused = own()
    assert reused is False and not (out / "Neo-Setup.exe").exists()
    assert "Neo-Setup.exe" in capsys.readouterr().err
    # The tools arrive: the same key must not hand the incomplete build back.
    harness._exe(box.nsis / "nsis-9.9.9" / "linux" / "makensis", _MAKENSIS)
    harness._exe(box.rcodesign, _RCODESIGN)
    out, reused = own()
    assert reused is False and (out / "Neo-Setup.exe").is_file()
    assert own() == (out, True)
    assert json.loads((out / "desktop-build.json").read_text())["mac_signature"] == "adhoc"
