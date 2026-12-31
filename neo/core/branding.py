"""The assistant's user-visible name.

The product is Neo; each org may call its assistant something else through
the ``assistant_name`` org_config key (H1). Prompt text and user-facing
strings in neo/core are written with the product name and pass through
:func:`apply_brand` on the way out, so a rename is a setting, not an edit.

Internal identifiers (ECHO_* env vars, echo_* modules,
the echo@ mailbox local part, DRAFT_CARD marker values) are NOT touched:
the substitution only matches the bare capitalised word.
"""
from __future__ import annotations

import re
from neo.core.config import env_get

PRODUCT_NAME = "Neo"

# The bare word only: not part of a path, host, identifier or hyphenated name
# ("X-Neo-Turn", "neo/core", "Neo.app"), but a trailing hyphen is prose
# ("Neo-voiced").
_WORD = re.compile(r"(?<![\w/.@-])" + PRODUCT_NAME + r"(?![\w/@]|\.\w)")
_ARTICLE = re.compile(r"\b([Aa]n?)(\s+)(?=" + PRODUCT_NAME + r"(?![\w/@]|\.\w))")


def assistant_name() -> str:
    """The org's persona name; PRODUCT_NAME when unset or unreadable."""
    try:
        from neo.core import org_config
        name = (org_config.get("assistant_name") or "").strip()
    except Exception:  # noqa: BLE001 — a name lookup must never break a prompt
        name = ""
    return name or PRODUCT_NAME


def apply_brand(text: str, name: str | None = None) -> str:
    """Replace the bare product name in ``text`` with the org's persona name."""
    if not text:
        return text
    name = (name or assistant_name()).strip() or PRODUCT_NAME
    if name == PRODUCT_NAME:
        return text
    # "a Neo-voiced" must become "an Echo-voiced": fix the indefinite article
    # in front of the name when the persona starts with a vowel (or back).
    art = "an" if name[:1].lower() in "aeiou" else "a"
    text = _ARTICLE.sub(lambda m: (art.capitalize() if m.group(1)[0].isupper()
                                   else art) + m.group(2), text)
    return _WORD.sub(name, text)


def primary_email() -> str:
    """The org's primary (super admin) email, lowercased; "" when unset."""
    try:
        from neo.core import org_config
        e = org_config.primary_user_email() or ""
    except Exception:  # noqa: BLE001 - never break a caller over a lookup
        import os
        e = env_get("NEO_PRIMARY_USER") or ""
    return e.strip().lower()


def owner_label(default: str = "the user") -> str:
    """Display name for the legacy single-user owner: the capitalised first
    token of the primary email's local part ("jane.doe@x" -> "Jane"), else
    ``default``. Used where old rows carry no author."""
    local = primary_email().split("@", 1)[0]
    first = local.replace("_", ".").split(".", 1)[0]
    return first.capitalize() if first else default
