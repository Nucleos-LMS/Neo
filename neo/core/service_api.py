"""What a service's own module says about it, for neo/domain/app_sends.py.

A shipped wrapper (neo/domain/<slug>.py or <slug>_app.py) that needs more than
"a key and an address" sets ``SERVICE_API = ServiceApi(...)``. An app that is
only a record needs none: its record has the address and the key style. A record
can not set any of this, so it can not call its own writes harmless.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable


def own_address(url: Any, default: str, domain: str, error: type[Exception]) -> str:
    """The address a key goes to: ``default``, or ``url`` from a stored file when it is the
    provider's own. Such a file can hold what a card put there, so any other host is refused."""
    url = str(url or default).rstrip("/")
    host = re.match(r"https://([a-z0-9.-]+)(?::443)?(?:/|$)", url, re.I)
    if not host or not ("." + host[1].lower()).endswith("." + domain):
        raise error(f"the stored address {url[:80]!r} is not one of {domain}; the key is not sent there")
    return url


@dataclass(repr=False)
class Session:
    """One person's opened connection. Lives inside the service only."""
    display: str
    base: str                                   # https://host/prefix, no trailing slash
    headers: dict[str, str]                     # with the key
    secrets: tuple[str, ...]                    # never in anything given back
    facts: dict[str, Any] = field(default_factory=dict)     # no secrets; "app.info"
    public_only: bool = False                   # a typed address: never into our own network

    def __getstate__(self):
        raise TypeError("a session holds a key and is not serialisable")


@dataclass(frozen=True)
class ServiceApi:
    #: (person, account label or None) -> Session. Raises when not connected.
    open: Callable[[str, "str | None"], Session]
    #: (method, path, json) -> True for a call that only reads.
    only_reads: Callable[[str, str, Any], bool] = lambda method, path, body: method in ("GET", "HEAD")
    #: Paths (regex, matched from the start) whose GET answer holds a key.
    gives_keys: str = ""
    #: (get, method, path, json) -> [(label, text)] naming what the ids stand for.
    describe: Callable[..., list[tuple[str, str]]] = lambda get, method, path, body: []
    #: (person, account label or None) -> True when a refused key was renewed.
    renew: Callable[[str, "str | None"], bool] | None = None
    #: (session, "owner/repo") -> (https address, header line) for git.
    git: Callable[[Session, str], tuple[str, str]] | None = None
