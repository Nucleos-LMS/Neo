"""EasyPost shipping app (record: neo/domain/app_records/easypost.json).

The client lives in ``client.py``; import it as
``from neo.domain.app_plugins.easypost import client``.
No plugin hook may be named ``client`` (it would shadow the submodule).
"""
SLUG = "easypost"


def validate_key(key: str) -> tuple[bool, str]:
    from neo.core import integrations_registry as reg

    return reg.check_key("https://api.easypost.com/v2/addresses", "basic_key", key)


def service_api():
    """How the service calls it for a turn (neo/domain/app_sends.py)."""
    from .client import SERVICE_API

    return SERVICE_API
