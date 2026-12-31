"""Where this instance lives on the web — the ONE place code asks.

Every absolute link, OAuth redirect, per-app origin and proxy vhost used to
spell out the original deployment's hostname. Those values are org settings
now (`public_base_url`, `apps_base_domain`, `domain_feed_host`,
`domain_legacy_hosts`); this module reads them. Every function returns ""
(or an empty list) when unconfigured — a relative link or a disabled
feature, never another organisation's host.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import unicodedata
from urllib.parse import unquote, urlsplit

from neo.core import org_config

log = logging.getLogger(__name__)

try:  # the org_keys loader merges these at import; keep working without it
    from neo.core.org_keys.W4 import KEYS as _W4_KEYS

    for _k, _spec in _W4_KEYS.items():
        org_config.REGISTRY.setdefault(_k, _spec)
except Exception:  # noqa: BLE001 — a settings shim must never break import
    pass


def _get(key: str) -> str:
    try:
        return str(org_config.get(key) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _hostname(raw: str) -> str:
    """'https://Foo.Example.org/x' / 'foo.example.org.' -> 'foo.example.org'."""
    s = (raw or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "//" + s
    try:
        h = urlsplit(s).hostname or ""
    except ValueError:
        return ""
    return h.rstrip(".").lower()


def base_url() -> str:
    """https://<public host> with no trailing slash; "" when unconfigured."""
    try:
        return (org_config.public_base_url() or "").strip().rstrip("/")
    except Exception:  # noqa: BLE001
        return ""


def url(path: str = "") -> str:
    """base_url() + path; a bare relative path when no base is configured."""
    if path and not path.startswith("/"):
        path = "/" + path
    return f"{base_url()}{path}"


def host() -> str:
    """The public hostname (no scheme/port); ""."""
    return _hostname(base_url())


def apps_base_domain() -> str:
    env = (os.environ.get("NEO_APPS_BASE_DOMAIN") or "").strip()
    return _hostname(env or _get("apps_base_domain"))


def apps_host_template() -> str:
    """'{slug}.<apps domain>' — env ECHO_APPS_HOST_TEMPLATE / NEO_APPS_HOST_TEMPLATE
    first (verbatim), then `{slug}.` + apps_base_domain, else "" (app UIs off)."""
    for name in ("NEO_APPS_HOST_TEMPLATE", "ECHO_APPS_HOST_TEMPLATE"):
        v = (os.environ.get(name) or "").strip()
        if v:
            return v
    dom = apps_base_domain()
    return f"{{slug}}.{dom}" if dom else ""


def app_origin(slug: str) -> str:
    """https://<slug-with-dashes>.<apps domain>; "" when app UIs are off."""
    tpl = apps_host_template()
    s = (slug or "").strip().lower().replace("_", "-")
    if not tpl or "{slug}" not in tpl or not s:
        return ""
    return "https://" + tpl.replace("{slug}", s)


def feed_host() -> str:
    env = (os.environ.get("NEO_FEED_HOST") or "").strip()
    return _hostname(env or _get("domain_feed_host"))


def legacy_hosts() -> list[str]:
    """Old hostnames still answered (APIs) and 301'd (pages); [] when none."""
    raw = (os.environ.get("NEO_LEGACY_HOSTS") or "").strip() or _get("domain_legacy_hosts")
    out: list[str] = []
    for part in raw.split(","):
        h = _hostname(part)
        if h and h not in out and h != host():
            out.append(h)
    return out


def canonical_links(text: str) -> str:
    """Rewrite links to a LEGACY hostname so they point at the public base URL.

    Agents copy URLs from saved skills, notes and old threads, so a reply can
    name the instance's old host long after the move; the user then lands on
    the old host (a redirect at best, a stale cookie jar or no session at
    worst). Only an exact legacy host is rewritten, with its path, query and
    fragment kept. Subdomains (app hosts like ``x.apps.<legacy>``) are
    different services with their own certificates and are left alone, as is
    a bare hostname with no scheme. No-op when no base URL or no legacy host
    is configured, and never raises: a reply must never be lost to this.
    """
    if not text or "://" not in text:
        return text
    try:
        base = base_url()
        olds = legacy_hosts()
    except Exception:  # noqa: BLE001
        return text
    if not base or not olds:
        return text
    import re
    pat = re.compile(
        r"https?://(?:" + "|".join(re.escape(h) for h in olds) + r")(?::\d+)?"
        r"(?=[/?#\s)\]\"'<>.,;!]|$)",
        re.IGNORECASE,
    )

    def _sub(m: "re.Match[str]") -> str:
        # "https://old.example.org.evil.example": the '.' lookahead matched
        # but the host continues; only a sentence-ending dot qualifies.
        end = m.end()
        if end < len(m.string) and m.string[end] == "." and end + 1 < len(m.string) \
                and (m.string[end + 1].isalnum() or m.string[end + 1] == "-"):
            return m.group(0)
        return base
    return pat.sub(_sub, text)


# --------------------------------------------------------------------------
# "Is this address Neo itself?" (what a leased browser script may not open)
# --------------------------------------------------------------------------

_LOOPBACK = ("localhost", "ip6-localhost", "ip6-loopback")
_WRAPPERS = ("view-source:", "blob:", "filesystem:")


class SettingsUnreadable(RuntimeError):
    """The org settings cannot be read, so Neo's own address is not known."""


def neo_hosts(strict: bool = False) -> set[str]:
    """Every configured hostname that answers as Neo's own site: the public
    one and its aliases, the old ones, the feed one and NEO_ALLOWED_ORIGINS.
    Loopback is not listed; ``is_neo_host`` adds it. The per-app hosts (``<slug>.<apps
    domain>``) are left out on purpose: they serve an app's own page and hold
    no Neo session. ``strict``: raise when the settings cannot be read, where
    an address missing from this list would let something through."""
    if strict and not org_config.readable():
        raise SettingsUnreadable("Neo's settings cannot be read, so its own address is not known")
    out = {host(), feed_host(), *legacy_hosts(), *alias_hosts()}
    out |= {_hostname(p) for p in (os.environ.get("NEO_ALLOWED_ORIGINS") or "").split(",")}
    # The spelling a browser ends up with (xn--...): callers compare text.
    return {h for h in map(_clean_host, out) if h}


_told: set[str] = set()                 # wrong alias settings already in the log


def alias_hosts() -> set[str]:
    """The hostnames in the alias settings, however they were typed.
    public_origins() drops one without https://, with a path, in quotes or in
    non-ASCII letters, yet that name still answers. Both places count: a
    variable holding only a comma must not hide the stored setting. A bare word
    without a dot is a slip of the pen (``https://neo.example, com``): taken as
    a name it would close every .com site to every app, so it is left out and
    the log says so. ``http://neo:8000`` is a name on a local network."""
    out: set[str] = set()
    for raw in ((os.environ.get("VULCAN_PUBLIC_URL_ALIASES") or ""), _get("public_origin_aliases")):
        for part in re.split(r"[,;|\s\"'<>()]+", raw):
            p = _seen(part)
            if not re.match(r"(?i)(?:https?:/*)?\[[0-9a-f:.]+\]", p):
                p = p.strip("[]")
            p = re.sub(r"(?i)^(?:https?:[/\\]*|https?//+|/+)", "", p)
            h = _clean_host(_hostname(re.split(r"[/\\?#]", p)[0]))
            if "*" in h:                            # not a form any setting takes
                h = ""
            if "." in h or ":" in h or h and re.match(r"(?i)https?:", _seen(part).lstrip("[")):
                out.add(h)
            elif p and part not in _told:
                _told.add(part)
                log.warning("Neo's other addresses (VULCAN_PUBLIC_URL_ALIASES or the "
                            "public_origin_aliases setting): %r is not an address and is "
                            "left out. Write them like https://neo.example.org, with "
                            "commas between.", part)
    return out


# Characters a browser drops from a hostname, or that show as nothing: the ones
# that are neither control (C*) nor space (Z*) characters by category.
_UNSEEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0"
                     "\U000e0100-\U000e01ef]")
_NOT_IN_A_HOST = frozenset(" #/:<>?@[\\]^|%")


def _seen(s: str) -> str:
    return _UNSEEN.sub("", "".join(c for c in s if unicodedata.category(c)[0] not in "CZ"))


def _read_host(raw: str) -> tuple[str, bool]:
    """(the hostname the way a browser ends up with it, can it be trusted).

    Percent escapes, wide letters and dots, case, the trailing dot and the
    punycode spelling do not make another host. Characters that cannot be seen
    are taken out, so Neo is still recognised, but a name that held one, or
    anything else no real hostname holds, is not trusted: a browser may read
    it another way than this does."""
    s = unquote(raw or "")
    wide = unicodedata.normalize("NFKC", s)
    h = _seen(unicodedata.normalize("NFKC", _seen(s)))
    ok = _seen(s) == s and _seen(wide) == wide
    if h.startswith("[") or h.endswith("]"):
        h = h.strip("[]").lower()
        try:
            return h, ok and ipaddress.ip_address(h).version == 6 and "%" not in h
        except ValueError:
            return h, False
    h = h.replace("\u3002", ".").rstrip(".").lower()
    ok = ok and not _NOT_IN_A_HOST & set(h)
    if not h.isascii():
        try:
            h = h.encode("idna").decode("ascii").lower()
        except UnicodeError:
            ok = False
    return h, ok


def _clean_host(raw: str) -> str:
    return _read_host(raw)[0]


def _ip(h: str):
    """The IP address ``h`` is, in any spelling a browser takes (127.1, 0x7f.1,
    2130706433, ::ffff:127.0.0.1), else None."""
    try:
        ip = ipaddress.ip_address(socket.inet_aton(h))
    except (OSError, ValueError):
        try:
            ip = ipaddress.ip_address(h.split("%")[0])
        except ValueError:
            return None
    return getattr(ip, "ipv4_mapped", None) or ip


def is_neo_host(name: str, hosts: set[str] | None = None) -> bool:
    """``hosts``: ``neo_hosts()`` read earlier, for a caller that asks often."""
    h = _clean_host(name)
    if not h:
        return False
    names = {_clean_host(x) for x in (neo_hosts() if hosts is None else hosts)}
    if h in _LOOPBACK or h.endswith(".localhost") or h in names:
        return True
    ip = _ip(h)
    return ip is not None and (ip.is_loopback or ip.is_unspecified
                               or ip in {_ip(n) for n in names})


def _unwrapped(url: str) -> str:
    """The address as a browser reads it, without view-source: and the like."""
    blank = "".join(map(chr, range(33)))
    s = re.sub(r"[\t\r\n]", "", str(url or "")).strip(blank)
    while w := next((w for w in _WRAPPERS if s.lower().startswith(w)), ""):
        s = s[len(w):].lstrip(blank)
    return s


def local_address(url: str) -> bool:
    """Does ``url`` name a file on the computer the browser runs on? The PDF
    viewer's own address (an extension's) has the file's in it."""
    return bool(re.match(r"(?i)(?:file|externalfile|content):|chrome-extension:.*\bfile:",
                         _unwrapped(url)))


def browser_own_address(url: str) -> bool:
    """Does ``url`` name one of the browser's own pages, however it is spelled?"""
    return bool(re.match(r"(?i)(?:chrome(?:-(?:untrusted|search|error|native|distiller))?|"
                         r"devtools)\s*:", _unwrapped(url)))


def privileged_page(url: str) -> bool:
    """Does a page at ``url`` have rights a website has not? Not the page of a
    failed load, nor the browser's PDF viewer: neither shows more than the site."""
    s = _unwrapped(url)
    return bool(browser_own_address(s) or re.match(r"(?i)chrome-extension:", s)) and not re.match(
        r"(?i)chrome-error:|chrome-extension:/*mhjfbmdgcfjbbpaeojofohoefgiehjai/", s)


def neo_address(url: str, hosts: set[str] | None = None) -> str:
    """'neo' when ``url`` is a page of Neo itself, 'unreadable' when it is a
    web address whose host cannot be told, '' for anything else."""
    s = _unwrapped(url)
    m = re.match(r"(?i)(https?|wss?|ftp):[/\\]*", s)
    if not m:
        return ""                           # about:, data:, chrome:, a bare word
    rest = re.split(r"[/\\?#]", s[m.end():], maxsplit=1)[0].rsplit("@", 1)[-1]
    name = rest[:rest.find("]") + 1] if rest.startswith("[") else rest.split(":", 1)[0]
    if is_neo_host(name, hosts):
        return "neo"
    h, ok = _read_host(name)
    return "" if h and ok else "unreadable"
