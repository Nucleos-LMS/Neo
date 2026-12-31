"""Drata compliance app (record: neo/domain/app_records/drata.json)."""
from __future__ import annotations

SLUG = "drata"


def validate_key(key: str) -> tuple[bool, str]:
    """Ask a path that needs a key: the API's root answers 200 to anybody.

    Reject only a clear refusal. Another code (a path that has moved) says
    nothing about the key, so it must not turn a good one away."""
    from neo.core import integrations_registry as reg

    status, body = reg._http_get_with_auth(
        "https://public-api.drata.com/public/controls?limit=1",
        headers=reg.auth_header_for("bearer", key))
    if reg._is_edge_block(status, body):
        return (True, "stored (Drata's CDN blocked the check, key not verified)")
    if status in (401, 403):
        return (False, reg._safe_error(status, body))
    if 200 <= status < 300:
        return (True, "")
    return (True, f"stored (verification returned {status})")
