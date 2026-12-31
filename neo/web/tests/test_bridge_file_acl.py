"""The bridge presence file stays READABLE by the unprivileged service user.

``desktop_bridge.json`` is written by neo-web (root) and read by every
process that drives the bridge Chrome — neo-sessions and spawned agents,
which run as the service user (``paths.service_user()``). ``record_presence`` installs a new inode via atomic
replace, so a read ACL granted to that user dies with the old file: the
result is 0600 root:root, ``social_browser.bridge_state()`` swallowing a
PermissionError, and a LIVE connected Mac reported as "no bridge"
(which blocks a file download through the bridge).

These pin the re-grant to the WRITE path, which is the only place it
survives — a manual setfacl is wiped by the next 30-second beat.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.core import devices  # noqa: E402

ALEX = "alex@example.com"


@pytest.fixture
def creds(monkeypatch, tmp_path):
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "acl-test.db"))
    return d


def _beat(**kw):
    devices.record_presence(
        "paired-test", label="Owners-MacBook-Air.local", owner_email=ALEX, **kw
    )


def test_presence_write_regrants_read_on_the_new_inode(creds, monkeypatch):
    """The grant must land AFTER the replace, on the file that now exists."""
    seen = []

    def fake_grant(path):
        # If this ran before the replace the path would not be there yet.
        seen.append((Path(path), Path(path).exists()))

    monkeypatch.setattr(devices, "_grant_bridge_read", fake_grant)
    _beat(cdp_url="http://127.0.0.1:9222")

    assert seen == [(creds / "desktop_bridge.json", True)]


def test_presence_only_beat_also_regrants(creds, monkeypatch):
    """A beat with no tunnel rewrites the file too, so it needs the grant."""
    seen = []
    monkeypatch.setattr(devices, "_grant_bridge_read", lambda p: seen.append(p))
    _beat(cdp_url=None, bridge_running=False)
    assert len(seen) == 1


def test_grant_skips_users_that_do_not_exist(creds, monkeypatch):
    """A name that is not a user on this box (a deleted service account) is
    a silent no-op for setfacl. A missing name must not consume the call
    that the REAL user needs."""
    calls = []
    monkeypatch.setattr(devices, "ACL_READ_USERS", ("ghost-user", "svc-user"))
    monkeypatch.setattr(devices.shutil, "which", lambda _n: "/usr/bin/setfacl")
    monkeypatch.setattr(devices.pwd, "getpwnam",
                        lambda n: (_ for _ in ()).throw(KeyError(n))
                        if n == "ghost-user" else object())

    class _Res:
        returncode = 0
        stderr = b""

    monkeypatch.setattr(devices.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or _Res())
    devices._grant_bridge_read(creds / "desktop_bridge.json")

    assert [c[2] for c in calls] == ["u:svc-user:r"]
    assert all(c[0] == "setfacl" for c in calls)


def test_grant_is_one_call_per_user_not_one_combined(creds, monkeypatch):
    """One invalid name in a combined `setfacl -m a -m b` fails the whole
    command, silently voiding the valid grant alongside it."""
    calls = []
    monkeypatch.setattr(devices.shutil, "which", lambda _n: "/usr/bin/setfacl")
    monkeypatch.setattr(devices.pwd, "getpwnam", lambda n: object())

    class _Res:
        returncode = 0
        stderr = b""

    monkeypatch.setattr(devices.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or _Res())
    devices._grant_bridge_read(creds / "desktop_bridge.json")

    assert len(calls) == len(devices.ACL_READ_USERS)
    for cmd in calls:
        assert cmd.count("-m") == 1


def test_a_beat_still_records_when_setfacl_is_absent_or_fails(creds, monkeypatch):
    """Presence is what keeps the device visible: never fail a beat over an
    ACL. Both "no setfacl binary" and "setfacl errored" must be survivable."""
    monkeypatch.setattr(devices.shutil, "which", lambda _n: None)
    _beat(cdp_url="http://127.0.0.1:9222")
    assert (creds / "desktop_bridge.json").exists()

    monkeypatch.setattr(devices.shutil, "which", lambda _n: "/usr/bin/setfacl")
    monkeypatch.setattr(devices.pwd, "getpwnam", lambda n: object())
    monkeypatch.setattr(devices.subprocess, "run",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("boom")))
    _beat(cdp_url="http://127.0.0.1:9223")

    data = devices._load_bridge()
    assert data["devices"]["paired-test"]["cdp_url"] == "http://127.0.0.1:9223"


def test_real_setfacl_actually_makes_the_file_group_readable(creds, monkeypatch):
    """End-to-end, no mocks: after a beat the file's ACL names a reader.

    Skipped where it cannot be proven (no setfacl, or a filesystem with ACLs
    off) rather than asserted loosely.
    """
    import shutil as _sh
    import subprocess as _sp

    if not _sh.which("setfacl") or not _sh.which("getfacl"):
        pytest.skip("acl tools not installed")
    # the service user may not exist on a test box: grant to one that does
    import pwd
    monkeypatch.setattr(devices, "ACL_READ_USERS", (pwd.getpwuid(os.getuid()).pw_name,))
    _beat(cdp_url="http://127.0.0.1:9222")
    bf = creds / "desktop_bridge.json"
    out = _sp.run(["getfacl", "-p", str(bf)], capture_output=True, text=True)
    if out.returncode != 0:
        pytest.skip("getfacl unavailable on this filesystem")
    named = [ln for ln in out.stdout.splitlines()
             if ln.startswith("user:") and len(ln.split(":")) > 2
             and ln.split(":")[1]]
    assert named, f"no named ACL entry on {bf}:\n{out.stdout}"
    # and the mask must not have squashed it back to nothing
    assert "mask::---" not in out.stdout
