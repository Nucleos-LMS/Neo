"""NEO_DESKTOP_LEGACY_ECHO: a clean build publishes no Echo-named file.

Open-source prep. The deployment that shipped 0.6.x keeps
publishing Echo-shaped archives for those updaters (default ON). Any other
instance turns it off, and then:
  * no Echo.app / Echo.exe is packaged and no Echo-* file reaches the output;
  * the manifest's plain keys name the Neo archives;
  * every asset the manifest names exists (a dead Install button otherwise);
  * a 0.7.0+ updater picks the same Neo archive in both modes.

The end-to-end tests run the REAL tools/publish_desktop.sh, copied into a
scratch repo with stubbed packager/node/makensis/leak gate, so a guard that
only exists in a comment cannot pass.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
PUBLISH_SH = REPO / "tools" / "publish_desktop.sh"
MANIFEST_PY = REPO / "neo" / "release" / "desktop_manifest.py"
UPDATER_JS = REPO / "desktop" / "updater.js"
VER = "9.1.0"

node = pytest.mark.skipif(shutil.which("node") is None, reason="node not available")


def _dm():
    spec = importlib.util.spec_from_file_location("_desktop_manifest", MANIFEST_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- the module ---------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    (None, True), ("", True), ("1", True), ("yes", True),
    ("0", False), ("false", False), ("OFF", False), (" no ", False),
])
def test_legacy_defaults_on_and_only_explicit_off_disables(raw, expected):
    env = {} if raw is None else {"NEO_DESKTOP_LEGACY_ECHO": raw}
    assert _dm().legacy_from_env(env) is expected


def test_clean_manifest_names_no_echo_file():
    m = _dm().build(VER, legacy=False)
    assert "Echo" not in json.dumps(m)
    assert m["mac"]["arm64"] == m["mac"]["neo"]["arm64"] == f"/static/desktop/Neo-{VER}-arm64.tgz"
    assert m["mac"]["x64"] == m["mac"]["neo"]["x64"] == f"/static/desktop/Neo-{VER}-x64.tgz"
    assert m["win"]["x64"] == m["win"]["neo"]["x64"] == f"/static/desktop/Neo-{VER}-win-x64.tgz"
    assert m["version"] == m["mac"]["version"] == m["win"]["version"] == VER


def test_archive_names():
    dm = _dm()
    assert dm.archive_names(True) == ["Neo", "Echo"]
    assert dm.archive_names(False) == ["Neo"]


@pytest.mark.parametrize("legacy", [True, False])
def test_write_refuses_a_manifest_naming_a_missing_asset(tmp_path, legacy):
    dm = _dm()
    names = {Path(u).name for u in dm.asset_urls(dm.build(VER, legacy))}
    for n in names:
        (tmp_path / n).write_text("x")
    dm.write(VER, tmp_path, legacy)                       # all present: passes
    victim = sorted(names)[0]
    (tmp_path / victim).unlink()
    with pytest.raises(SystemExit) as e:
        dm.write(VER, tmp_path, legacy)
    assert victim in str(e.value)


# --- the updater reads the right archive in both modes ------------------------

@node
@pytest.mark.parametrize("legacy", [True, False])
def test_modern_updater_takes_the_neo_archive_either_way(legacy, tmp_path):
    # updater.js requires electron; reuse the stub harness of the bundle tests.
    spec = importlib.util.spec_from_file_location(
        "_neo_bundle_harness", Path(__file__).with_name("test_desktop_neo_bundle.py"))
    harness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(harness)
    m = _dm().build(VER, legacy)
    out = harness._run(
        f"""
        const updater = require(process.env.UPDATER_JS);
        const m = {json.dumps(m)};
        out.urls = [updater.assetUrlFor(m, 'darwin', 'arm64'),
                    updater.assetUrlFor(m, 'darwin', 'x64'),
                    updater.assetUrlFor(m, 'win32', 'x64')];
        """,
        tmp_path,
    )
    assert out["urls"] == [
        f"/static/desktop/Neo-{VER}-arm64.tgz",
        f"/static/desktop/Neo-{VER}-x64.tgz",
        f"/static/desktop/Neo-{VER}-win-x64.tgz",
    ]


# --- the real publish script, end to end with stubs ---------------------------

_NPM = r"""#!/usr/bin/env python3
# Stub for `npm ci`: installs the packager stub beside the lock file it is given.
import json, os, pathlib, sys
assert sys.argv[1] == "ci" and "--ignore-scripts" in sys.argv, sys.argv
if os.environ.get("STUB_NPM_FAILS"):
    sys.exit("npm error `npm ci` can only install packages when package.json and lock are in sync")
here = pathlib.Path.cwd()
assert json.loads((here / "package-lock.json").read_text())["packages"]
b = here / "node_modules" / "@electron" / "packager" / "bin"
b.mkdir(parents=True)
(b / "electron-packager.js").write_text("stub")
pathlib.Path(os.environ["HOME"], "tools-dir").write_text(str(here))
"""

_PACKAGER = r"""
# Stub for `node .../electron-packager.js . NAME --platform=P --arch=A --out=DIR ...`
import sys, pathlib
args = sys.argv[1:]
assert pathlib.Path(args[0]).read_text() == "stub", args
name = args[2]
opt = dict(a[2:].split("=", 1) for a in args[3:] if a.startswith("--") and "=" in a)
assert opt["electron-version"] == "31.7.7", opt
plat, arch, out = opt["platform"], opt["arch"], pathlib.Path(opt["out"])
d = out / f"{name}-{plat}-{arch}"
d.mkdir(parents=True, exist_ok=True)
with open(out.parent / "packaged.log", "a") as f:
    f.write(f"{name} {plat} {arch}\n")
if plat == "darwin":
    (d / f"{name}.app").mkdir(exist_ok=True)
    (d / f"{name}.app" / "marker").write_text(name)
else:
    (d / f"{name}.exe").write_text(name)
"""

_NODE = r"""#!/usr/bin/env python3
# Stub for `node -p "require('<pkg>').version"` and for running the packager
import sys, re, json
if sys.argv[1].endswith("/@electron/packager/bin/electron-packager.js"):
    exec(open(__file__ + "-packager").read())
    sys.exit(0)
m = re.search(r"require\('([^']+)'\)", sys.argv[-1])
print(json.load(open(m.group(1)))["version"])
"""

_MAKENSIS = r"""#!/usr/bin/env python3
import sys, pathlib
for a in sys.argv[1:]:
    if a.startswith("-DOUTFILE="):
        pathlib.Path(a.split("=", 1)[1]).write_text("setup")
"""

_SIGN = '''"""Stub of neo.release.desktop_sign: signing unavailable, build-info writes."""
import sys, json, pathlib
a = sys.argv[1:]
if a[0] == "status":
    sys.exit("rcodesign not installed (stub)")
if a[0] == "build-info":
    out = a[a.index("--out") + 1]
    pathlib.Path(out).write_text(json.dumps({"version": a[a.index("--version") + 1]}))
'''


def _exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _scratch_repo(tmp_path: Path) -> tuple[Path, dict]:
    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    shutil.copy2(PUBLISH_SH, repo / "tools" / "publish_desktop.sh")
    _exe(repo / "tools" / "leakgate.sh", "#!/bin/sh\nexit 0\n")
    (repo / "neo" / "release").mkdir(parents=True)
    (repo / "neo" / "__init__.py").write_text("")
    (repo / "neo" / "release" / "__init__.py").write_text("")
    shutil.copy2(MANIFEST_PY, repo / "neo" / "release" / "desktop_manifest.py")
    (repo / "neo" / "release" / "desktop_sign.py").write_text(_SIGN)
    desk = repo / "desktop"
    (desk / "vendor-cache").mkdir(parents=True)
    (desk / "package.json").write_text(json.dumps({
        "name": "neo-desktop", "version": VER,
        "devDependencies": {"@electron/packager": "18.4.4"}}))
    (desk / "package-lock.json").write_text(json.dumps({
        "packages": {"node_modules/electron": {"version": "31.7.7"}}}))
    (desk / "installer.nsi").write_text("; stub\n")
    home = tmp_path / "home"
    _exe(home / ".cache" / "electron-builder" / "nsis" / "nsis-9.9.9" / "linux" / "makensis", _MAKENSIS)
    bin_ = tmp_path / "bin"
    _exe(bin_ / "npm", _NPM)
    _exe(bin_ / "npx", "#!/bin/sh\necho 'npx must not be used' >&2; exit 9\n")
    _exe(bin_ / "node-packager", _PACKAGER)
    _exe(bin_ / "node", _NODE)
    _exe(bin_ / "curl", "#!/bin/sh\nexit 22\n")       # no network in tests
    env = {
        "PATH": f"{bin_}:/usr/bin:/bin",
        "HOME": str(home),
        "NEO_PUBLIC_BASE_URL": "https://neo.example.test",
        "NEO_DESKTOP_REG_VENDOR": "Example",
        # A per-instance build with no pinned key must opt in to unsigned
        # updates or the publish is refused.
        "NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES": "1",
    }
    return repo, env


def _publish(tmp_path: Path, legacy: str | None) -> tuple[Path, Path, subprocess.CompletedProcess]:
    repo, env = _scratch_repo(tmp_path)
    if legacy is not None:
        env["NEO_DESKTOP_LEGACY_ECHO"] = legacy
    out = tmp_path / "out"
    proc = subprocess.run(["bash", str(repo / "tools" / "publish_desktop.sh"), "--out", str(out)],
                          capture_output=True, text=True, env=env, timeout=120,
                          cwd=tmp_path)
    return repo, out, proc


def _assert_pins_every_archive(m: dict, out: Path) -> None:
    """In either legacy mode: the manifest pins sha256+size for
    exactly the archives it names (0.9+ apps refuse an unpinned archive).
    Pops "files" so the caller can compare the rest to build()."""
    import hashlib
    files = m.pop("files")
    named = {Path(u).name for u in _dm().asset_urls(m)}
    assert set(files) == named, (sorted(files), sorted(named))
    for name, pin in files.items():
        blob = (out / name).read_bytes()
        assert pin == {"sha256": hashlib.sha256(blob).hexdigest(), "size": len(blob)}, name


def test_publish_clean_build_ships_no_echo_file(tmp_path):
    repo, out, proc = _publish(tmp_path, "0")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    files = sorted(p.name for p in out.iterdir())
    assert not [f for f in files if "Echo" in f], files
    for f in (f"Neo-{VER}-arm64.tgz", f"Neo-{VER}-x64.tgz", f"Neo-{VER}-win-x64.tgz",
              "Neo-mac-AppleSilicon.tgz", "Neo-mac-Intel.tgz", "Neo-windows-x64.tgz",
              f"Neo-Setup-{VER}.exe", "Neo-Setup.exe", "manifest.json"):
        assert f in files, (f, files)
    mf = (out / "manifest.json").read_text()
    assert "Echo" not in mf
    m = json.loads(mf)
    _assert_pins_every_archive(m, out)
    assert m == _dm().build(VER, legacy=False)
    packaged = (repo / "desktop" / "packaged.log").read_text().split()
    assert "Echo" not in packaged, "no Echo.app may even be packaged"
    built = [q.name for q in (repo / "desktop" / "dist-pack").rglob("*") if "Echo" in q.name]
    assert not built, f"a clean build must not even build Echo-* files: {built}"
    assert "Legacy Echo aliases: off" in proc.stdout


def test_publish_default_keeps_every_echo_alias(tmp_path):
    repo, out, proc = _publish(tmp_path, None)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    files = {p.name for p in out.iterdir()}
    for f in (f"Echo-{VER}-arm64.tgz", f"Echo-{VER}-x64.tgz", f"Echo-{VER}-win-x64.tgz",
              "Echo-mac-AppleSilicon.tgz", "Echo-mac-Intel.tgz", "Echo-windows-x64.tgz",
              "Echo-Setup.exe", f"Neo-{VER}-arm64.tgz", "Neo-Setup.exe"):
        assert f in files, (f, sorted(files))
    m = json.loads((out / "manifest.json").read_text())
    _assert_pins_every_archive(m, out)
    assert m == _dm().build(VER, legacy=True)
    assert m["mac"]["arm64"].endswith(f"Echo-{VER}-arm64.tgz")
    # The 0.6.x archive really holds Echo.app (what that updater relaunches).
    listing = subprocess.run(["tar", "-tzf", str(out / f"Echo-{VER}-arm64.tgz")],
                             capture_output=True, text=True).stdout
    assert listing.startswith("Echo.app/")
    win = subprocess.run(["tar", "-tzf", str(out / f"Echo-{VER}-win-x64.tgz")],
                         capture_output=True, text=True).stdout
    assert "Echo/Echo.exe" in win
    assert "Legacy Echo aliases: on" in proc.stdout


@pytest.mark.parametrize("broken, says", [
    ("npm", "could not install the build tools from desktop/package-lock.json"),
    ("no-lock", "desktop/package-lock.json is missing"),
    ("no-electron", "names no electron version"),
])
def test_publish_stops_when_the_lock_file_cannot_be_used(tmp_path, broken, says):
    """No falling back to whatever npx would fetch: nothing is built at all."""
    repo, env = _scratch_repo(tmp_path)
    lock = repo / "desktop" / "package-lock.json"
    if broken == "npm":
        env["STUB_NPM_FAILS"] = "1"
    elif broken == "no-lock":
        lock.unlink()
    else:
        lock.write_text('{"packages": {}}')
    out = tmp_path / "out"
    env["TMPDIR"] = str(tmp_path)
    proc = subprocess.run(["bash", str(repo / "tools" / "publish_desktop.sh"), "--out", str(out)],
                          capture_output=True, text=True, env=env, timeout=120, cwd=tmp_path)
    assert proc.returncode == 1 and "REFUSED" in proc.stderr and says in proc.stderr, proc.stderr
    assert list(out.iterdir()) == []
    assert not (repo / "desktop" / "dist-pack").exists()
    assert not list(tmp_path.glob("neo-desktop-tools.*"))


def test_publish_leaves_the_checkouts_node_modules_alone(tmp_path):
    repo, env = _scratch_repo(tmp_path)
    mine = repo / "desktop" / "node_modules" / "mine"
    mine.mkdir(parents=True)
    proc = subprocess.run(["bash", str(repo / "tools" / "publish_desktop.sh"), "--out",
                           str(tmp_path / "out")],
                          capture_output=True, text=True, env=env, timeout=120, cwd=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert mine.is_dir() and len(list(mine.parent.iterdir())) == 1
    used = Path(env["HOME"], "tools-dir").read_text()
    assert not used.startswith(str(repo)) and not Path(used).exists()
