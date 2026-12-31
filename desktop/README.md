# Neo Desktop

A single cross-platform (macOS + Windows) Electron app that is **one experience with two jobs**:

1. **It is Echo.** A thin native shell around the live PWA at
   `https://neo.example.com/app/`. Same app you use on the web, in a real window.
2. **It runs a browser bridge.** A real Chrome on *your* machine (your
   home connection, a dedicated signed-in profile) that Echo's server can drive
   for browser automations — deleting a LinkedIn post, posting to X, anything
   that needs your own signed-in session and does not work from a browser on
   the server.

The bridge exposes the local Chrome's DevTools (CDP) port over an **outbound**
Cloudflare tunnel and heartbeats the tunnel URL to Echo's server every ~30s. When
Echo starts a browser session, the server connects to that tunnel with Playwright
(`connect_over_cdp`) and **reuses your Chrome's existing logged-in context**.

---

## macOS quick start (for testing)

Needs macOS 13 (Ventura) or newer, and Node 22.12 or newer (Electron 45).

```bash
cd Neo/desktop      # wherever you cloned the repo on your Mac
npm install
npm start
```

`npm start` launches Electron: the Echo window opens and a tray icon appears
(a dot — grey = bridge offline, green = online).

### One-time setup

1. **cloudflared** must be installed (the bridge shells out to it):
   ```bash
   brew install cloudflared
   ```
   No Cloudflare login/account is needed — the bridge uses a free quick-tunnel
   (`cloudflared tunnel --url …`). On Windows: `choco install cloudflared` or
   grab the binary from Cloudflare and put it on `PATH`.

2. **Google Chrome** must be installed (the bridge drives your real Chrome, not
   Chromium bundled with Electron). Auto-detected at
   `/Applications/Google Chrome.app/...` on macOS and the standard Program Files
   paths on Windows.

3. **The shared secret.** Open **Settings** from the tray menu and paste
   `ECHO_DESKTOP_SECRET` into the *Shared secret* field, then **Save**.
   - Where to get it: it is the `ECHO_DESKTOP_SECRET` env var the Echo server
     reads (in the server's instance env file, `$NEO_ETC/neo.env`). Ask your admin, or copy it from there. It is
     **not** hardcoded anywhere in this app.
   - It is stored locally at `~/.neo-desktop/config.json` (chmod 600) and is
     **never logged** and never sent back to any window.

4. Click **Start bridge** (in Settings or the tray). The first time, a dedicated
   Chrome window opens using the **Echo profile** (see below).

### Log into your sites once (the dedicated-profile model)

The bridge launches Chrome with a **dedicated user-data-dir** at
`~/.neo-desktop/chrome-profile` — a separate profile from your everyday Chrome
so we never fight its `SingletonLock`. This profile is where automation runs.

**In that Echo Chrome window, log into the sites you want Echo to automate**
(LinkedIn, X/Twitter, etc.) — once. Those sessions persist in the Echo profile,
so when Echo drives the browser later it is already signed in as you.

---

## How it talks to the server (protocol)

Every ~30s while the bridge is running it does:

```
POST https://neo.example.com/api/desktop/register
Content-Type: application/json

{
  "cdp_url": "https://<random>.example.com",   // current tunnel URL
  "secret":  "<ECHO_DESKTOP_SECRET>",
  "label":   "<your hostname>"
}
```

- `200 {"ok": true, "ttl": 75}` → server marks the desktop **online** for 75s.
- `401` → wrong secret (check Settings).

The server side lives in `neo/web/routes/browser_session.py` (`/api/desktop/register`,
`/api/desktop/status`). It treats the registration as an in-memory fact with a 75s
TTL; the 30s cadence keeps a wide margin. On a browser session it prefers this
desktop Chrome and falls back to launching headless Chromium on the VPS if the
desktop is offline or the CDP connect fails.

---

## Packaged builds

Unsigned local builds need no Apple Developer approval (signing/notarizing is a
later step):

```bash
npm run dist:mac    # -> dist/Neo-<version>-arm64.dmg and dist/Neo-<version>.dmg (x64)
npm run dist:win    # -> dist/Neo Setup <version>.exe (nsis)
```

`hardenedRuntime` is `false` and `gatekeeperAssess` is `false` in the build config
for unsigned local use. On first open of an unsigned build, macOS Gatekeeper will
require a right-click → **Open** (or **System Settings → Privacy & Security →
Open Anyway**).

To later sign/notarize for distribution, add an Apple Developer ID cert +
`electron-builder` `mac.identity` / notarize config — out of scope for local
testing.

---

## Security model

- **Outbound-only tunnel.** cloudflared makes an outbound connection; no inbound
  port is opened on your machine or router. The local CDP port binds to
  `127.0.0.1` only.
- **Shared-secret gated.** Only a caller holding `ECHO_DESKTOP_SECRET` can
  register a CDP URL with the server. The secret lives only in
  `~/.neo-desktop/config.json` (chmod 600), is never logged, and is never
  hardcoded.
- **Dedicated profile.** Automation uses `~/.neo-desktop/chrome-profile`, isolated
  from your everyday Chrome profile and its logins.
- **Anyone who reaches the tunnel URL can drive that Chrome.** The example
  hostname is random and rotates on every restart, and it is only ever sent to
  Echo's server (over the secret-gated heartbeat) — but treat it as sensitive.
  Stop the bridge when you don't need it.

---

## Config file

`~/.neo-desktop/config.json` (created on first save, chmod 600):

```json
{
  "serverBase": "https://neo.example.com",
  "secret": "…",
  "heartbeatMs": 30000,
  "autoStartBridge": false,
  "chromePath": "",
  "cloudflaredPath": ""
}
```

You can paste the secret via Settings instead of editing the file by hand.

**Echo -> Neo host move (0.8.5).** An install saved on `https://echo.<org>`
whose build is stamped (`server-default.json`) with `https://neo.<org>` moves
itself to the neo host on launch (`server.renamedTwin` / `migrateRenamedHost`),
keeping its device token: both hosts are the same server, and a device token
is not tied to a host. Only that exact pair moves; any other saved server is
left alone. The stamp names the neo twin when the configured base is still
echo.* and the twin is a configured alias or answers with the same desktop
manifest (`neo.release.desktop_local.public_base`).

The config directory is `~/.neo-desktop`. An install from before the rename
keeps using `~/.echo-desktop` (it holds the pairing token and the signed-in
Chrome profile, so it is never moved); `config.resolveConfigDir` picks the new
name only when the old folder is absent. Electron's own userData folder follows
the same rule (`neo-desktop`, or `echo-desktop` when only that exists), pinned
in main.js before the single-instance lock reads it.

---

## Files

| File | Role |
|------|------|
| `main.js` | Electron main: Echo window + tray + IPC; owns the Bridge |
| `bridge.js` | Automation bridge: launch Chrome, cloudflared tunnel, heartbeat, self-heal |
| `config.js` | Read/write `~/.neo-desktop/config.json` (secret redaction) |
| `preload.js` | Narrow, sandboxed IPC bridge for the Settings window |
| `settings.html` | Settings UI (secret, server, toggle, live status + log) |
| `package.json` | Electron app + electron-builder mac/win config |

---

## Known risks / caveats

- **CDP over tunnel — Host header.** Chrome's DevTools endpoint rejects any
  request whose `Host` header isn't localhost/an IP (DNS-rebind protection). The
  bridge passes `--http-host-header localhost:<port>` to cloudflared so the origin
  request looks local; without it `connect_over_cdp` fails to read `/json/version`.
  `connect_over_cdp` also needs the **WebSocket upgrade** proxied, not just HTTP —
  cloudflared forwards both, so it works; a plain HTTP-only proxy would break.
- **Tunnel URL rotation.** Free example quick-tunnels get a **new random
  hostname on every restart**. The heartbeat always re-publishes the current URL,
  so the server transparently picks up the new one — but there's a small window
  (< 30s) after a restart where the old URL is stale. For a stable hostname, use a
  named Cloudflare tunnel later (swap the `cloudflared` args in `bridge.js`).
- **Chrome profile lock.** If a Chrome is already running against the Echo
  profile dir, a second launch will fail on `SingletonLock`. The dedicated
  profile avoids clashing with your everyday Chrome, but don't point two bridges
  at the same profile.
- **Chrome / tunnel death.** The bridge watches both processes and
  relaunches + re-tunnels + resumes the heartbeat automatically (with backoff).
- **Latency.** Automations run through the tunnel to your home connection, so
  they're slower than a browser on the server. That is expected.

**macOS grants survive updates (0.8.6).** macOS stores each privacy
grant (Accessibility, Screen Recording, Full Disk Access, Automation) against
the app's *designated requirement*. A bare ad-hoc signature has none, so macOS
used the cdhash of that one build and every update voided every grant while
System Settings still showed the switch ON. Every signing path now adds the
requirement `identifier "<bundle id>"`: the server (`neo.release.desktop_sign`,
rcodesign `--code-requirements-file`), the self-updater and `install.sh`
(`bundle.macSignSteps`: deep ad-hoc sign, then the outer bundle with `-r`).
Grants made under 0.8.5 or earlier were tied to the old cdhash and must be
re-granted ONCE after 0.8.6; after that they carry over. A Developer ID
signature (`NEO_DESKTOP_SIGN=developer-id`) is still the durable fix: an
identifier-only requirement is satisfied by any ad-hoc app claiming the same id.
A Grant click (`setup_check.requestGrant` / `grantPlan`) never asks for a grant
macOS already reports, and clears Neo's own stale row (`tccutil reset`) before
asking for one it reports as missing, so macOS shows its real prompt.

**The window says which Mac it is (0.8.7).** A `neo://setup` Grant
link opens Neo on the computer you click it on, so the setup card may only
offer it for THIS Mac. The main window now loads `app_preload.js`, which exposes
exactly one call, `window.echo.thisDevice()`: this pairing's `device_id` (from
the server's beat reply), `label`, `hostname`, `platform` and `version`. The
`device:this` IPC handler answers only for Neo's own origin or the Settings
window; any other page gets `null`. The SPA matches it to `/api/desktop/status`
(by id, then label, then a unique short host name). A window that can't prove
which Mac it is, whether a browser tab, a pre-0.8.7 app or a guess from the
network, gets no `neo://` link. Each other Mac's row says to do it on that Mac.

## Update keys (signed updates)

Two keys are pinned. The app takes an update only if its `manifest.json` is
signed by one of them, whatever `NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES` says. Apps
from before the keys (3.7.0 and older) do not check a signature. To build apps
for your own server, see "Installed from source" in `docs/SELF-HOST.md`.

- `desktop/update_pubkey.pem`: the current key
- `desktop/update_pubkey_spare.pem`: a spare, so losing the first key does not
  strand the installed apps

Both files hold PUBLIC ed25519 keys. The private halves never belong on this
server or in this repo. With a key pinned, building and publishing are two steps:

1. `bash tools/publish_desktop.sh --build-only --out DIR` (the automatic builds
   already do this; their job then says it is waiting for a signature).
2. On the machine that holds the key, sign the exact `manifest.json`. On a Mac:
   `perl neo_update_key.pl sign manifest.json` (`tools/neo_update_key.pl`; its
   `create` makes the two keys). With OpenSSL 3, which macOS does not bring:
   `openssl pkeyutl -sign -inkey KEY -rawin -in manifest.json | base64 > manifest.json.sig`
3. `python3 -m neo.release.desktop_publish publish --build DIR --sig FILE`
   checks the signature and every file, then publishes. For a release build use
   `attach` instead of `publish`, then cut the release again.

A release needs two signatures: one for the released build and one for this
server's own copy, which is a separate build. When a cut waits for its signature
it names both, so one visit covers them:
`perl neo_update_key.pl sign public.json own.json`. Attach each signature to its
own build with `attach`, then cut again. The own copy is served after the release
is on stable. If only the released build is signed, the release still goes out
and the own copy asks for its signature afterwards. It also asks again when the
server's address, name or signing settings changed in between, or when two newer
copies were built since (only the two newest are kept).

To leave the old Echo files out of a release, set
`NEO_RELEASE_DESKTOP_LEGACY_ECHO=0`. It changes the released build only.
`NEO_DESKTOP_LEGACY_ECHO=0` also changes this server's own copy.

To change keys, keep one key the installed apps already hold and sign the
changeover with it. An app that missed the changeover needs a hand install. A
release whose keys differ from the last beta or stable release is refused until
`NEO_DESKTOP_UPDATE_KEY_CHANGE` names the change exactly; the refusal prints the
value to use. Keep it set until the release is on stable, then remove it. A
release that shares no key with the last one is always refused. Moving a channel
back to an older release is held to the same rules, so going back past a key
change can be refused too: then publish a newer version with the right keys.
