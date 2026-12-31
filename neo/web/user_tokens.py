"""Flag-gated per-user OAuth token-path resolver (multi-tenant-DESIGN §3).

The actual per-user path layout already exists in ``neo/core/connections.py``
(``PRIMARY_USER`` → legacy flat files, everyone else →
``credentials/users/<email>/<token_file>``). This module is the thin gate in
front of it: it decides WHICH identity is passed to ``connections`` based on
``VULCAN_MULTI_USER``.

The invariant that guarantees OFF == today:

  flag OFF  → identity is always None → connections resolves the LEGACY flat
              files (the owner's existing ``oauth_tokens.json`` / ``ms_graph_token.json``).
  flag ON, requester is primary (owner@) → same legacy flat files (the
              ``is_primary`` short-circuit in ``connections.token_path``).
  flag ON, requester is someone else → ``credentials/users/<email>/<file>``.

This module NEVER moves, renames, copies, or writes any token file — it only
computes paths. (Persisting tokens at OAuth-callback time stays in
``routes/auth.py``, which already namespaces non-primary users correctly.)
"""
from __future__ import annotations

from pathlib import Path

from .flags import multi_user_enabled


def _connections():
    """Import neo.core.connections lazily (keeps it out of module load)."""
    from neo.core import connections  # type: ignore
    return connections


def resolve_identity(requesting_email: str | None) -> str | None:
    """The identity to pass down to ``connections`` given the flag.

    Flag OFF → always None (→ legacy/primary files). Flag ON → the requester's
    email (None requester still maps to primary, exactly as connections does
    for an unknown/None identity)."""
    if not multi_user_enabled():
        return None
    return (requesting_email or "").strip().lower() or None


def token_path_for(requesting_email: str | None, conn_slug: str) -> Path:
    """Resolve the token file path for ``conn_slug`` for the requesting user.

    Flag OFF → the owner's existing global/legacy file (byte-identical to today).
    Flag ON → the requester's per-user file (primary still maps to legacy)."""
    conn = _connections()
    return conn.token_path(resolve_identity(requesting_email), conn_slug)


def flag_path_for(requesting_email: str | None, conn_slug: str) -> Path | None:
    """Resolve the enable-flag path for ``conn_slug`` for the requesting user.

    Same gating semantics as ``token_path_for``."""
    conn = _connections()
    return conn.flag_path(resolve_identity(requesting_email), conn_slug)


def resolve_connection_for(requesting_email: str | None, conn_slug: str):
    """Full own/borrowed/none resolution for the requesting user.

    Flag OFF → identity is None, so this resolves to the primary's own
    connection (legacy files) with no borrowing — identical to today. Flag ON
    → delegates to ``connections.resolve_connection`` which models own (free)
    vs borrowed (approval-gated) vs none."""
    conn = _connections()
    return conn.resolve_connection(resolve_identity(requesting_email), conn_slug)
