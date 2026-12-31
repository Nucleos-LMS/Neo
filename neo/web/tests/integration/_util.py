"""Shared helpers for Neo web Layer-2 integration tests.

The web app's external dependency is the OAuth identity provider (Google OIDC).
These tests exercise the real provider: the live discovery document, the
real authorize-redirect construction, and — when a test refresh token is
provisioned — a real token exchange + userinfo lookup against a throwaway
Google account.

Credentials read from the instance env file (neo.core.paths.env_file()),
falling back to os.environ. Skips cleanly when the relevant credential is absent.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[3]


def load_real_env() -> dict[str, str]:
    try:
        from dotenv import dotenv_values
    except Exception:  # pragma: no cover
        return {}
    from neo.core import paths
    return {k: v for k, v in (dotenv_values(paths.env_file()) or {}).items()
            if v is not None}


def real_value(name: str) -> str:
    return load_real_env().get(name) or os.environ.get(name, "")


def require(name: str) -> str:
    val = real_value(name)
    if not val:
        pytest.skip(f"{name} not configured; skipping live Neo OAuth test")
    return val
