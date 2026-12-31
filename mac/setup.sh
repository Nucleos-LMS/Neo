#!/bin/bash
# Neo iMessage bridge — one-shot Mac setup.
#
# Run from a clone of this repository (the leak gate below needs ../tools):
#   cd <clone>/mac && ./setup.sh
#   NEO_SERVER_URL=https://neo.example.com ./setup.sh   # skip the URL prompt
#
# What this does:
#   0. Leak gate: scan what this installs (this directory) and REFUSE on any
#      org-specific data (tools/leakgate.sh). Nothing is installed on a hit.
#   1. Sanity check: macOS, Python 3.11+, iMessage signed in
#   2. Create venv, install Python deps (anthropic, requests, etc.)
#   3. Generate fresh shared secret, write mac/.env
#   4. Drop the LaunchAgent plist into ~/Library/LaunchAgents
#   5. Print the only manual steps macOS won't let scripts do — System
#      Settings → Privacy & Security → Full Disk Access + Accessibility.
#      Pause until you confirm.
#   6. Smoke test: send yourself a test iMessage, verify round-trip.
#
# Idempotent — safe to re-run.
set -euo pipefail

HERE="$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
cd "$HERE"

red()   { printf "\033[31m%s\033[0m\n" "$*"; }
green() { printf "\033[32m%s\033[0m\n" "$*"; }
yellow(){ printf "\033[33m%s\033[0m\n" "$*"; }
blue()  { printf "\033[34m%s\033[0m\n" "$*"; }

# ---- 0. Leak gate -----------------------------------------------------------
# Local state that never ships is excluded: the venv, the generated .env
# (holds the shared secret), logs.
blue "▸ leak gate"
if ! bash "$HERE/../tools/leakgate.sh" "$HERE" \
      --exclude '.venv/**' --exclude '.env' --exclude '*.log' --exclude '.DS_Store'; then
    red "✘ REFUSED by the leak gate (see above) — nothing was installed."
    exit 1
fi

# ---- 1. Sanity --------------------------------------------------------------
blue "▸ checking environment"
if [[ "$(uname)" != "Darwin" ]]; then
    red "✘ this script must run on macOS (your Mac, not the VPS)"
    exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
    red "✘ python3 not found. Install via: brew install python@3.12"
    exit 1
fi
PY_MAJOR=$(python3 -c 'import sys; print(sys.version_info[0])')
PY_MINOR=$(python3 -c 'import sys; print(sys.version_info[1])')
if [[ "$PY_MAJOR" -lt 3 ]] || [[ "$PY_MAJOR" -eq 3 && "$PY_MINOR" -lt 11 ]]; then
    red "✘ python 3.11+ required, found $PY_MAJOR.$PY_MINOR"
    exit 1
fi
green "  ✓ macOS + Python $PY_MAJOR.$PY_MINOR"

# Confirm iMessage is signed in by checking chat.db exists.
CHAT_DB="$HOME/Library/Messages/chat.db"
if [[ ! -f "$CHAT_DB" ]]; then
    red "✘ ~/Library/Messages/chat.db not found."
    red "  Sign in to iMessage on this Mac first (Messages.app → Settings → iMessage)."
    exit 1
fi
green "  ✓ iMessage signed in (chat.db exists)"

# ---- 2. Python venv + deps --------------------------------------------------
blue "▸ setting up venv"
if [[ ! -d .venv ]]; then
    python3 -m venv .venv
    green "  ✓ created .venv"
else
    green "  ✓ .venv already exists"
fi
# shellcheck disable=SC1091
source .venv/bin/activate
pip install --quiet --upgrade pip
pip install --quiet requests anthropic python-dotenv loguru
green "  ✓ Python deps installed"

# ---- 3. Configure .env ------------------------------------------------------
blue "▸ configuring mac/.env"
if [[ ! -f .env ]]; then
    # The Neo server this Mac talks to. Never a default baked into the repo:
    # every instance has its own origin.
    SERVER_URL="${NEO_SERVER_URL:-}"
    if [[ -z "$SERVER_URL" ]]; then
        read -r -p "  Your Neo server URL (e.g. https://neo.example.com): " SERVER_URL
    fi
    SERVER_URL="${SERVER_URL%/}"
    if [[ ! "$SERVER_URL" =~ ^https:// ]]; then
        red "✘ need an https:// server URL (set NEO_SERVER_URL or answer the prompt)"
        exit 1
    fi
    SECRET=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
    cat > .env <<ENVEOF
# Neo iMessage bridge — local config (gitignored). The LaunchAgent sources
# this file, so imessage_bridge.py sees exactly these variables.

# Where this Mac posts inbound iMessages, and the socket it reads outbound from.
NEO_VPS_URL=$SERVER_URL
NEO_VPS_HTTP_URL=$SERVER_URL/imessage/inbound
NEO_VPS_WS_URL=wss://${SERVER_URL#https://}/imessage/outbound

# Shared bearer token. Add the SAME value to the server's instance env file
# (\$NEO_ETC/neo.env) as IMESSAGE_BRIDGE_SECRET.
BRIDGE_TOKEN=$SECRET

# Allowed iMessage senders (E.164 or Apple ID email, comma-separated).
# Empty drops all traffic — fill it in before going live.
IMESSAGE_ALLOWLIST=

# 1 = every outbound waits for your confirmation on the server; 0 = live.
BRIDGE_DEFAULT_DRAFT=1
ENVEOF
    chmod 600 .env
    green "  ✓ generated mac/.env"
    yellow "  ! Add this to the server's instance env file (\$NEO_ETC/neo.env):"
    yellow "      IMESSAGE_BRIDGE_SECRET=$SECRET"
else
    green "  ✓ mac/.env already exists (not overwriting)"
fi

# ---- 4. LaunchAgent ---------------------------------------------------------
blue "▸ installing LaunchAgent (auto-start on login)"
PLIST_DEST="$HOME/Library/LaunchAgents/com.neo.imessage.plist"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST_DEST" <<PLIST_EOF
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
    <string>set -a; . "$HERE/.env"; set +a; exec "$HERE/.venv/bin/python3" "$HERE/imessage_bridge.py"</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$HERE</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>$HOME/Library/Logs/neo-imessage.log</string>
  <key>StandardErrorPath</key>
  <string>$HOME/Library/Logs/neo-imessage.err</string>
</dict>
</plist>
PLIST_EOF
launchctl unload "$PLIST_DEST" 2>/dev/null || true
launchctl load "$PLIST_DEST"
green "  ✓ LaunchAgent loaded — bridge will auto-start on login"

# ---- 5. Manual TCC steps (macOS won't let scripts do these) ----------------
yellow "
▸ MANUAL STEPS — macOS Privacy gates require GUI consent. ~2 min.

  1. Open: System Settings → Privacy & Security → Full Disk Access
     Toggle ON for: Terminal (or whichever app you ran this from)
     Reason: bridge needs to read ~/Library/Messages/chat.db for inbound iMessages.

  2. Open: System Settings → Privacy & Security → Accessibility
     Toggle ON for: Terminal
     Reason: bridge uses AppleScript to drive Messages.app for outbound sends.

  Press [enter] when both are ON, or Ctrl-C to abort and resume later."
read -r

# ---- 6. Smoke test ----------------------------------------------------------
blue "▸ smoke test"
green "  Open Messages.app on your iPhone or another Mac and text yourself."
green "  Watch logs:  tail -f ~/Library/Logs/neo-imessage.log"
green "  Within 5s of sending, you should see the message appear in your"
green "  Slack DM with the bot (or the thread your server routes iMessage to)."
echo ""
green "✓ setup complete"
echo ""
echo "Bridge service: launchctl list | grep com.neo.imessage"
echo "Stop:           launchctl unload $PLIST_DEST"
echo "Start:          launchctl load $PLIST_DEST"
echo "Logs:           tail -f ~/Library/Logs/neo-imessage.log"
