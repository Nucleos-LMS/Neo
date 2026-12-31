"""Metabase analytics app (record: neo/domain/app_records/metabase.json).

The client lives in ``client.py``; import it as
``from neo.domain.app_plugins.metabase import client``.
No plugin hook may be named ``client`` (it would shadow the submodule).
"""
SLUG = "metabase"


def analytics_query(database_id: int, sql: str) -> dict:
    """The ``app_capabilities.analytics_query`` capability: read-only SQL
    against one site database -> ``{"columns": [...], "rows": [[...], ...]}``."""
    from .client import run_native_query

    return run_native_query(database_id, sql)


def service_api():
    """How the service calls it for a turn (neo/domain/app_sends.py)."""
    from .client import SERVICE_API

    return SERVICE_API
