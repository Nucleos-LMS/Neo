"""Per-turn metadata Neo declares: which tools/apps it used + a one-line
summary. Neo appends machine tags to its reply:

    [TOOLS: gmail, clickup, calendar]
    [SUMMARY: Drafting the Q3 renewal email to the partner team]

``extract`` pulls those out and returns the cleaned reply (tags stripped) for
display. ``chips`` turns the stored tool keys into {key,label,icon_url} for the
UI, reusing the federated org-logo pipeline so each app shows its real logo.
"""
from __future__ import annotations


# Canonical app key -> (label, logo domain, alias substrings the model might use).
KNOWN_APPS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "gmail":    ("Gmail", "gmail.com", ("gmail", "google mail")),
    "outlook":  ("Outlook", "outlook.com", ("outlook", "m365 mail", "exchange", "ms mail")),
    "calendar": ("Calendar", "calendar.google.com", ("calendar", "gcal", "google calendar", "outlook calendar")),
    "slack":    ("Slack", "slack.com", ("slack",)),
    "clickup":  ("ClickUp", "clickup.com", ("clickup",)),
    "notion":   ("Notion", "notion.so", ("notion",)),
    "drive":    ("Drive", "drive.google.com", ("google drive", "gdrive", "drive")),
    "sharepoint": ("SharePoint", "sharepoint.com", ("sharepoint", "onedrive")),
    "hubspot":  ("HubSpot", "hubspot.com", ("hubspot",)),
    "github":   ("GitHub", "github.com", ("github",)),
    "drata":    ("Drata", "drata.com", ("drata",)),
    "quickbooks": ("QuickBooks", "quickbooks.intuit.com", ("quickbooks", "qbo", "intuit")),
    "salesforce": ("Salesforce", "salesforce.com", ("salesforce", "sfdc")),
    "teams":    ("Teams", "microsoft.com", ("microsoft teams", "ms teams")),
}


def _add_app_tools() -> None:
    try:
        from neo.core import app_prompts
        for key, row in app_prompts.known_tools().items():
            KNOWN_APPS.setdefault(key, row)
    except Exception:  # noqa: BLE001 — a chip must never break a reply
        pass


_add_app_tools()

# The trailer itself is parsed in ONE place, neo.core.turn_trailer: only the
# metadata lines at the END of a reply count, never the same syntax mid-prose,
# in a code span or in a fenced block (a reply that
# explained the trailer in inline code got "…" stored as the thread title).
from neo.core import turn_trailer as _trailer


def blocked_reason(text: str) -> str | None:
    """The decision the trailing BLOCKED line names, or None."""
    r = _trailer.split(text or "")[1].get("BLOCKED")
    if not r:
        return None
    r = " ".join(r.split()).strip()
    return r[:200] or None


def _clean_title(raw: str | None) -> str | None:
    """Sanitize a model-emitted title: strip wrapping quotes / trailing
    punctuation, collapse whitespace, cap length. Returns None if empty or
    if nothing is left that names anything (no letter or digit: "…", "-")."""
    if not raw:
        return None
    t = " ".join(raw.split()).strip().strip('"').strip("'").rstrip(".").strip()
    if not _trailer.has_meaning(t):
        return None
    return t[:80]


def _normalize(token: str) -> str | None:
    t = token.strip().lower()
    if not t:
        return None
    if t in KNOWN_APPS:
        return t
    for key, (_label, _dom, aliases) in KNOWN_APPS.items():
        if any(a in t for a in aliases):
            return key
    return None


def extract(text: str) -> tuple[str, list[str], str | None, str | None]:
    """Return (clean_text, tool_keys, summary, title). The trailing metadata
    lines are stripped from text; the same syntax anywhere else is prose and
    stays. ``title`` is the concise thread name from the trailing title line
    (None if there was none, or it named nothing: keep the existing one)."""
    if not text:
        return "", [], None, None
    clean, meta = _trailer.split(text)
    # Every surface (web, Slack, Teams, email, session worker) cleans a reply
    # here, so this is the one place a link to the OLD hostname is moved to the
    # current one before anyone sees or sends it.
    from neo.core.public_urls import canonical_links
    clean = canonical_links(clean)
    tools: list[str] = []
    for raw in (meta.get("TOOLS") or "").split(","):
        key = _normalize(raw)
        if key and key not in tools:
            tools.append(key)
    summary = meta.get("SUMMARY")
    if summary is not None and not _trailer.has_meaning(summary):
        summary = None
    title = _clean_title(meta.get("TITLE"))
    return clean, tools, summary, title


def chips(store, tools_json) -> list[dict]:
    """tools_used (JSON array of app keys, or an already-parsed list) ->
    [{key,label,icon_url}] for the UI. icon_url is a URL ref to the cacheable
    /api/logo endpoint — NOT an embedded data URI — so the payload stays small
    and the browser caches each logo once. ``store`` is unused now (kept for
    call-site compatibility)."""
    import json

    keys = tools_json
    if isinstance(keys, str):
        try:
            keys = json.loads(keys) if keys else []
        except Exception:  # noqa: BLE001
            keys = []
    if not isinstance(keys, list):
        keys = []
    out = []
    for k in keys:
        meta = KNOWN_APPS.get(k)
        if not meta:
            continue
        label, domain, _ = meta
        out.append({"key": k, "label": label, "icon_url": f"/api/logo/{domain}"})
    return out
