"""Slack's half of the org setup screen (neo/domain/org_setup.py): ask Slack
about the keys an admin pasted, before anything is saved."""
from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.parse
import urllib.request

from neo.domain.org_setup import Checked

API = "https://slack.com/api/"
WORKSPACE_SETTING = "slack_workspace"
UNIT = "neo-slack"

UNREACHABLE = ("Neo could not reach Slack to check the keys. Nothing was changed. "
               "Try again in a minute.")

_WHY = {
    "invalid_auth": "Slack does not know this key. Copy it again from Slack.",
    "not_authed": "Slack does not know this key. Copy it again from Slack.",
    "token_revoked": "this key was revoked in Slack. Install the app to your workspace again "
                     "and copy the new key.",
    "token_expired": "this key has expired. Make a new one in Slack.",
    "account_inactive": "the Slack app behind this key was removed from its workspace. "
                        "Install it again and copy the new key.",
    "org_login_required": "your Slack organization is being moved, Slack says to try later.",
    "not_allowed_token_type": "Slack does not accept this kind of key here.",
    "missing_scope": "this key is missing a permission.",
}


class _Unreachable(Exception):
    pass


def _call(method: str, token: str = "", form: dict | None = None) -> dict:
    """One Web API call. The key travels in the header or body, never the URL."""
    from neo.core import public_http
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        API + method, data=urllib.parse.urlencode(form or {}).encode(),
        headers=headers, method="POST")
    try:
        with public_http.open_same_host(req, timeout=10) as r:
            out = json.loads(r.read().decode())
    except Exception:  # noqa: BLE001 -- HTTP 429/5xx, network, not JSON
        raise _Unreachable() from None
    if not isinstance(out, dict):
        raise _Unreachable()
    if out.get("error") in ("ratelimited", "internal_error", "fatal_error",
                            "service_unavailable", "request_timeout"):
        raise _Unreachable()
    return out


def _why(err: object) -> str:
    code = re.sub(r"[^a-z0-9_]", "", str(err or ""))[:60]
    return _WHY.get(code) or f"Slack refused it ({code or 'no reason given'})."


def _slot() -> str:
    """The Slack app of this install the screen is about. Two can be saved
    during a move to a new Slack app; then it is the one that sends."""
    from neo.channels.slack import apps
    have = [n for n in apps.APPS if apps._raw(n, "bot") or apps._raw(n, "app")]
    if not have:
        off = os.environ.get("NEO_SLACK_DISABLE_ECHO", "").lower() in ("1", "true", "yes")
        return apps.NEO if off else apps.ECHO
    if len(have) == 1:
        return have[0]
    live = [n for n in have if apps.token_verdict(apps._raw(n, "bot")) is not False]
    out = apps.outbound_app()
    pool = live or have
    return out if out in pool else pool[0]


def org_key_secrets() -> dict[str, str]:
    from neo.channels.slack import apps
    from neo.domain import app_credentials
    if _slot() == apps.NEO:
        return {"bot": apps.NEO_BOT_SECRET, "app": apps.NEO_APP_SECRET}
    return {c: app_credentials.org_secret_name("slack", c) for c in ("bot", "app")}


def org_key_values() -> dict[str, str]:
    from neo.channels.slack import apps
    slot = _slot()
    return {c: apps._raw(slot, c) for c in ("bot", "app")}


def _known_workspace(now_bot: str) -> tuple[str, str]:
    """(id, name) of the workspace this Neo is set up in; ("", "") unknown."""
    if now_bot:
        try:
            r = _call("auth.test", now_bot)
            if r.get("ok") and r.get("team_id"):
                return str(r["team_id"]), str(r.get("team") or r["team_id"])
        except _Unreachable:
            pass
    from neo.core import org_config
    tid, _, name = str(org_config.get(WORKSPACE_SETTING) or "").partition("|")
    return tid, name or tid


def check_org_keys(new: dict[str, str], now: dict[str, str], client: dict[str, str],
                   allow_other_workspace: bool = False) -> Checked:
    out = Checked()
    try:
        _check(new, now, client, allow_other_workspace, out)
    except _Unreachable:
        out.errors = [UNREACHABLE]
    return out


def _check(new, now, client, allow_other, out: Checked) -> None:
    bot, app = new.get("bot", ""), new.get("app", "")
    me: dict = {}
    if bot or app:
        use = bot or now.get("bot") or ""
        if use:
            me = _call("auth.test", use)
        if use and not me.get("ok"):
            out.errors.append(
                f"Bot User OAuth Token: {_why(me.get('error'))}" if bot else
                "The Bot User OAuth Token saved here does not work any more: "
                f"{_why(me.get('error'))} Fill it in too.")
        elif me.get("ok"):
            out.facts.update(workspace=str(me.get("team") or ""), bot=str(me.get("user") or ""),
                             team_id=str(me.get("team_id") or ""))
    if app:
        r = _call("apps.connections.open", app)
        if not r.get("ok"):
            why = ("it needs the scope connections:write. Make a new App-Level Token with it."
                   if r.get("error") == "missing_scope" else _why(r.get("error")))
            out.errors.append(f"App-Level Token: {why}")
    elif bot and now.get("app") and not out.errors:
        r = _call("apps.connections.open", now["app"])
        if not r.get("ok"):
            out.errors.append("The App-Level Token saved here does not work any more: "
                              f"{_why(r.get('error'))} Fill it in too.")
    if client:
        r = _call("oauth.v2.access", form={
            "client_id": client["client_id"], "client_secret": client["client_secret"],
            "code": "neo-setup-check"})
        err = r.get("error")
        if err == "invalid_client_id":
            out.errors.append("Client ID: Slack does not know this Client ID. Copy it again.")
        elif err == "bad_client_secret":
            out.errors.append("Client Secret: this secret does not belong to that Client ID. "
                              "Copy both again from the same Slack app.")
        elif err != "invalid_code":   # the made-up code is the one thing refused
            out.notes.append("Slack did not confirm the Client ID and Client Secret. "
                             "The first Connect will show whether they are right.")
    if out.errors:
        return
    # The bot and the app-level token must be one Slack app: with two, Neo
    # would hear nothing of what people write to the bot.
    both = app or now.get("app") or ""
    if me.get("ok") and me.get("bot_id") and both:
        m = re.match(r"^xapp-\d+-(A[A-Z0-9]+)-", both)
        info = _call("bots.info", bot or now.get("bot") or "", {"bot": str(me["bot_id"])})
        bid = str(((info.get("bot") or {}) if info.get("ok") else {}).get("app_id") or "")
        if m and bid and m.group(1) != bid:
            out.errors.append(
                "The Bot User OAuth Token and the App-Level Token belong to two different "
                "Slack apps. " + ("Copy both from the same app." if bot and app else
                                  "Fill in both, from the same app."))
            return
        if not (m and bid):
            out.notes.append("Neo could not check that both tokens are from the same Slack app. "
                             "If the bot does not answer, copy both again from one app.")
    if bot:
        tid, name = _known_workspace(now.get("bot") or "")
        if not tid and now.get("bot"):
            out.notes.append("The key saved before does not work any more, so Neo could not "
                             "check that this one is for the same workspace.")
        if tid and out.facts["team_id"] and tid != out.facts["team_id"]:
            if not allow_other:
                out.other_workspace = {"from": name, "to": out.facts["workspace"]}
                out.errors.append(
                    f"This key is for the Slack workspace {out.facts['workspace']}, but Neo is "
                    f"set up in {name}.")


def service_on() -> bool | None:
    """Is the Slack service of this server running? None = cannot tell."""
    try:
        r = subprocess.run(["systemctl", "is-active", f"{UNIT}.service"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    state = r.stdout.strip()
    if state in ("active", "activating", "reloading"):
        return True
    return False if state in ("inactive", "failed", "unknown", "deactivating") else None


def service_installed() -> bool:
    try:
        r = subprocess.run(["systemctl", "show", "-p", "LoadState", "--value",
                            f"{UNIT}.service"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True
    return r.stdout.strip() != "not-found"


def org_keys_saved(checked: Checked, by: str) -> str:
    tid = checked.facts.get("team_id")
    if tid:
        from neo.core import org_config
        name = (checked.facts.get("workspace") or "").replace("|", " ")[:200]
        org_config.set(WORKSPACE_SETTING, f"{tid}|{name}", by=by)
    now = org_key_values()
    if not (now.get("bot") and now.get("app")):
        return "The Neo bot starts once both the bot token and the app-level token are saved."
    if not tid:       # only the sign-in client changed: nothing for the bot
        return ""
    on = service_on()
    if on:
        return "The Neo bot in Slack switches to these keys by itself within about a minute."
    if on is False and not service_installed():
        return ("The keys are saved, but this server has no Slack service yet, so the bot will "
                "not answer. Whoever runs the server adds it by running Neo's installer again.")
    if on is False:
        return ("The keys are saved, but the Slack service of this server is not running, so the "
                "bot will not answer yet. Whoever runs the server turns it on once: "
                f"sudo systemctl enable --now {UNIT}")
    return ("The Neo bot in Slack switches to these keys within about a minute, if the Slack "
            f"service ({UNIT}) is running on this server.")
