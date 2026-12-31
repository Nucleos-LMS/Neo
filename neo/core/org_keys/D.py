"""Org settings for the static-site layer (swarm 3, workstream D).

Org-specific static sites used to live in the product tree under
the tracked static dir and were served at ``/static/<dir>/``. They are runtime
apps now (org_apps kind="app", files in app_ui). These keys are the DATA that
keeps such an org's old public URLs working, and a fresh install leaves them
all empty:

* nothing is served publicly from the apps layer;
* an old ``/static/<dir>/`` URL that is no longer in the tree is a plain 404;
* the public site-form endpoint knows no forms and so sends no mail.

All three hold JSON in a string, because org_config has no structured types.
A value that does not parse is treated as empty, never as an error, so a typo
in Settings can't take the web server down.
"""

KEYS = {
    "legacy_static_redirects": (
        str, "{}",
        'JSON object mapping an OLD /static/ path prefix to where it lives now, '
        'e.g. {"/static/brochure/": "brochure_app"}. A value is either an app '
        "slug (the request 301s to that app's public origin, or to its sign-in "
        "launcher if the app is not public) or an absolute https:// URL. The "
        "rest of the path after the prefix is appended, and the longest prefix "
        "wins. Empty = old /static/ paths not in the tree are a 404.",
        True,
    ),
    "apps_public": (
        str, "{}",
        'JSON object of app UIs served to ANYONE, without sign-in, on the app\'s '
        'own subdomain: {"<slug>": ["<overflow slug>", ...]}. Only kind="app" '
        "records that are not archived qualify. The overflow slugs are extra "
        "file stores for a site larger than one app's caps. They must have the "
        "same owner, and a path missing from the app is looked up in them in "
        "order. A public visitor gets static files only: no token, no cookies "
        "and no app data API. Empty = no app is public.",
        True,
    ),
    "site_forms": (
        str, "{}",
        'JSON object of the public website forms that /api/site/form/<slug> '
        'accepts: {"<slug>": {"recipient": "team@example.com", "shape": '
        '"contact"|"lead", "label": "...", "subject": "...", "intro": "..."}}. '
        "The recipient is fixed per form, so the submitter never picks the "
        "destination. Empty = every form slug is an unknown_form 404.",
        True,
    ),
    "site_form_origins": (
        str, "",
        "Comma-separated browser origins allowed to POST the public website "
        "forms cross-origin, e.g. https://www.example.com. A leading '*.' "
        "allows that domain's subdomains (https://*.example.com). This "
        "instance's own origin and its app subdomains are always allowed.",
        True,
    ),
}


# These are JSON tables of org data, not prose: an org with a big old site
# (one entry per renamed page) outgrows the 2000-char default. Prod's redirect
# map at the move was ~6 KB.
MAX_LEN = {
    "legacy_static_redirects": 64000,
    "apps_public": 8000,
    "site_forms": 16000,
    "site_form_origins": 4000,
}
