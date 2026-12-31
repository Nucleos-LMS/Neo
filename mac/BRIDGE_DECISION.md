# iMessage Bridge: BlueBubbles vs AppleScript — Tradeoff Analysis

**Author:** Neo iMessage worker
**Date:** 2026-05-03
**Decision needed:** Which bridge powers Neo's iMessage channel?
**Constraint:** Apple has no public iMessage API. Any solution requires a Mac running, signed in to iMessage with the owner's Apple ID.

---

## TL;DR

**Recommendation: BlueBubbles**, fronted by a Tailscale tunnel from the Neo server. AppleScript is the right answer for a 2-day prototype, the wrong answer for production. Sendblue/Loop/etc. are eliminated by the security model — the owner's Apple ID credentials and message content would leave their device through a third party.

---

## Option A — BlueBubbles

### 1. What it is
[BlueBubbles](https://bluebubbles.app) is an open-source (Apache 2.0) Mac server + cross-platform clients that bridges iMessage. The Mac server is an Electron app that:
- Reads `~/Library/Messages/chat.db` (SQLite, the actual iMessage store) for inbound messages
- Uses a private AppleScript+Mach RPC layer to send messages through Messages.app
- Exposes a REST + WebSocket API (Socket.IO) for clients
- Supports a "Private API" addon (custom dylib injected into Messages.app via a small helper) that unlocks tapbacks, typing indicators, read receipts, and message effects

For Neo, we ignore the BlueBubbles mobile/web client and talk to the server's REST API directly from `neo/channels/imessage_runner.py`.

### 2. Setup time + complexity
**Rough estimate: 4–6 hours, end-to-end.**

| Step | Time |
|---|---|
| Install BlueBubbles Server.app on the owner's MacBook | 15 min |
| Sign in to iMessage; grant Full Disk Access + Accessibility + Automation perms | 15 min |
| Install Private API helper (optional but worth it) | 30 min |
| Tailscale on Mac + VPS, ACL-lock the BB port to the VPS only | 45 min |
| Generate API password, store in VPS-side credentials flag-file | 15 min |
| Write `neo/channels/imessage_runner.py` (poll + webhook receiver, mirror email_runner pattern) | 2–3 hr |
| OTP-confirm send path (reuse the SMS OTP code) | 1 hr |

### 3. Stability
**Good, with caveats.**
- BlueBubbles is actively maintained (releases every 4–8 weeks). Survives most point macOS updates, but major releases (e.g. macOS 27 next fall) typically break the Private API addon for 2–6 weeks until the maintainers patch the offset/symbol drift.
- chat.db read path is more stable than the send path — SQLite schema rarely changes.
- Auto-restart: BB ships a launchd plist (`com.bluebubbles.server.plist`), survives crashes and reboots. Add `KeepAlive=true` and `RunAtLoad=true`.
- Failure modes you will see: (a) iMessage signs the owner out after a password change → server can't send; (b) Messages.app needs a manual "Allow" click after macOS updates Accessibility/Automation prompts.

### 4. Cost
- **Software:** free (Apache 2.0).
- **Hardware:** the owner's existing MacBook. Must be powered on and on a network when Neo needs iMessage. A `caffeinate -dimsu` launchd job prevents sleep when on AC.
- **Ongoing:** $0. Tailscale free tier covers this (under 100 devices).

### 5. What the owner installs/configures
1. Download BlueBubbles Server `.dmg` from bluebubbles.app, drag to /Applications.
2. System Settings → Privacy & Security:
   - Full Disk Access → BlueBubbles Server
   - Accessibility → BlueBubbles Server
   - Automation → BlueBubbles Server → Messages allowed
3. Sign in to Messages.app with the Apple ID that owns the owner's iMessage handles.
4. In BB Server settings: set API password (random 32 chars, store in `<creds dir>/imessage_bluebubbles.flag`), enable REST API, enable Private API helper.
5. Install Tailscale.app, sign in to the Neo tailnet.
6. Disable App Nap for BB Server (`defaults write com.bluebubbles.server NSAppSleepDisabled -bool YES`).
7. Optional: dedicated low-power Mac mini ($600 used M1) to remove the laptop dependency. Strongly recommended if iMessage becomes load-bearing.

### 6. Network
**Tailscale, not ngrok or Cloudflare Tunnel.**
- ngrok: free tier rotates URLs, paid is $20/mo, and it terminates TLS at ngrok's edge — the owner's iMessage content would transit a third party. Reject.
- Cloudflare Tunnel: free, stable hostnames, but same third-party-edge concern. Acceptable but Tailscale is better.
- **Tailscale:** WireGuard mesh, end-to-end encrypted, no third-party plaintext. ACL the BB port (default 1234) so only the Neo server Tailscale node can reach it. Webhooks: BB Server pushes to `https://neo-server.<your-tailnet>.ts.net/imessage/webhook` over the tailnet.

### 7. Security
- **iMessage data leaves the owner's device only over the Tailscale tunnel to the Neo server** (which the owner controls). No third-party server.
- BlueBubbles itself does not phone home in default config. Disable telemetry in settings to be sure.
- Apple ID credentials never leave the Mac — BB authenticates via the already-signed-in Messages.app session, never sees the password.
- Threat model fit: equivalent to the existing Gmail runner — content lives on the owner's infra end to end. Matches the Neo security posture (per `SECURITY.md`).
- **Important:** add the BB API password to the credential flag-file system so spawned Claudes can't read it. Same allowlist/draft-default/OTP-to-send rules as SMS.

### 8. Group chats, read receipts, typing indicators
- **Group chats:** full read + send support, including naming and participant changes.
- **Read receipts:** send-side supported via Private API; receive-side visible in chat.db.
- **Typing indicators:** supported via Private API addon. Without the addon, neither sent nor received.
- **Tapbacks, replies, effects:** all supported with Private API.
- **Attachments:** images, video, audio all work; large attachments use Messages' built-in Mail Drop fallback.
- **SMS fallback (green bubbles):** only if the owner has an iPhone with Text Forwarding enabled to that Mac. Otherwise iMessage-only contacts only.

---

## Option B — Custom AppleScript

### 1. What it is
A pair of homegrown scripts on the owner's Mac:
- **Send:** `osascript` invoking `tell application "Messages" to send "..." to buddy "..."`. Driven by a Python wrapper that polls a queue file or HTTP endpoint.
- **Receive:** A launchd-scheduled script that tails `~/Library/Messages/chat.db` (SQLite) every N seconds, diffs against last-seen rowid, POSTs new messages to the Neo server.

### 2. Setup time + complexity
**Rough estimate: 8–14 hours for a working prototype, plus ongoing maintenance.**

You're rebuilding what BlueBubbles already does — chat.db schema parsing, attachment path resolution, group chat GUID mapping, AppleScript escaping (try sending a message with a backtick or a smart-quote and watch it shatter). Plus you have no Private API access without writing your own dylib injection, which is a multi-week project.

### 3. Stability
**Fragile.**
- AppleScript Messages send works on macOS 14, partially broken on 15, undocumented behavior on 26. Apple has been quietly removing AppleScript surface area in Messages.app for years.
- chat.db schema has changed in ~half of major macOS releases. You'd need to maintain compatibility layers.
- No community to absorb the breakage. Every macOS release is your problem alone.
- Auto-restart: launchd plist, same mechanism as BB, but failure modes are silent — AppleScript send returns success while the message sits in the outbox.

### 4. Cost
- **Software:** $0.
- **Maintenance:** unbudgeted but real. Plan on 4–8 hours per macOS major release.

### 5. What the owner installs/configures
- Same Privacy & Security grants (Full Disk Access for the chat.db reader, Automation for the AppleScript sender).
- Same Tailscale setup.
- Plus: ~300 lines of custom code the owner has to trust.

### 6. Network
Same as BlueBubbles: Tailscale to the VPS. No advantage either way.

### 7. Security
**Marginally better in one way, worse in another.**
- Better: smaller attack surface, no Electron app, no third-party Private API dylib injected into Messages.app.
- Worse: The owner is now the sole auditor of a custom bridge. BlueBubbles has thousands of users finding bugs.
- Net: a wash, slight edge to BB on the security-through-eyeballs axis.

### 8. Group chats, read receipts, typing indicators
- **Group chats:** sending requires looking up the chat GUID and using `tell application "Messages" to send X to chat id "iMessage;+;chat0000..."` — works but brittle. Receiving works via chat.db.
- **Read receipts:** receive only. Cannot send programmatically without Private API.
- **Typing indicators:** neither send nor receive. No public API.
- **Attachments:** painful. Send works for files on disk; receive requires path resolution from chat.db's `attachment` table.

---

## Side-by-side

| | BlueBubbles | AppleScript |
|---|---|---|
| Setup | 4–6 hr | 8–14 hr |
| Lines of code the owner owns | ~150 (client) | ~400 (full bridge) |
| Maintenance per macOS release | 0–2 hr (community patches) | 4–8 hr |
| Group chats | Full | Brittle |
| Typing indicators | Yes (Private API) | No |
| Read receipts (send) | Yes | No |
| Cost | $0 | $0 |
| Survives macOS 27 | Likely 4–6 wk lag | Unknown, likely breaks |
| Third-party data exposure | None (with Tailscale) | None (with Tailscale) |
| Bus factor | Active maintainer team | The owner only |

---

## Option C — Third-party services (Sendblue, Loop, Beeper Cloud, etc.)

| Service | Model | Cost | Verdict |
|---|---|---|---|
| Sendblue | They run Macs in their datacenter, you provide an Apple ID OR they assign one of theirs | $0.01–0.03/msg, $30+/mo | Reject |
| Loop / LoopMessage | Same model as Sendblue | Similar | Reject |
| Beeper Cloud | Bridges iMessage via their servers | $10/mo | Reject |

**Pros:** zero Mac to maintain, zero macOS-update risk, REST API in 30 minutes.

**Cons that disqualify all of them for Neo:**
1. **Apple ID + plaintext message content live on a third-party server.** The user's whole message history flows through their infra.
2. **Apple actively shuts these services down.** Beeper Mini was killed in 2023; Sendblue has had multi-week outages from Apple-side enforcement. Building a load-bearing channel on a service Apple is hostile to is a footgun.
3. **TOS violations.** All of these violate Apple's iMessage TOS. Account termination risk for the owner's personal Apple ID if they use their own.
4. **Conflicts with the Neo security model** (`SECURITY.md`) — credentials and content cannot leave the owner's controlled infrastructure.

The only scenario where third-party makes sense: The owner needs to send *outbound* messages to *new* numbers without a Mac, and is willing to use a service-owned Apple ID (so green-bubble SMS-over-iMessage to recipients). Not the use case here — the owner wants their own iMessage handle.

---

## Recommendation

**Build on BlueBubbles. Tailscale-only network. Mac mini in 6 months if iMessage becomes load-bearing.**

Phased plan:

**Phase 1 (this week, 1 day of work):**
1. Install BB Server on the owner's MacBook with Private API addon.
2. Tailscale tunnel + ACL.
3. `neo/channels/imessage_runner.py` mirroring `email_runner.py` — poll inbound, draft outbound, route through OTP-to-send same as SMS plan.
4. Allowlist contacts by default; everything else goes to Slack DM for triage.

**Phase 2 (when iMessage volume justifies it):**
- Move BB to a dedicated Mac mini ($600 used M1) on always-on power and ethernet. Removes laptop-sleep failures and lets the owner close their laptop without breaking the channel.

**Phase 3 (only if needed):**
- If Apple kills the Private API addon and BB upstream stalls, fall back to a chat.db-only read path (still works, no Private API needed) and accept that we lose typing indicators and send-side read receipts. Receive + send still functions.

**Do not build the AppleScript bridge.** It's the same Mac dependency, less functionality, more code to maintain, and a worse failure surface. The only reason to pick it would be ideological purity about not running an Electron app on the owner's Mac, which doesn't earn its weight against a 2x maintenance budget.

**Do not use Sendblue or peers.** Violates the Neo security posture and rests on infrastructure Apple is actively hostile to.