"""Install the Neo Teams app into every team in the org (path B).

Prereq: the M365 Graph token must carry BOTH delegated scopes (admin-consented
in Entra, then re-login):
  * AppCatalog.Read.All
  * TeamsAppInstallation.ReadWriteForTeam.All

Run:  python3 tools/teams_install_all.py            # dry run (lists only)
      python3 tools/teams_install_all.py --apply    # actually install

Idempotent: skips teams that already have Neo installed.
"""
from __future__ import annotations

import sys
import urllib.parse
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from neo.domain.ms_graph import GraphClient  # noqa: E402

APP_NAME = "Echo"


def _find_catalog_app_id(g: GraphClient) -> str | None:
    """The org-catalog teamsApp id for Neo (NOT the bot app id)."""
    # $filter values contain spaces/quotes — must be percent-encoded or the
    # urllib request rejects the URL ("URL can't contain control characters").
    flt = urllib.parse.quote(f"displayName eq '{APP_NAME}'", safe="")
    res = g._graph_call(
        "GET",
        f"appCatalogs/teamsApps?$filter={flt}",
    )
    for app in (res or {}).get("value", []):
        if app.get("displayName") == APP_NAME:
            return app.get("id")
    return None


def _all_teams(g: GraphClient) -> list[dict]:
    teams, url = [], "teams?$select=id,displayName&$top=100"
    while url:
        res = g._graph_call("GET", url)
        teams.extend(res.get("value", []))
        url = res.get("@odata.nextLink")
    return teams


def _already_installed(g: GraphClient, team_id: str, app_id: str) -> bool:
    flt = urllib.parse.quote(f"teamsApp/id eq '{app_id}'", safe="")
    res = g._graph_call(
        "GET",
        f"teams/{team_id}/installedApps?$expand=teamsApp&$filter={flt}",
    )
    return bool((res or {}).get("value"))


def main() -> int:
    apply = "--apply" in sys.argv
    g = GraphClient()

    app_id = _find_catalog_app_id(g)
    if not app_id:
        print(f"FAILED: '{APP_NAME}' not found in the org app catalog. "
              "Upload it in the Teams admin center first.")
        return 1
    print(f"Neo catalog app id: {app_id}")

    teams = _all_teams(g)
    print(f"Found {len(teams)} teams.\n")

    installed = skipped = failed = 0
    for t in teams:
        tid = t["id"]
        name = t.get("displayName", tid)
        try:
            if _already_installed(g, tid, app_id):
                print(f"  = {name}: already has Neo")
                skipped += 1
                continue
            if not apply:
                print(f"  + {name}: WOULD install (dry run)")
                continue
            g._graph_call(
                "POST",
                f"teams/{tid}/installedApps",
                json_body={
                    "teamsApp@odata.bind":
                        f"https://graph.microsoft.com/v1.0/appCatalogs/teamsApps/{app_id}"
                },
            )
            print(f"  ✓ {name}: installed")
            installed += 1
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {name}: {e}")
            failed += 1

    print(f"\nDone. installed={installed} skipped={skipped} failed={failed}"
          + ("" if apply else "  (dry run — re-run with --apply)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
