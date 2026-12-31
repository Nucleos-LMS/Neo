# iMessage Bridge Setup Runbook

**Audience**: The owner, on their MacBook
**Purpose**: Set up the iMessage relay bridge so Neo can read incoming iMessages and send replies on the owner's behalf.
**Time required**: ~30-45 minutes (plus a few sleep/lock tests)
**Result**: A LaunchAgent-managed Python process on your MacBook that watches `chat.db` for new messages, ships them to the Neo server over HTTPS, and accepts authenticated outbound send commands from the server.

---

## 0. Architecture in 30 seconds

```
   iPhone / iPad ──iMessage──> MacBook (Messages.app + chat.db)
                                    │
                                    │  imessage_bridge.py (LaunchAgent)
                                    │     • tails ~/Library/Messages/chat.db
                                    │     • POST /imessage/inbound   (bearer token)
                                    │     • WS   /imessage/outbound  (bearer token)
                                    ▼
                             Neo server  ──Slack──> the owner (Neo)
```

The MacBook is the **only** machine that ever touches Apple. The VPS never has Apple credentials.

---

## 1. Prerequisites

Run these checks before installing anything.

### 1.1 macOS version
```bash
sw_vers -productVersion
```
Must be **macOS 13 (Ventura)** or newer. The bridge has been tested on 13, 14, and 15. macOS 12 and earlier are not supported (chat.db schema is different and TCC prompts behave differently).

### 1.2 iMessage signed in
1. Open **Messages.app**.
2. **Messages → Settings → iMessage tab**.
3. Confirm:
   - Apple ID is signed in (`alex@example.com` or whichever Apple ID you use).
   - "Enable Messages in iCloud" is **OFF** for this machine. (If iCloud sync is on, message rows can be deleted before the bridge sees them.)
   - Phone number `+1 202 555 0100` AND Apple ID email are both checked under "You can be reached for messages at".
   - "Start new conversations from" is set to your phone number (so outbound shows up as SMS-from-owner, not Apple-ID-from-owner).

### 1.3 Apple ID app-specific password
Not needed. The bridge does **not** call any Apple API. It reads the local SQLite chat.db and drives Messages.app via AppleScript. Both work entirely offline from Apple's auth standpoint.

### 1.4 Hardware power settings
This machine must stay awake to relay messages. Open **System Settings → Lock Screen** and **System Settings → Battery**:
- **Prevent automatic sleeping when display is off**: ON (when on power)
- **Wake for network access**: ON
- Display can sleep, that's fine. The Mac itself must not.

If you close the lid, macOS sleeps the CPU regardless. **Use clamshell mode with external power**, or leave the lid open. (See §10 for `caffeinate` workarounds.)

---

## 2. Install dependencies

### 2.1 Confirm Python 3.11+
```bash
python3 --version
```
If <3.11, install via Homebrew:
```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
brew install python@3.12
```

### 2.2 Create the bridge directory and venv
```bash
mkdir -p ~/neo-imessage
cd ~/neo-imessage
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install httpx==0.27.0 watchdog==4.0.0 python-dotenv==1.0.1 pydantic==2.7.0
```

### 2.3 BlueBubbles? Skip it.
We are using the **native AppleScript + chat.db** approach, not BlueBubbles. BlueBubbles is fine but adds a second long-running Mac app, exposes a local web server, and is overkill for a single-user bridge. If you ever want group-chat reactions or tapbacks, revisit BlueBubbles. For 1:1 send/receive, the native bridge is simpler and has a smaller attack surface.

---

## 3. Pull `imessage_bridge.py` from the Neo repo

```bash
cd ~/neo-imessage
curl -fsSL -o imessage_bridge.py \
  <your Neo repository raw URL>/mac/imessage_bridge.py
curl -fsSL -o send_imessage.applescript \
  <your Neo repository raw URL>/mac/send_imessage.applescript
```

Or, if you've already cloned the repo somewhere:
```bash
cp /path/to/your/clone/mac/imessage_bridge.py ~/neo-imessage/
cp /path/to/your/clone/mac/send_imessage.applescript ~/neo-imessage/
```

Verify the files:
```bash
ls -la ~/neo-imessage/
# Expect: imessage_bridge.py, send_imessage.applescript, venv/
```

---

## 4. Configure `.env`

Create `~/neo-imessage/.env` (the same variables `setup.sh` writes):

```bash
cat > ~/neo-imessage/.env <<'EOF'
# Server endpoints: inbound POST and the outbound WebSocket
NEO_VPS_URL=https://neo.example.com
NEO_VPS_HTTP_URL=https://neo.example.com/imessage/inbound
NEO_VPS_WS_URL=wss://neo.example.com/imessage/outbound

# Shared bearer token (32+ random bytes). Must match the server's
# IMESSAGE_BRIDGE_SECRET in its instance env file ($NEO_ETC/neo.env).
BRIDGE_TOKEN=PASTE_HERE

# Allowlist: only relay these handles. Empty = drop everything.
# Comma-separated, exactly as they appear in Messages (E.164 or Apple ID email).
IMESSAGE_ALLOWLIST=

# 1 = every outbound waits for your confirmation on the server; 0 = live.
BRIDGE_DEFAULT_DRAFT=1
EOF

chmod 600 ~/neo-imessage/.env
```

**Important**: `chmod 600` is non-negotiable. The token in this file is what proves to the server that this Mac is yours, and the server uses the same token on the outbound socket. Anyone who reads it can impersonate the bridge.

Generate the token once (`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`), put it in `BRIDGE_TOKEN` here and, on the server, append it to the instance env file as `IMESSAGE_BRIDGE_SECRET` (an operator edit from a terminal; never paste it into chat).
---

## 5. Grant Full Disk Access (read chat.db)

`~/Library/Messages/chat.db` is protected by macOS TCC. The bridge cannot read it without explicit user grant.

1. Open **System Settings → Privacy & Security → Full Disk Access**.
2. Click the **+** button.
3. Press **⌘+Shift+G** in the file picker, paste `/usr/bin/python3` (or the full path to your venv python: `/Users/<you>/neo-imessage/venv/bin/python3`), press Enter, and select it.
4. Toggle it **ON**.
5. Also add `/bin/bash` and `/usr/bin/osascript` to Full Disk Access — the LaunchAgent shells out to both.
6. **You must restart the bridge process** after granting FDA. TCC permissions are checked at process start.

**Verification**:
```bash
source ~/neo-imessage/venv/bin/activate
python3 -c "import sqlite3; sqlite3.connect('/Users/$(whoami)/Library/Messages/chat.db').execute('SELECT count(*) FROM message').fetchone()"
```
If this prints a number, FDA is working. If it says `unable to open database file` or `authorization denied`, FDA is not granted to the python binary you're running.

---

## 6. Grant Accessibility + Automation (drive Messages.app)

Outbound sends use AppleScript to tell Messages.app to send. AppleScript needs two grants:

### 6.1 Accessibility
1. **System Settings → Privacy & Security → Accessibility**.
2. Add `/usr/bin/osascript` and your venv python.
3. Toggle ON.

### 6.2 Automation (the prompt that catches people out)
The first time the bridge tries to send, macOS will pop up:
> "Python wants to control Messages. Allow?"

You **must** click Allow. If the bridge is running headless via LaunchAgent and you miss this prompt, it gets denied silently and stays denied.

**Force the prompt now**, while you're at the keyboard:
```bash
osascript -e 'tell application "Messages" to count of services'
```
Approve the prompt. Then:
```bash
osascript ~/neo-imessage/send_imessage.applescript "+12025550100" "bridge automation test"
```
You should receive that text on your phone within a few seconds. If macOS prompts for Automation again, allow it. If it errors with `(-1743)` you denied it — go to **Privacy & Security → Automation**, find the entry, toggle it on.

### 6.3 Verify all three permissions
```bash
~/neo-imessage/venv/bin/python3 -c "import sqlite3, os; sqlite3.connect(os.path.expanduser('~/Library/Messages/chat.db')).execute('select max(rowid) from message'); print('[OK] Full Disk Access (chat.db readable)')"
osascript -e 'tell application "Messages" to get name' && echo "[OK] Automation (Messages.app scriptable)"
curl -sS -o /dev/null -w '%{http_code}\n' https://neo.example.com/healthz   # expect 200
```

---

## 7. Install LaunchAgent

A LaunchAgent runs the bridge under your user account, starts on login, and auto-restarts on crash. This is **not** a LaunchDaemon — daemons run as root and can't drive Messages.app (no GUI session).

Create `~/Library/LaunchAgents/com.neo.imessage.plist`:

```bash
cat > ~/Library/LaunchAgents/com.neo.imessage.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.neo.imessage</string>

    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>-c</string>
        <string>set -a; . "/Users/$(whoami)/neo-imessage/.env"; set +a; exec "/Users/$(whoami)/neo-imessage/venv/bin/python3" "/Users/$(whoami)/neo-imessage/imessage_bridge.py"</string>
    </array>

    <key>WorkingDirectory</key>
    <string>/Users/$(whoami)/neo-imessage</string>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin</string>
    </dict>

    <key>RunAtLoad</key>
    <true/>

    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
        <key>Crashed</key>
        <true/>
    </dict>

    <key>ThrottleInterval</key>
    <integer>10</integer>

    <key>StandardOutPath</key>
    <string>/Users/$(whoami)/neo-imessage/bridge.log</string>

    <key>StandardErrorPath</key>
    <string>/Users/$(whoami)/neo-imessage/bridge.err.log</string>

    <key>ProcessType</key>
    <string>Interactive</string>
</dict>
</plist>
EOF
```

Load it:
```bash
launchctl unload ~/Library/LaunchAgents/com.neo.imessage.plist 2>/dev/null
launchctl load -w ~/Library/LaunchAgents/com.neo.imessage.plist
launchctl list | grep com.neo.imessage
```
Expected output:
```
12345    0    com.neo.imessage
```
The middle column is the last exit code. `0` is good. Anything non-zero means it crashed — check `bridge.err.log`.

Tail the log:
```bash
tail -f ~/neo-imessage/bridge.log
```
You should see:
```
[INFO] imessage_bridge starting (bridge_id=owner-macbook)
[INFO] chat.db checkpoint: rowid=412309
[INFO] VPS handshake OK (https://neo.example.com)
[INFO] Watching ~/Library/Messages/chat.db for new messages
[INFO] Outbox poll loop started (interval=5s)
```

---

## 8. End-to-end test: inbound

1. From your iPhone, send yourself an iMessage: text "bridge test inbound" to your own number.
2. Within 2-3 seconds, you should see in `bridge.log`:
   ```
   [INFO] new message rowid=412310 from=+12025550100 text='bridge test inbound'
   [INFO] POST /imessage/inbound -> 200
   ```
3. Within another second, your Slack DM with Neo should show:
   > **iMessage from +1 (202) 555-0100**: bridge test inbound

If Slack doesn't get it:
- Check VPS log: `ssh neo-server 'journalctl -u neo-web -n 50'`
- Confirm `BRIDGE_TOKEN` matches the server's `IMESSAGE_BRIDGE_SECRET` (mismatch = 401 in bridge.log)
- Confirm the inbound number is in `IMESSAGE_ALLOWLIST`

---

## 9. End-to-end test: outbound

In Slack DM with Neo, type:
> Neo send "hi Alex, this is a bridge test" to Alex

Neo should:
1. Confirm the contact resolution in Slack ("Send to Alex (+1 202 555 0123)? Reply OK to send.")
2. Wait for your `OK`. (Default is **draft-mode-on** for any non-allowlisted recipient.)
3. After your OK, the server pushes the outbound over the `/imessage/outbound` WebSocket. The bridge picks it up and runs:
   ```
   osascript send_imessage.applescript "+12025550123" "hi Alex, this is a bridge test"
   ```
4. `bridge.log` shows:
   ```
   [INFO] outbound received (id=msg_abc123)
   [INFO] sending to +12025550123 via Messages.app
   [INFO] AppleScript exit=0, message dispatched
   ```
5. Alex gets the iMessage. Verify on their end (or by looking at Messages.app on the Mac — it should show in the conversation as sent-by-you).

If AppleScript exits non-zero, see §10.

---

## 10. Troubleshooting

### 10.1 `bridge.err.log` says "operation not permitted" reading chat.db
TCC denied. Re-do §5. Specifically: the binary in `ProgramArguments[0]` (the venv python) must be in Full Disk Access. If you re-created the venv, the inode changed and TCC dropped the grant — re-add it.

### 10.2 AppleScript exit code -1743
Automation permission denied. **Privacy & Security → Automation → Python → Messages**: toggle on. If the entry isn't there, run `osascript -e 'tell application "Messages" to count of services'` from a terminal to force the prompt, then approve.

### 10.3 AppleScript exit code -10004 ("Apple event handler failed")
Messages.app is closed or hung. The bridge auto-launches it on send, but if Messages.app is mid-update or stuck, the AppleScript fails. Manual fix: `killall Messages && open -a Messages`.

### 10.4 Mac sleeps and bridge stops relaying
LaunchAgent KeepAlive can't fight a sleeping CPU. Three options, in order of preference:
- **Best**: `sudo pmset -c sleep 0 disablesleep 1` (disables sleep when on power, requires admin).
- **Good**: `caffeinate -dimsu -w $(pgrep -f imessage_bridge.py) &` in a login item — keeps the Mac awake as long as the bridge runs.
- **Acceptable**: schedule a `pmset wake` every 10 min via `pmset repeat`. Messages will batch up to 10 min late.

Also: if you close the lid on a MacBook without external power, it sleeps regardless. Either keep the lid open or use clamshell mode with charger + external display.

### 10.5 iCloud Messages was on, now history is incomplete
If "Messages in iCloud" was ever on for this Mac, old rows may have been pruned. The bridge only picks up messages from the rowid checkpoint forward, so this only matters if you need backfill. Turn iCloud Messages **off** (§1.2) and the local chat.db will be authoritative going forward.

### 10.6 LaunchAgent loads but immediately crashes (exit code 78)
Almost always a missing env var or unreadable .env. The bridge exits with `missing required env: NEO_VPS_WS_URL, NEO_VPS_HTTP_URL, BRIDGE_TOKEN` when the LaunchAgent could not source `~/neo-imessage/.env`. Check `bridge.err.log`, then confirm the file exists, is `chmod 600`, and sets all three.

### 10.7 Inbound works, outbound doesn't (or vice versa)
- **Inbound only**: the outbound WebSocket isn't connected (look for `outbound WS connected` in bridge.log) or the token was refused. Check the server log and confirm token parity.
- **Outbound only**: chat.db reader can't see new rows. Almost always FDA. Re-grant per §5.

### 10.8 Group chats look weird
The native bridge handles 1:1 cleanly. Group chats need additional handle-resolution that's currently best-effort. If group support matters, switch to BlueBubbles (separate runbook).

### 10.9 First boot floods Slack with old messages
The bridge remembers the last chat.db rowid it relayed in `~/Library/Application Support/neo-imessage/state.json`. If that file is missing it starts from the newest row, so a fresh install does not replay history. Delete the file only if you want it to reset.

### 10.10 Check bridge is alive right now
```bash
launchctl list | grep com.neo.imessage        # exit code should be 0 or "-"
pgrep -fl imessage_bridge.py         # should print one PID
tail -5 ~/neo-imessage/bridge.log
```

---

## 11. Security model

### 11.1 What goes over the wire (Mac → VPS)
- Sender handle (E.164 phone or Apple ID email)
- Message text (UTF-8)
- Timestamp (Apple epoch, normalized to ISO 8601)
- chat.db rowid (for idempotency)
- Bridge ID (`owner-macbook`)
- `Authorization: Bearer <BRIDGE_TOKEN>` over HTTPS

### 11.2 What goes over the wire (server → Mac)
- Outbound message ID
- Recipient handle
- Message text
- Sent on the WebSocket the bridge opened with the same bearer token over TLS

The bridge only accepts outbound on the socket it authenticated itself, so the token is the only thing standing between a stranger and your iMessage account. Guard it.

### 11.3 What stays local
- chat.db itself never leaves the Mac
- Attachments (images, video, audio) are not relayed in v1 — only text. Filenames are logged but bodies are not POSTed.
- Apple ID credentials, iCloud auth, keychain — never read, never transmitted
- Contact names — resolved on the VPS side via the address book sync, **not** read from the Mac. The bridge only ever sees raw handles (E.164 or Apple ID email).

### 11.4 Where secrets live
| Secret | Location | Permissions |
|---|---|---|
| `BRIDGE_TOKEN` (Mac) | `~/neo-imessage/.env` | `chmod 600`, owned by the owner |
| `IMESSAGE_BRIDGE_SECRET` (server) | instance env file (`$NEO_ETC/neo.env`) | readable by the service user only, blocked from spawned Claudes per the Neo security model |
| Apple ID password | macOS Keychain (Apple's, not ours) | Apple-managed |
| chat.db | `~/Library/Messages/chat.db` | TCC-protected, FDA-gated |

### 11.5 Allowlist + draft mode (matches Neo defaults)
- **Inbound**: `IMESSAGE_ALLOWLIST` in `.env`. Empty = relay nobody. For initial rollout, set this to your phone + 5-10 trusted handles only.
- **Outbound**: VPS-side. Default behavior: any send to a handle not on the owner's "auto-send allowlist" goes to draft and requires Slack `OK` confirmation before the bridge ever sees it. The bridge itself does not gate outbound — it trusts commands on its authenticated socket. Confirmation logic lives on the Neo server.
- **OTP for first-time sends**: configured VPS-side. Out of scope for this Mac runbook.

### 11.6 Rotating the bridge token
1. Generate a new token: `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`.
2. On the server, replace `IMESSAGE_BRIDGE_SECRET` in the instance env file and restart `neo-web`.
3. Update `BRIDGE_TOKEN` in `~/neo-imessage/.env` on the Mac.
4. `launchctl unload ~/Library/LaunchAgents/com.neo.imessage.plist && launchctl load -w ~/Library/LaunchAgents/com.neo.imessage.plist`
5. Confirm `outbound WS connected` in bridge.log.

### 11.7 Kill switch
Stop the bridge immediately:
```bash
launchctl unload ~/Library/LaunchAgents/com.neo.imessage.plist
```
The plist stays installed but the process is gone. To resume: `launchctl load -w ...` again. To purge entirely:
```bash
launchctl unload ~/Library/LaunchAgents/com.neo.imessage.plist
rm ~/Library/LaunchAgents/com.neo.imessage.plist
rm -rf ~/neo-imessage
```
Then revoke FDA and Automation grants in Privacy & Security to fully clean up.

---

## 12. Done — quick reference

| Action | Command |
|---|---|
| Start bridge | `launchctl load -w ~/Library/LaunchAgents/com.neo.imessage.plist` |
| Stop bridge | `launchctl unload ~/Library/LaunchAgents/com.neo.imessage.plist` |
| Status | `launchctl list \| grep com.neo.imessage` |
| Logs (live) | `tail -f ~/neo-imessage/bridge.log` |
| Errors | `tail -f ~/neo-imessage/bridge.err.log` |
| Permission check | see §6.3 |
| Manual outbound test | `osascript ~/neo-imessage/send_imessage.applescript "+12025550100" "test"` |

If anything in §1-9 fails, fix it before promoting the bridge from test handles to your real contacts. The whole point of the allowlist + draft-mode defaults is that a misconfigured bridge can't accidentally text a real contact on day one.