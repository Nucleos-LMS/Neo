"""Org settings for the instance's public DOMAIN layout (workstream W4).

`public_base_url` itself is a core key (org_config). These are the hosts
around it: per-app UI origins, the release-feed host, and hostnames a
moved instance still answers on. All default to "" — an unconfigured
install serves no app subdomains, no feed host and no legacy redirect,
and never another organisation's hostname.
"""

KEYS = {
    "apps_base_domain": (
        str, "",
        "Parent domain for per-app UI origins: an app is served at "
        "https://<slug>.<apps_base_domain>/ (e.g. apps.neo.example.org). "
        "Empty = app UIs off unless NEO_APPS_HOST_TEMPLATE is set.",
        True,
    ),
    "domain_legacy_hosts": (
        str, "",
        "Comma-separated OLD hostnames this instance used to live on. The "
        "proxy 301s browser page loads there to public_base_url and keeps "
        "serving APIs, webhooks, OAuth callbacks and the desktop bridge.",
        True,
    ),
    "domain_feed_host": (
        str, "",
        "Hostname that serves ONLY the release feed (/api/neo/feed/v1/...), "
        "e.g. updates.neo.example.org. Empty = no separate feed host.",
        True,
    ),
}
