"""Google Workspace Admin: the capability plugin for the ``google_admin`` app.

Its connection is still a committed registry row (the connect route is
``/auth/google/connect/google_admin``, which a record cannot carry), so this
plugin is resolved through that row (see ``neo.core.app_plugins``). The core
asks for what only this app can do through three hooks, never by importing it:

  * ``directory()``    the org's people list (typeahead, contact migration)
  * ``read_org()``     the sign-in log, for an app allowed to read it
  * ``executor()``     the org-unit / device operations an app action may name

Hook names differ from the submodules (client, ops) on purpose:
importing a submodule would replace a same-named hook.
"""
from __future__ import annotations

SLUG = "google_admin"


def directory():
    from neo.core.app_capabilities import Directory
    from .client import GoogleAdminClient

    return Directory(source="google_directory",
                     list_users=lambda user: GoogleAdminClient(user=user).list_users())


def read_org(path: str, params: dict, *, person: str):
    """The sign-in log (Reports API), one page as Google returns it. Nothing
    else of the Admin SDK can be read by an app (``neo.domain.app_reads``)."""
    from .client import GoogleAdminClient

    if path != "/admin/reports/v1/activity/users/all/applications/login":
        raise ValueError("only the sign-in log can be read here")
    keep = {k: v for k, v in params.items()
            if k in ("startTime", "endTime", "maxResults", "pageToken", "eventName")}
    return GoogleAdminClient(user=person).reports().activities().list(
        userKey="all", applicationName="login", **keep).execute()


def executor():
    """The operations module an app record names as ``"executor": "google_admin"``."""
    from . import ops

    return ops
