"""Checks the connected-app details an admin pastes into the setup wizard."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse

from neo.core import net_reach

# WHY THIS ISN'T THE GENERIC OAUTH VALIDATOR.
# Two things the generic one cannot do:
#
#  1. It drops every field but client_id/client_secret/redirect_uri. An org on
#     a My Domain needs ``login_base`` in the client file —
#     connect.py reads it for BOTH the authorize URL and the token endpoint —
#     so the wizard could never produce a working config for such an org no
#     matter what the admin typed.
#  2. ``login_base`` decides where ``client_secret`` is POSTed at token
#     exchange. An unvalidated host is a credential-exfiltration primitive, so
#     the host is ALLOWLISTED to Salesforce's own login hosts rather than
#     merely required to be https.

# login.salesforce.com (prod), test.salesforce.com (sandbox), or an org's own
# My Domain: <org>.my.salesforce.com / <org>--<sandbox>.sandbox.my.salesforce.com.
_SHARED_HOSTS = ("login.salesforce.com", "test.salesforce.com")
_MY_DOMAIN_RE = re.compile(
    r"^[a-z0-9][a-z0-9.-]*\.my\.salesforce\.com$"
)
# Consumer Keys have long started with "3MVG9". That's a convention, not a
# documented contract, so it earns a note and never an error.
_CONSUMER_KEY_HINT = "3MVG9"


def _login_base(raw: str) -> tuple[str, str | None]:
    """Normalize a My Domain to ``https://<host>``.

    Returns ``(login_base, error)``; ``("", None)`` means "not supplied —
    fall back to login.salesforce.com". Accepts a bare host or a full URL.
    """
    val = (raw or "").strip().rstrip("/")
    if not val:
        return "", None
    if "://" not in val:
        val = "https://" + val
    parsed = urllib.parse.urlsplit(val)
    if parsed.scheme != "https":
        return "", "login_base must be https."
    host = (parsed.hostname or "").lower()
    if parsed.path or parsed.query or parsed.fragment:
        return "", (
            "login_base must be just the host (e.g. "
            "https://acme.my.salesforce.com), with no path."
        )
    if host not in _SHARED_HOSTS and not _MY_DOMAIN_RE.match(host):
        return "", (
            f"login_base host {host!r} is not a Salesforce login host. Use "
            "login.salesforce.com, test.salesforce.com, or your My Domain "
            "(<org>.my.salesforce.com). Neo POSTs the Consumer Secret to "
            "this host, so it is allowlisted."
        )
    return f"https://{host}", None


def check(fields: dict, origin: str) -> tuple[dict | None, list[str], list[str]]:
    errors: list[str] = []
    notes: list[str] = []
    client_id = str(fields.get("client_id") or "").strip()
    client_secret = str(fields.get("client_secret") or "").strip()
    redirect_uri = str(fields.get("redirect_uri") or "").strip() or (
        f"{origin}/auth/salesforce/callback"
    )
    login_base, lb_err = _login_base(str(fields.get("login_base") or ""))
    if lb_err:
        errors.append(lb_err)

    if len(client_id) < 20:
        errors.append(
            "client_id looks too short for a Consumer Key (Setup → App "
            "Manager → your Connected App → View → Manage Consumer Details)."
        )
    elif not client_id.startswith(_CONSUMER_KEY_HINT):
        notes.append(
            "Heads up: Salesforce Consumer Keys usually start with "
            f"{_CONSUMER_KEY_HINT} — double-check you pasted the Consumer "
            "Key and not the Consumer Secret."
        )
    if len(client_secret) < 20:
        errors.append("client_secret looks too short for a Consumer Secret.")
    if not redirect_uri.startswith("https://") or not redirect_uri.endswith(
        "/auth/salesforce/callback"
    ):
        errors.append(
            "redirect_uri must be https and end with "
            "/auth/salesforce/callback, matching the Connected App's "
            "Callback URL exactly."
        )
    if errors:
        return None, errors, notes

    # Live, no-side-effect ping: Salesforce serves OIDC discovery on every
    # login host, so this proves the My Domain actually exists and shows the
    # endpoints the flow will use. A host that resolves and serves but has no
    # discovery doc is NOT Salesforce — that one is an error. Anything else
    # (egress blocked, timeout) is a note, same as the Slack/Google paths:
    # a network blip must not block provisioning.
    probe = login_base or f"https://{_SHARED_HOSTS[0]}"
    try:
        with net_reach.urlopen(
            f"{probe}/.well-known/openid-configuration", timeout=10
        ) as resp:
            disco = json.loads(resp.read().decode())
        notes.append(
            "Salesforce discovery doc fetched from "
            f"{disco.get('issuer') or probe} (authorize "
            f"{disco.get('authorization_endpoint')})."
        )
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, [
                f"{probe} served no Salesforce discovery document (404) — "
                "check the My Domain spelling."
            ], notes
        notes.append(f"discovery doc returned HTTP {e.code} — saved without "
                     "a live check.")
    except Exception as e:  # noqa: BLE001 — network failure != bad creds
        notes.append(f"discovery doc unreachable ({e}) — saved without a "
                     "live check.")

    if not login_base:
        notes.append(
            "No login_base set — Neo will authorize against "
            "login.salesforce.com. If your org uses a My Domain, save again "
            "with it or the flow can bounce."
        )
    # Exactly the keys connect.py reads. login_base is
    # omitted rather than blanked so the route's `or DEFAULT_LOGIN_BASE`
    # fallback stays the single source of the default.
    blob = {
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
    }
    if login_base:
        blob["login_base"] = login_base
    return blob, errors, notes
