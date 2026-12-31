"""App and engine sandboxes reach only their own proxy, not every loopback
service.

HARDENING allowed 127.0.0.0/8, so a script in the apps-user sandbox could
open the web app on 127.0.0.1:8443, the brokers and every service app's
sidecar. Each run now binds its proxy (and CDP relay) on a fresh address in
127.88.0.0/16 and the unit's IPAddressAllow is that /32 only. Services bind
127.0.0.1 specifically, so they are not reachable at the sandbox address.

Paths are relative to this file: the promotion gate runs the suite in a
detached worktree.
"""
from __future__ import annotations

import ipaddress
import socket
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.domain import app_runner as rn  # noqa: E402
from neo.domain import app_egress_proxy as pxy  # noqa: E402


def test_sandbox_addresses_are_fresh_and_never_the_host_loopback():
    seen = {rn.sandbox_addr() for _ in range(200)}
    assert len(seen) > 150
    for a in seen:
        ip = ipaddress.ip_address(a)
        assert ip in rn.SANDBOX_LOOPBACK_NET and a != "127.0.0.1" and not a.endswith(".0")


def test_props_narrow_loopback_to_the_proxy_alone():
    props = rn.sandbox_net_props("http://127.88.9.10:4321")
    allow = [p for p in props if p.startswith("IPAddressAllow=")]
    assert allow == ["IPAddressAllow=127.88.9.10/32"]
    assert "IPAddressDeny=any" in props
    # the shared list is untouched for the service tier
    assert "IPAddressAllow=127.0.0.0/8 ::1" in rn.HARDENING


@pytest.mark.parametrize("url", ["http://127.0.0.1:5", "http://localhost:5", "http://10.0.0.1:5",
                                 "http://127.0.0.2:5", "", "http://[::1]:5"])
def test_props_fail_closed_on_a_proxy_not_on_a_sandbox_address(url):
    with pytest.raises(ValueError):
        rn.sandbox_net_props(url)


def test_a_service_on_host_loopback_is_not_reachable_at_the_sandbox_address():
    """The premise the narrowing rests on, measured: a listener bound to
    127.0.0.1 (as every Neo service is) refuses a connection aimed at the
    run's sandbox address, while the run's own proxy answers there."""
    svc = socket.socket()
    svc.bind(("127.0.0.1", 0))
    svc.listen()
    port = svc.getsockname()[1]
    addr = rn.sandbox_addr()
    try:
        with pytest.raises(OSError):
            socket.create_connection((addr, port), timeout=2).close()
        with pxy.EgressProxy({"example.com"}, host=addr) as p:
            assert p.url.startswith(f"http://{addr}:")
            host, pport = p.url[len("http://"):].rsplit(":", 1)
            socket.create_connection((host, int(pport)), timeout=2).close()
            assert rn.sandbox_net_props(p.url)[-1] == f"IPAddressAllow={addr}/32"
    finally:
        svc.close()
