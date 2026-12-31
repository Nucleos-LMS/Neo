"""The tracked tree carries no trace of the pre-Neo layout.

Neo used to run out of a checkout split into three per-service folders, under
an OS account and units named after an older product name, with absolute
install paths spelled all over the code. Neo is now ONE package (``neo/``)
whose location comes from ``neo.core.paths`` (NEO_HOME / NEO_DATA), and an
old box moves by a fresh install plus a one-time import. These guards keep it
that way:

1. no tracked file under the old per-service folders;
2. no old product / folder identifier in any tracked text or file name;
3. no installer creates an OS account or group with the old account name, and
   every account default is ``neo*``;
4. no absolute install path literal in tracked code, scripts, units or docs.

Only the one-time cutover from the old layout may spell it: the importer
``neo/install/legacy_map.py`` and the files listed with it in LEGACY_ALLOW.
Everything here is computed from this file's own tree, never a deployed path.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
THIS = Path(__file__).resolve().relative_to(REPO).as_posix()

# The old names are assembled from pieces so this guard does not trip itself.
_OLD_SLACK = "slack" + "bot"
_OLD_PRODUCT = "sales" + "bot"
_OLD_WEB = "vul" + "can"
_OLD_VOICE = "voice-" + "pipecat"
_OLD_USER = "ec" + "ho"

# path -> why it may spell the old layout
LEGACY_ALLOW = {
    "neo/install/legacy_map.py":
        "the one-time importer for old boxes: it must name the old folders",
    "neo/install/cron_port.py":
        "cutover only: rewrites the old service user's crontab from the old paths to the new",
    "neo/install/legacy_cutover_root.sh":
        "cutover only: moves an old checkout onto the packaged layout, so it names both",
    "neo/web/tests/test_cron_port.py":
        "tests cron_port's old-path -> new-path mapping, so it spells both sides",
    "neo/web/tests/cron_port_sample_crontab.txt":
        "cron_port's fixture: an invented old-layout crontab (roots are placeholders)",
    THIS: "the guard itself (its strings are assembled, this is belt and braces)",
}

# Install-path literals that are NOT host paths: mount points inside the app
# sandbox's own mount namespace, persisted in approved app records.
SANDBOX_ABI = ("/opt/" + _OLD_USER + "-app/artifacts", "/opt/neo-app")


def tracked() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True,
                         check=True).stdout.decode()
    return [p for p in out.split("\0") if p]


def _text(rel: str) -> str | None:
    p = REPO / rel
    try:
        b = p.read_bytes()
    except (IsADirectoryError, FileNotFoundError, PermissionError):
        return None
    if b"\0" in b[:8192]:
        return None
    return b.decode("utf-8", "replace")


# ---------------------------------------------------------------- scanners
OLD_DIRS = (_OLD_SLACK + "/", _OLD_WEB + "/", _OLD_VOICE + "/")
OLD_IDENT = re.compile(f"{_OLD_SLACK}|{_OLD_PRODUCT}", re.I)

ACCOUNT_CMD = re.compile(r"\b(useradd|groupadd|adduser|addgroup)\b[^\n;|&]*")
OLD_ACCOUNT_ARG = re.compile(rf"""(?:^|[\s"'=])({_OLD_USER}(?:-[\w-]*)?)(?=["'\s]|$)""")
OLD_ACCOUNT_DEFAULT = re.compile(
    rf"""\$\{{\w*(?:USER|GROUP|PREFIX)\w*:-{_OLD_USER}\b"""
    rf"""|\b\w*(?:USER|GROUP|PREFIX)\w*\s*=\s*["']?{_OLD_USER}\b""")
OLD_UNIT_USER = re.compile(rf"^\s*(User|Group)\s*=\s*{_OLD_USER}\b", re.M)

INSTALL_PATH = re.compile(
    r"(?<![\w/.])/root/[A-Za-z_.]"
    rf"|/home/(?:{_OLD_USER}|neo|{_OLD_PRODUCT})\b"
    rf"|/(?:srv|opt|var/lib|var/log|etc)/(?:neo|{_OLD_USER}|{_OLD_PRODUCT})\b")


def legacy_dir_paths(paths: list[str]) -> list[str]:
    return [p for p in paths if p.startswith(OLD_DIRS)]


def legacy_identifier_hits(paths: list[str], read=_text) -> list[str]:
    hits = []
    for p in paths:
        if p in LEGACY_ALLOW:
            continue
        if OLD_IDENT.search(p):
            hits.append(f"{p}: (file name)")
            continue
        t = read(p)
        if t is None:
            continue
        for n, line in enumerate(t.splitlines(), 1):
            if OLD_IDENT.search(line):
                hits.append(f"{p}:{n}: {line.strip()[:120]}")
                break
    return hits


def old_account_hits(paths: list[str], read=_text) -> list[str]:
    hits = []
    for p in paths:
        if p in LEGACY_ALLOW:
            continue
        t = read(p)
        if t is None:
            continue
        for n, line in enumerate(t.splitlines(), 1):
            m = ACCOUNT_CMD.search(line)
            if m and OLD_ACCOUNT_ARG.search(m.group(0)):
                hits.append(f"{p}:{n}: {line.strip()[:120]}")
            elif p.endswith((".sh", ".in", ".bash")) and OLD_ACCOUNT_DEFAULT.search(line):
                hits.append(f"{p}:{n}: {line.strip()[:120]}")
        if p.endswith((".service", ".timer", ".service.in")) and OLD_UNIT_USER.search(t):
            hits.append(f"{p}: User/Group= the old account")
    return hits


def install_path_hits(paths: list[str], read=_text) -> list[str]:
    hits = []
    for p in paths:
        if p in LEGACY_ALLOW:
            continue
        t = read(p)
        if t is None:
            continue
        for n, line in enumerate(t.splitlines(), 1):
            if "install-path-ok" in line:
                continue
            scrub = line
            for abi in SANDBOX_ABI:
                scrub = scrub.replace(abi, "")
            if INSTALL_PATH.search(scrub):
                hits.append(f"{p}:{n}: {line.strip()[:120]}")
    return hits


# ---------------------------------------------------------------- the guards
@pytest.fixture(scope="module")
def files() -> list[str]:
    return tracked()


def test_no_tracked_files_under_old_service_folders(files):
    bad = legacy_dir_paths(files)
    assert not bad, f"{len(bad)} tracked files under the old folders, e.g. {bad[:10]}"


def test_no_old_identifiers_anywhere(files):
    bad = legacy_identifier_hits(files)
    assert not bad, "old product/folder name in the tracked tree:\n" + "\n".join(bad[:40])


def test_no_installer_creates_old_accounts(files):
    bad = old_account_hits(files)
    assert not bad, "old OS account in an installer or unit:\n" + "\n".join(bad[:40])


def test_account_defaults_are_neo():
    from neo.core import paths
    for v in (paths.DEFAULT_SERVICE_USER, paths.DEFAULT_APPS_USER,
              paths.DEFAULT_TURN_USER_PREFIX, paths.DEFAULT_TURN_GROUP):
        assert v.startswith("neo"), v


def test_no_absolute_install_paths(files):
    bad = install_path_hits(files)
    assert not bad, ("absolute install path literal (derive it from neo.core.paths; "
                     "mark a documented, overridable installer default with "
                     "`install-path-ok`):\n" + "\n".join(bad[:40]))


def test_legacy_allowlist_is_live(files):
    """Every allowlist row names a tracked file (a stale row is a silent hole)."""
    missing = [p for p in LEGACY_ALLOW if p not in files]
    assert not missing, missing


# ---------------------------------------------------------------- mutation tests
# Each scanner must FIRE on a planted violation; a guard that never fails
# proves nothing.
def _fake(content: dict[str, str]):
    return lambda p: content.get(p)


def test_mutation_old_dir_path_is_caught():
    assert legacy_dir_paths([_OLD_SLACK + "/x.py", "neo/x.py"]) == [_OLD_SLACK + "/x.py"]
    assert legacy_dir_paths([_OLD_WEB + "/app.py"])
    assert legacy_dir_paths([_OLD_VOICE + "/server.py"])


@pytest.mark.parametrize("line", [
    f"from {_OLD_SLACK} import vault",
    f"User={_OLD_PRODUCT.capitalize()}",
    f"# the {_OLD_PRODUCT.upper()} unit",
])
def test_mutation_old_identifier_is_caught(line):
    assert legacy_identifier_hits(["neo/x.py"], _fake({"neo/x.py": line + "\n"}))
    assert not legacy_identifier_hits(["neo/x.py"], _fake({"neo/x.py": "import neo\n"}))


def test_mutation_old_identifier_in_file_name_is_caught():
    assert legacy_identifier_hits([f"bugs/{_OLD_PRODUCT}-note.md"], _fake({}))


@pytest.mark.parametrize("line", [
    f"useradd --system --no-create-home {_OLD_USER}",
    f'groupadd --system "{_OLD_USER}-turns"',
    f"useradd -r -s /usr/sbin/nologin {_OLD_USER}-apps",
    f'SVC="${{NEO_USER:-{_OLD_USER}}}"',
    f"TURN_GROUP={_OLD_USER}-turns",
])
def test_mutation_old_account_is_caught(line):
    assert old_account_hits(["tools/x.sh"], _fake({"tools/x.sh": line + "\n"})), line


@pytest.mark.parametrize("line", [
    'useradd --system --no-create-home "$APP_USER" || echo "exists"',
    'SVC="${NEO_USER:-neo}"',
    "groupadd --system neo-turns",
])
def test_mutation_neo_accounts_pass(line):
    assert not old_account_hits(["tools/x.sh"], _fake({"tools/x.sh": line + "\n"})), line


def test_mutation_unit_user_is_caught():
    unit = f"[Service]\nUser={_OLD_USER}\nExecStart=/bin/true\n"
    assert old_account_hits(["neo/install/units/x.service"], _fake({"neo/install/units/x.service": unit}))


@pytest.mark.parametrize("line", [
    "REPO = '/root/" + "echo" + "bot'",
    "cd /home/" + _OLD_USER + "/wt",
    "NEO_DATA=/srv/neo",
    "ExecStart=/opt/neo/current/bin/neo",
    "LOG=/var/log/" + _OLD_USER + "/x.log",
])
def test_mutation_install_path_is_caught(line):
    assert install_path_hits(["neo/x.py"], _fake({"neo/x.py": line + "\n"})), line


@pytest.mark.parametrize("line", [
    '@router.get("/home/tiles")',
    'PREFIX="${NEO_PREFIX:-/opt/neo}"  # install-path-ok: documented default',
    'IN_ARTIFACTS = "/opt/' + _OLD_USER + '-app/artifacts"',
    "scratch = ['/opt/acme']",
])
def test_mutation_non_install_paths_pass(line):
    assert not install_path_hits(["neo/x.py"], _fake({"neo/x.py": line + "\n"})), line
