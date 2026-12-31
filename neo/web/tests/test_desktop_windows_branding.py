"""Windows build: Neo's own icon and details, Windows' own words, and no
touching a program that merely happens to be called Echo."""
from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from neo.release import win_exe

REPO = Path(__file__).resolve().parents[3]
DESK = REPO / "desktop"
ICO = DESK / "build" / "icon.ico"
SH = (REPO / "tools" / "publish_desktop.sh").read_text()
PS1 = (REPO / "neo" / "web" / "static" / "desktop" / "install.ps1").read_text()


def _string(key: str, value: str) -> bytes:
    """One StringFileInfo entry, laid out as Windows does."""
    k, v = key.encode("utf-16le") + b"\0\0", value.encode("utf-16le") + b"\0\0"
    pad = -(6 + len(k)) % 4
    entry = struct.pack("<HHH", 6 + len(k) + pad + len(v), len(value) + 1, 1) + k + b"\0" * pad + v
    return entry + b"\0" * (-len(entry) % 4)


def _exe(version="1.2.3", icon=True, **over) -> bytes:
    keys = {"CompanyName": "Neo", "FileDescription": "Neo", "FileVersion": version,
            "ProductName": "Neo", "ProductVersion": version, **over}
    # Electron's own code names these keys too, before the real table.
    head = b"MZ" + b"\0" * 62 + "CompanyName\0ProductName\0".encode("utf-16le")
    imgs = b"".join(win_exe.ico_images(ICO.read_bytes()).values()) if icon else b""
    return head + b"".join(_string(k, v) for k, v in keys.items()) + imgs


def test_a_branded_exe_passes_and_plain_electron_does_not():
    ico = ICO.read_bytes()
    assert win_exe.problems(_exe(), ico, "1.2.3") == []
    bad = win_exe.problems(_exe(version="37.1.0", icon=False, CompanyName="GitHub, Inc.",
                                ProductName="Electron", FileDescription="Electron"), ico, "1.2.3")
    assert len(bad) == 6 and "icon sizes missing: [16, 24, 32, 48, 64, 128, 256]" in bad[-1]


def test_the_check_exits_1_on_something_that_is_not_an_exe(tmp_path, capsys):
    f = tmp_path / "Neo.exe"
    f.write_text("Neo")
    assert win_exe.main([str(f), "--icon", str(ICO), "--version", "1.2.3"]) == 1
    assert win_exe.main([str(tmp_path / "none"), "--icon", str(ICO), "--version", "1"]) == 1


def test_the_icon_has_every_size_windows_asks_for():
    assert sorted(win_exe.ico_images(ICO.read_bytes())) == [16, 24, 32, 48, 64, 128, 256]


def test_the_build_always_sets_icon_and_details_without_wine():
    assert "command -v wine" not in SH and "wine64" not in SH
    win = SH.split("--platform=win32", 1)[1].split(">/dev/null", 1)[0]
    for flag in ("--icon=build/icon.ico", "--win32metadata.CompanyName=Neo",
                 "--win32metadata.ProductName=Neo", "--win32metadata.FileDescription=Neo"):
        assert flag in win


def _makensis() -> Path | None:
    for home in (os.environ.get("HOME", ""), str(REPO.parent / "home")):
        found = sorted(Path(home, ".cache/electron-builder/nsis").glob("nsis-*/linux/makensis"))
        if found:
            return found[-1]
    return None


@pytest.mark.parametrize("legacy", [True, False])
def test_the_installer_closes_echo_only_in_a_legacy_build(tmp_path, legacy):
    exe = _makensis()
    if exe is None:
        pytest.skip("makensis not cached here")
    src = tmp_path / "src"
    src.mkdir()
    (src / "Neo.exe").write_text("x")
    script = tmp_path / "installer.nsi"
    shutil.copy2(DESK / "installer.nsi", script)
    args = [str(exe), "-NOCONFIG", "-V4", "-DVERSION=1.2.3", f"-DSRCDIR={src}",
            f"-DOUTFILE={tmp_path / 'setup.exe'}", f"-DICONFILE={ICO}", "-DREG_VENDOR=Neo"]
    p = subprocess.run([*args, *(["-DLEGACY_ECHO"] if legacy else []), str(script)],
                       capture_output=True, text=True, timeout=60,
                       env={**os.environ, "NSISDIR": str(exe.parents[1])})
    assert p.returncode == 0, p.stdout[-800:] + p.stderr[-800:]
    assert "taskkill /IM Neo.exe /F" in p.stdout
    assert ("taskkill /IM Echo.exe /F" in p.stdout) is legacy


def test_the_publish_script_marks_only_a_legacy_build():
    assert 'if [ "$LEGACY_ECHO" = 1 ]; then NSIS_LEGACY=(-DLEGACY_ECHO); fi' in SH


def test_install_ps1_leaves_someone_elses_echo_alone():
    assert "resources\\app\\bridge.js" in PS1 and "if ($isOurs) {" in PS1
    assert "'Neo','Echo'" not in PS1
    stop = PS1.split("$running = @(", 1)[1].split("Stop-Process", 1)[0]
    assert re.search(r"if \(\$isOurs\) \{.*-Name 'Echo'.*\$_\.Path -eq", stop, re.S)


_WIN = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/138.0 Electron/37.0"
_MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/138.0 Electron/37.0"


@pytest.mark.parametrize("ua,which,bridge", [
    (_MAC, 'click "Connect this Mac". That fills this in for you.',
     ("A separate Chrome profile on your Mac that", "The Neo menu-bar dot turns blue", "click the Neo menu-bar dot and")),
    (_WIN, 'click "Connect this PC". That fills this in for you.',
     ("A separate Chrome profile on your PC that", "The Neo tray icon turns blue", "click the Neo tray icon and")),
])
def test_the_app_windows_use_each_platforms_words(ua, which, bridge):
    pw = pytest.importorskip("playwright.sync_api")
    static = REPO / "neo" / "web" / "static"

    def serve(route):
        name = route.request.url.split("/static/", 1)[-1]
        if "/static/" in route.request.url and (static / name).is_file():
            route.fulfill(path=str(static / name),
                          headers={"Content-Security-Policy": "script-src 'self'; style-src 'self'"})
        else:
            route.fulfill(status=404, body="")

    with pw.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no browser here: {str(e)[:80]}")
        page = b.new_context(user_agent=ua).new_page()
        page.goto((DESK / "which.html").as_uri())
        assert which in " ".join(page.inner_text("body").split())
        if os.environ.get("NEO_TEST_SHOTS"):
            page.screenshot(path=f"{os.environ['NEO_TEST_SHOTS']}/which-{'win' if ua is _WIN else 'mac'}.png")
        page.route("https://neo.example/**", serve)
        page.goto("https://neo.example/static/desktop/bridge.html")
        text = " ".join(page.inner_text("body").split())
        for want in bridge:
            assert want in text
        b.close()
