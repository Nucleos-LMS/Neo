"""Microsoft 365: what an app may read, as a person or as the organisation.

``read_org`` answers three things and nothing else: messages of the one mailbox
the record names, the risky-users list, and the sign-in log.
"""
from __future__ import annotations

import re
import urllib.parse

SLUG = "ms_graph"

_MAILBOX = re.compile(r"/users/[^/]+/(messages|mailFolders/[^/]+/messages)(/[^/]+)?")
_DIRECTORY = ("/identityProtection/riskyUsers", "/auditLogs/signIns")


def _url(path: str, params: dict) -> str:
    # Always a path on Graph's own address: the client sends its key to
    # whatever absolute address it is given.
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("not a Graph path")
    return path + ("?" + urllib.parse.urlencode(params, doseq=True, quote_via=urllib.parse.quote)
                   if params else "")


def read(person: str, path: str, params: dict):
    from neo.domain.ms_graph import client_for

    if not path.startswith("/me/"):
        raise ValueError("only your own account (/me/...) can be read here")
    client = client_for(person)
    if client is None:
        raise RuntimeError("Microsoft 365 is not connected for you")
    return client._graph_call("GET", _url(path, params))


def read_org(path: str, params: dict, *, person: str):
    from neo.domain import ms_graph

    if path in _DIRECTORY:
        client = ms_graph.admin_client()
    elif _MAILBOX.fullmatch(path):
        client = ms_graph.GraphAppOnlyClient()
    else:
        raise ValueError("not something an app can read as the organisation")
    return client._graph_call("GET", _url(path, params))
