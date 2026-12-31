"""A Read.AI token written by the OAuth callback must be readable by Neo.

Alex reconnected Read.AI, the portal said "connected", the token
landed fresh on disk with a live refresh token — and every lookup still failed.
The callback (running as root inside the web unit) chmod'd the token 0600, which
sets the credentials-dir ACL mask to `---` and renders the inherited
`user:<service user>:r--` entry `#effective:---`. Every reader of that token — the
Slack channel, the session worker, spawned agents — runs as the service user, not root, so the
grant was valid and unreadable, and the wrapper reported it as disconnected.

Read.AI was the lone outlier: the Microsoft, Google and GitHub callbacks in
this same package all write 0640.
"""
from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

READAI_SRC = REPO / "neo" / "domain" / "app_plugins" / "readai" / "connect.py"


@pytest.fixture()
def readai_module():
    from neo.domain.app_plugins.readai import connect as readai

    return readai


def test_grant_service_read_leaves_the_file_group_readable(readai_module, tmp_path):
    token = tmp_path / "readai_token.json"
    token.write_text("{}")
    token.chmod(0o600)

    readai_module._grant_service_read(token)

    assert stat.S_IMODE(token.stat().st_mode) == 0o640, (
        "0600 zeroes the ACL mask, so the inherited user:<svc>:r-- entry goes "
        "#effective:--- and the service user cannot read its own token"
    )


def test_grant_service_read_handles_several_paths_and_a_missing_one(
    readai_module, tmp_path
):
    token = tmp_path / "readai_token.json"
    flag = tmp_path / "readai_enabled.flag"
    for p in (token, flag):
        p.write_text("")
        p.chmod(0o600)

    # A vanished path must not break the grant for the others: the callback
    # persists token + flag together and neither is worth a 500.
    readai_module._grant_service_read(token, tmp_path / "gone.json", flag)

    assert stat.S_IMODE(token.stat().st_mode) == 0o640
    assert stat.S_IMODE(flag.stat().st_mode) == 0o640


def test_service_user_comes_from_config(readai_module):
    from neo.core import paths
    assert readai_module.SERVICE_USER, "an empty user makes that setfacl a silent no-op"
    from neo.core.config import setting
    assert readai_module.SERVICE_USER in (setting("SERVICE_USER", ""), paths.service_user())


def test_callback_never_writes_the_token_0600():
    src = READAI_SRC.read_text()
    assert "chmod(0o600)" not in src, (
        "a 0600 token is unreadable by the service user that has to read it"
    )
    assert "0o600" not in src, "no credential this callback writes wants 0600"


def test_callback_does_not_shell_out_to_setfacl_with_os_system():
    src = READAI_SRC.read_text()
    assert "os.system(" not in src, (
        "use the guarded subprocess.run form the sibling callbacks use; "
        "os.system swallows the failure and interpolates paths into a shell"
    )
