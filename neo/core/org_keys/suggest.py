"""Org setting behind Settings > Updates > "Suggest this to Neo"."""
KEYS = {
    "upstream_repo": (str, "", "Where Neo's open-source code lives on GitHub, as "
                      "owner/name. A change made on this server can be suggested "
                      "there. Empty = suggesting is off.", True),
}
