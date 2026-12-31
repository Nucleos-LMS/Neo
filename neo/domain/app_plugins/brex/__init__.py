"""Brex cards and spend app (record: neo/domain/app_records/brex.json).

The client lives in ``client.py``; import it as
``from neo.domain.app_plugins.brex import client``.
No plugin hook may be named ``client`` (it would shadow the submodule).
"""
SLUG = "brex"


def validate_key(key: str) -> tuple[bool, str]:
    from neo.core import integrations_registry as reg

    return reg.check_key("https://platform.brexapis.com/v2/users/me", "bearer", key)


def service_api():
    """How the service calls it for a turn (neo/domain/app_sends.py)."""
    from .client import SERVICE_API

    return SERVICE_API
