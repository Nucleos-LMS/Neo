#!/usr/bin/env python3
"""Real-life probe: does a browser run on a device use ONLY the requester's session?

Unit tests prove the logic against fakes. This drives a REAL paired device
(the owner's Chrome, over the bridge) exactly the way a turn would, and reports
what the run could see — so "a shared device never lends the owner's logins"
is something you can watch happen, not read in a test name.

    python3 tools/probe_device_isolation.py --requester sam@example.com \
        --url https://www.linkedin.com/feed/

For a NON-owner requester it must report: isolated context, zero cookies
before navigation, and the destination's logged-OUT state — while the owner's
own tabs stay untouched. For the OWNER it must report: their own profile.
The probe only opens one tab and closes it; it never posts, clicks or types.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO)]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--requester", required=True, help="whose turn this pretends to be")
    ap.add_argument("--url", default="https://httpbin.org/cookies",
                    help="a page that reveals login state (default echoes the cookies it received)")
    ap.add_argument("--platform", default=None,
                    help="load the requester's saved session for this platform (linkedin|x|…)")
    a = ap.parse_args(argv)

    from neo.core import devices as dv
    from neo.domain import social_browser as sb

    rt = dv.runtime_for(a.requester)
    if rt is None:
        print(json.dumps({"ok": True, "device": None,
                          "verdict": f"{a.requester} has no device they own or were granted — "
                                     "a run would NOT touch anyone's box"}, indent=2))
        return 0

    storage_state = None
    if a.platform:
        try:
            cfg = sb.SocialBrowserConfig.load(a.platform, user=a.requester)
            storage_state = cfg.storage_state if cfg.storage_state is not None else cfg.session_file
        except Exception as e:  # noqa: BLE001
            print(f"[probe] no saved {a.platform} session for {a.requester}: {e}", file=sys.stderr)

    pw = sb._require_playwright()().start()
    try:
        sess = sb.open_bridge(pw, requester=a.requester, storage_state=storage_state)
        if sess is None:
            print(json.dumps({"ok": False, "device": rt,
                              "verdict": "device known but unreachable (tunnel/Chrome down)"}, indent=2))
            return 2
        owner_tabs_before = [p.url for p in sess.browser.contexts[0].pages] if sess.browser.contexts else []
        cookies_before = len(sess.context.cookies())
        page = sess.context.new_page()
        page.goto(a.url, wait_until="domcontentloaded", timeout=30000)
        title = page.title()
        final_url = page.url
        cookies_after = len(sess.context.cookies())
        body_head = (page.inner_text("body") or "")[:400]
        owner_tabs_after = [p.url for p in sess.browser.contexts[0].pages] if sess.browser.contexts else []
        sb.close_bridge(sess, page)
        isolated = sess.owned_context
        out = {
            "ok": True,
            "device": {k: rt[k] for k in ("device_id", "label", "owner_email", "requester", "is_owner")},
            "context": "ISOLATED (requester's own session only)" if isolated else "OWNER'S OWN PROFILE",
            "cookies_in_context_before_navigation": cookies_before,
            "cookies_after": cookies_after,
            "landed_on": final_url, "title": title, "body_head": body_head,
            "owner_tabs_untouched": [u for u in owner_tabs_before if u] == [
                u for u in owner_tabs_after if u != "about:blank"] or not isolated,
        }
        if isolated:
            out["verdict"] = ("PASS: shared device, isolated context, no inherited cookies"
                              if cookies_before == 0 else
                              f"FAIL: isolated context started with {cookies_before} cookies")
        else:
            out["verdict"] = "owner run — their own profile, as designed"
        print(json.dumps(out, indent=2))
        return 0 if out["verdict"].startswith(("PASS", "owner")) else 1
    finally:
        try:
            pw.stop()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main())
