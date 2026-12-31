"""The web app — custom web UI for Neo (the owner's frontend for Claude Code on the VPS).

V1 scope: read-only proof of stack — login (Google/M365 OIDC) + /tasks card
list rendered from the existing SQLite state.db via `neo.core.storage.Store`.

V2+ layers on interactive reply, browser PTY tabs, voice notification popups.
"""
from __future__ import annotations

__all__ = ["create_app"]


def create_app(*args, **kwargs):
    """Lazy import so `import neo.web` doesn't pull FastAPI for callers that
    only want module metadata."""
    from .app import create_app as _create_app  # noqa: WPS433
    return _create_app(*args, **kwargs)
