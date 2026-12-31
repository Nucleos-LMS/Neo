"""systemd unit names -- one table, by role.

Code that starts, stops, restarts or inspects one of OUR units names it by
ROLE, so the names live in one place:

    from neo.core.units import unit
    subprocess.run(["sudo", "-n", "systemctl", "restart", unit("sessions")])

(No install ships a sudo rule for that call: the administrator has to add one.)

The unit files themselves are templates in ``neo/install/units`` (core) and
``neo/install/units/optional`` (opt-in), rendered by ``neo/install/install.sh``.
Per-app units (``neo-app-<slug>*``) are generated at runtime by
``neo.domain.app_service`` and are not in this table.
"""
from __future__ import annotations

import os
from pathlib import Path

# role -> unit name, WITHOUT the ".service" suffix.
UNIT_NAMES: dict[str, str] = {
    "web":            "neo-web",
    # Zero-downtime promotions: a second copy of the web app on
    # WEB_STANDBY_PORT that serves ONLY while the web unit restarts. Never
    # enabled at boot; see web_standby_unit_text() and tools/install_web_standby.sh.
    "web-standby":    "neo-web-standby",
    "sessions":       "neo-sessions",
    "slack":          "neo-slack",
    "email-poll":     "neo-email-poll",
    "email-send":     "neo-email-send",
    "email-watchdog": "neo-email-watchdog",
    "triage":         "neo-triage",
    "usage-report":   "neo-usage-report",
    "voice":          "neo-voice",
    "voice-tunnel":   "neo-voice-tunnel",
    "monitor":        "neo-monitor",
    "readai-sync":    "neo-readai-sync",
    "github-token":   "neo-github-token",
    "disk-reaper":    "neo-disk-reaper",
    "updater":        "neo-updater",
}

# ONE TABLE, TWO READERS (prod crash). The promotion
# engine loads THIS FILE from disk while it runs, right after it fast-forwards
# the deploy branch, so the engine reading it can be OLDER than the file. The
# engines shipped before the purge index the table directly and unpack every
# row as a pair (new_web, _alt = mod.UNITS["web"]). Given a bare string that
# raised "too many values to unpack", AFTER the fast-forward and BEFORE any
# restart, which left prod half-promoted. So UNITS keeps the pair shape, both
# members the one name. Code in THIS tree never indexes UNITS: it calls
# unit() / role_of(), which exist with the same meaning in every version.
UNITS: dict[str, tuple[str, str]] = {role: (name, name) for role, name in UNIT_NAMES.items()}

SYSTEMD_DIR = Path(os.environ.get("NEO_SYSTEMD_DIR", "/etc/systemd/system"))


def unit(role: str) -> str:
    """The unit name for ``role`` (KeyError for an unknown role)."""
    return UNIT_NAMES[role]


def installed(role: str) -> bool:
    """True when ``role``'s unit file is present in SYSTEMD_DIR."""
    return (SYSTEMD_DIR / f"{UNIT_NAMES[role]}.service").exists()


def role_of(name: str) -> str | None:
    """Reverse lookup: the role a unit name (with or without ``.service`` /
    ``.timer``) belongs to, or None for a unit that is not ours."""
    for suf in (".service", ".timer"):
        if name.endswith(suf):
            name = name[: -len(suf)]
    for role, n in UNIT_NAMES.items():
        if name == n:
            return role
    return None


# --- zero-downtime web cutover ----------------------------------
# nginx reaches the web app through ONE upstream with the standby as a
# `backup` server. While the web unit restarts its port refuses connections,
# and nginx moves every new request to the standby instead of answering 502.
# The upstream exists only once tools/install_web_standby.sh (root, once per
# box) has written WEB_UPSTREAM_CONF; until then every generator keeps
# emitting the plain 127.0.0.1:<port> target, so `nginx -t` stays green on a
# box that has not been migrated.
WEB_UPSTREAM_NAME = "neo_web"
WEB_PRIMARY_PORT = 8443
WEB_STANDBY_PORT = 8444
WEB_UPSTREAM_CONF = Path(os.environ.get(
    "NEO_WEB_UPSTREAM_CONF", "/etc/nginx/conf.d/neo-web-upstream.conf"))


def web_proxy_target(default: str = f"127.0.0.1:{WEB_PRIMARY_PORT}") -> str:
    """What nginx should proxy_pass to for the web app (no scheme):
    the cutover upstream once installed, else ``default``."""
    try:
        if WEB_UPSTREAM_CONF.is_file() and WEB_UPSTREAM_NAME in WEB_UPSTREAM_CONF.read_text():
            return WEB_UPSTREAM_NAME
    except OSError:
        pass
    return default


def web_standby_unit_text(web_unit_text: str, *, source: str,
                          port: int = WEB_STANDBY_PORT) -> str:
    """The standby unit, rendered from the INSTALLED web unit so its user,
    tree, venv, EnvironmentFile and VULCAN_ENV (staging stays staging) match
    byte for byte. What changes, and why:
      * the port + NEO_WEB_STANDBY=1 ride on ExecStart via /usr/bin/env, so an
        EnvironmentFile that happens to set VULCAN_PORT cannot override them
        (EnvironmentFile beats Environment=; argv beats both);
      * no ExecStartPost (postdeploy smoke is about the primary);
      * Restart=no and no [Install]: the standby exists only for a cutover —
        the promotion engine starts it and stops it, nothing else does;
      * memory guards are restated so a box-local web unit without them
        still gets them."""
    import re
    out: list[str] = []
    section = ""
    for line in web_unit_text.splitlines():
        st = line.strip()
        if st.startswith("[") and st.endswith("]"):
            section = st
            if section == "[Install]":
                continue
        if section == "[Install]":
            continue
        if re.match(r"^(ExecStartPost|Restart|RestartSec|TimeoutStopSec|"
                    r"OOMScoreAdjust|MemoryHigh|MemoryMax)=", st):
            continue
        if st.startswith("Description="):
            line = line.rstrip() + " [STANDBY: serves only during a promotion cutover]"
        elif st.startswith("ExecStart="):
            cmd = st[len("ExecStart="):]
            line = (f"ExecStart=/usr/bin/env VULCAN_PORT={int(port)} "
                    f"NEO_WEB_STANDBY=1 {cmd}")
        elif re.match(r"^Environment=VULCAN_PORT=", st):
            line = f"Environment=VULCAN_PORT={int(port)}"
        out.append(line)
        if section == "[Service]" and st.startswith("Type="):
            out += ["Restart=no", "TimeoutStopSec=60", "OOMScoreAdjust=-600",
                    "MemoryHigh=6G", "MemoryMax=10G"]
    body = "\n".join(out).rstrip("\n") + "\n"
    if "Restart=no" not in body:
        raise ValueError(f"{source}: no Type= line in [Service]; refusing to guess")
    return (f"# Rendered by tools/install_web_standby.sh from {source}\n"
            "# Zero-downtime promotions. Not enabled at boot.\n" + body)



def main(argv: list[str]) -> int:
    """``python3 neo/core/units.py <role>...`` prints the unit per role (shell
    scripts use this so the table stays in ONE place); ``--pairs`` prints
    "<role> <unit>" rows; ``--render-standby <file>`` prints the standby unit
    rendered from an installed web unit."""
    import sys
    if len(argv) == 2 and argv[0] == "--render-standby":
        sys.stdout.write(web_standby_unit_text(Path(argv[1]).read_text(), source=argv[1]))
        return 0
    if argv == ["--pairs"]:
        for role, name in UNIT_NAMES.items():
            print(role, name)
        return 0
    try:
        print(" ".join(unit(r) for r in argv))
    except KeyError as e:
        print(f"unknown role {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    import sys
    raise SystemExit(main(sys.argv[1:]))
