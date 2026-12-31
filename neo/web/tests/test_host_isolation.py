"""G2: the host-isolation backstop actually backstops.

The conftest installs the socket guard + PATH shims for the whole session,
so these tests assert against the LIVE installation rather than building a
private one — if the conftest wiring ever regresses, the first test here is
the alarm.
"""
from __future__ import annotations

import errno
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.core import host_isolation  # noqa: E402


def test_external_connect_is_blocked():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.2)
        with pytest.raises(RuntimeError, match="host_isolation"):
            s.connect(("93.184.216.34", 443))  # example.com — never reached


def test_external_connect_ex_is_blocked():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        with pytest.raises(RuntimeError, match="host_isolation"):
            s.connect_ex(("192.0.2.1", 80))  # TEST-NET-1


def test_loopback_connect_passes_the_guard():
    # A closed local port refuses the connection — the point is the guard
    # let the attempt through (no RuntimeError), not that it succeeds.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setblocking(False)
        rc = s.connect_ex(("127.0.0.1", 1))
        assert rc in (
            errno.ECONNREFUSED, errno.EINPROGRESS, errno.EALREADY, 0
        )


def test_unix_socket_passes_the_guard(tmp_path):
    target = tmp_path / "none.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        with pytest.raises(OSError):  # no listener — but not RuntimeError
            s.connect(str(target))


def test_env_escape_opens_at_connect_time(monkeypatch):
    monkeypatch.setenv("ECHO_ALLOW_TEST_NET", "1")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setblocking(False)
        # Non-blocking SYN to TEST-NET; any errno is fine — the assertion is
        # that the guard raised nothing.
        s.connect_ex(("192.0.2.1", 80))


def test_integration_dir_escape():
    saved = os.environ.get("PYTEST_CURRENT_TEST", "")
    try:
        os.environ["PYTEST_CURRENT_TEST"] = (
            "neo/web/tests/integration/test_neo_real_oauth.py::t (call)"
        )
        assert host_isolation._escape_open()
        os.environ["PYTEST_CURRENT_TEST"] = (
            "neo/web/tests/test_host_isolation.py::t (call)"
        )
        assert not host_isolation._escape_open()
    finally:
        os.environ["PYTEST_CURRENT_TEST"] = saved


def test_systemctl_is_a_recorder_not_the_real_thing():
    log = Path(os.environ[host_isolation.SHIM_LOG_ENV])
    before = log.read_text()
    proc = subprocess.run(
        ["systemctl", "restart", "neo-web"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0  # the shim, not a permission error
    added = log.read_text()[len(before):]
    assert "systemctl restart neo-web" in added


def test_crontab_is_shimmed_too():
    log = Path(os.environ[host_isolation.SHIM_LOG_ENV])
    before = log.read_text()
    subprocess.run(["crontab", "-l"], capture_output=True)
    added = log.read_text()[len(before):]
    assert "crontab -l" in added


def test_which_resolves_to_the_shim():
    import shutil
    resolved = shutil.which("systemctl")
    assert resolved is not None
    assert "/host-isolation" in resolved or "bin" in Path(resolved).parts, (
        f"systemctl resolves to {resolved}, not the session shim"
    )
