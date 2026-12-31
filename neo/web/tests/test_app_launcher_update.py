"""The updater refreshes an installed app launcher: from a signed release only,
only forwards, by that release's own installer. And local changes may not touch it."""
import hashlib
import json
import types

import pytest

from neo.install import neo_update as U

NAMES = ("app_launcher_install.py", "app_launcher_root.py")


def _rel(top, v, extra="", **manifest):
    top.mkdir()
    (top / "tools").mkdir()
    (top / "tools" / NAMES[0]).write_text("installer")
    (top / "tools" / NAMES[1]).write_text(f"#!/x\nVERSION = {v}\n{extra}")
    sums = {f"tools/{n}": hashlib.sha256((top / "tools" / n).read_bytes()).hexdigest()
            for n in NAMES}
    (top / "MANIFEST.json").write_text(json.dumps({"files_sha256": sums, **manifest}))
    return top


@pytest.fixture()
def box(tmp_path):
    dest = tmp_path / "lib"
    dest.mkdir()
    (dest / "neo_app_launcher").write_text("#!/x\nVERSION = 2\n")
    (dest / "config.json").write_text(json.dumps(
        {"hide": ["/srv/x"], "without": ["ipc"], "apps_users": ["my-apps-1", "my-apps-2"]}))
    ran = []

    def run(argv, **_kw):
        copy = U.Path(argv[2])
        assert copy.parent.parent == dest and copy.parent.stat().st_mode & 0o077 == 0
        ran.append((argv[3:], copy.read_text(), copy.with_name(NAMES[1]).read_bytes()))
        return types.SimpleNamespace(returncode=0, stderr="")
    return types.SimpleNamespace(dest=dest, run=run, ran=ran, tmp=tmp_path,
                                 go=lambda rel, run=run: U.refresh_app_launcher(rel, dest, run))


def test_a_newer_one_is_installed_with_the_same_choices(box):
    rel = _rel(box.tmp / "r", 3)
    assert box.go(rel)
    (args, installer, launcher), = box.ran
    assert installer == "installer"
    assert args == ["--release", str(rel), "--launcher-sha256",
                    hashlib.sha256(launcher).hexdigest(), "--hide", "/srv/x",
                    "--without", "ipc", "--apps-user", "my-apps"]
    assert sorted(p.name for p in box.dest.iterdir()) == ["config.json", "neo_app_launcher"]


def test_a_version_1_config_is_replaced(box):
    (box.dest / "config.json").write_text(json.dumps({"hide": [], "apps_user": "neo-apps"}))
    assert box.go(_rel(box.tmp / "r", 3)) and box.ran[0][0][4:] == []


def test_not_when_same_older_local_or_unsigned(box):
    assert not box.go(_rel(box.tmp / "same", 2))
    assert not box.go(_rel(box.tmp / "older", 1))
    assert not box.go(_rel(box.tmp / "local", 3, local={"base": "1"}))
    for i, n in enumerate(NAMES):
        changed = _rel(box.tmp / f"changed{i}", 3)
        (changed / "tools" / n).write_text("VERSION = 9\n")
        assert not box.go(changed)
    assert box.ran == []


def test_not_when_not_installed(box):
    (box.dest / "neo_app_launcher").unlink()
    assert not box.go(_rel(box.tmp / "r", 3)) and box.ran == []


def test_a_failed_installer_is_not_fatal(box):
    rel = _rel(box.tmp / "r", 3)
    assert not box.go(rel, lambda *a, **k: types.SimpleNamespace(returncode=1, stderr="no"))

    def boom(*a, **k):
        raise OSError("x")
    assert not box.go(rel, boom)
    assert len(list(box.dest.iterdir())) == 2


def test_a_local_change_may_not_touch_the_launcher():
    bad = ["tools/app_launcher_root.py", "tools/app_launcher_new.py", "deploy/x"]
    assert U.protected_paths([*bad, "tools/app_run.py", "neo/domain/app_launch.py"]) == bad
