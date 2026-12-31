"""HubSpot CRM app (record: neo/domain/app_records/hubspot.json)."""
SLUG = "hubspot"


def validate_key(key: str) -> tuple[bool, str]:
    from neo.core import integrations_registry as reg

    return reg.check_key("https://api.hubapi.com/crm/v3/owners?limit=1", "bearer", key)


def contact_source():
    from neo.core.app_capabilities import ContactSource

    from . import contacts

    return ContactSource(
        source=SLUG, label="HubSpot", order=30,
        connected=lambda viewer: contacts.api_key(viewer) is not None,
        lookup=contacts.lookup, profile_link=contacts.profile_link,
        # Its people-search is not built; the settings toggle has always been
        # offered, so it stays.
        search=lambda query, viewer: [])
