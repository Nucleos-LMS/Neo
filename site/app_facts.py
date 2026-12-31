"""Print, as JSON, what the product itself lists: the apps, and the setup steps its own screens show.

Run by product_facts.py in an empty data folder, with a Python that has Neo's packages. No app is named
here: when a record is added, moved or dropped, the page follows."""
import json, sys
from neo.core import conn_providers, integrations_registry as reg
from neo.domain import org_apps
from neo.web import app_catalog
p = app_catalog.catalog_payload(reg.list_groups("sam@example.com"))
apps = [{"id": a["id"], "name": a["name"], "not_yet_tested": bool(a.get("not_yet_tested")), "description": a.get("description") or "",
         "slugs": [c["slug"] for c in a.get("connections") or []],
         "kinds": sorted({c["kind"] for c in a.get("connections") or []}),
         "modes": sorted({c.get("identity_mode") or "personal" for c in a.get("connections") or []})}
        for a in list(p["apps"]) + list(p["available"])]
steps = [{"id": q.id, "name": q.display, "steps": list(q.setup_steps), "console": q.console_url, "from": "provider"}
         for q in conn_providers.all_providers() if q.setup_steps]
# A shipped record can carry its own steps. The provider's win, because the admin screen shows those.
for a in apps:
    for s in a["slugs"]:
        spec = org_apps.get_spec(s) or {}
        su = ((spec.get("oauth") or {}).get("setup") or {}) if isinstance(spec, dict) else {}
        if su.get("steps") and s not in {x["id"] for x in steps}:
            steps.append({"id": s, "name": a["name"], "steps": su["steps"], "console": su.get("console_url") or "", "from": "record"})
json.dump({"apps": apps, "steps": steps}, sys.stdout)
