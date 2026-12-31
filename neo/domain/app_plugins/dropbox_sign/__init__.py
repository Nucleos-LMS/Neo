"""Dropbox Sign e-signature app (record: neo/domain/app_records/dropbox_sign.json)."""
SLUG = "dropbox_sign"


def validate_key(key: str) -> tuple[bool, str]:
    from neo.core import integrations_registry as reg

    return reg.check_key("https://api.hellosign.com/v3/account", "basic_key", key)
