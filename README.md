# Neo

Own the layer between your team and AI.

This is **Neo 3.7.4**. Neo 3.7 was the first public release; earlier versions were private.
Neo shows a release as `Neo 3.7 (build 2026.12.28.1)`: the name is for people,
and the build number is what updates, signatures and file names use.

Neo is an open source AI orchestration layer, or harness. It connects the apps
a person or an organization uses to their AI agents, and keeps their skills and
knowledge in a layer that is distinct from the AI model itself.

People talk to it on the web app, by email, in Slack or on the phone. Every channel is a transport into one task
model and one agent engine, which runs Claude through the Claude Agent SDK.

![A Neo thread titled Spring Price Check. Four jobs run side by side, one for each supplier, each with a progress card. The Workers list beside the thread shows all four.](site/img/docs/workers-panel.webp)

One request, split into four jobs that run at the same time. This is a test Neo
with a made-up company and sample jobs.

Start with [ARCHITECTURE.md](ARCHITECTURE.md): it covers how a turn flows and
where each piece lives. [CONTRIBUTING.md](CONTRIBUTING.md) holds the rules for
changes to this repo, and the "Shipping a change" section below describes
self-modification, promotion and the test gate.

## Install (quickstart for self-hosters, no account or invite)

You need a server running Ubuntu 24.04 with at least 2 CPUs, 4 GB of RAM and
20 GB of free disk, and root (sudo). Neo runs the Claude Agent SDK, so it also
needs an Anthropic API key (or a Claude seat token) that you give it during
setup. Slack, Google and Microsoft are optional and can be added later.

```bash
# 1. Prerequisites: Node.js 20+ (the web app is built on your server) and zstd
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt-get install -y nodejs zstd python3-cryptography git

# 2. Get the code
git clone https://github.com/Nucleos-LMS/Neo.git neo && cd neo

# 3. Install. This makes a signing key for THIS server, builds the release
#    from the code you just cloned, and installs it. Add --domain neo.example.com
#    (DNS pointed at the server first) to use your own address. Without it, a
#    server with a public IP address of its own gets a free public HTTPS address,
#    and any other server stays private. AWS, Google Cloud and Azure usually give
#    a server only a private address, so use --domain there. To keep it private
#    either way, add -- --access private at the end and reach it over an SSH tunnel.
#    This is a production install: Neo sends mail once you set a mail server.
#    For a test copy that must never send anything, add --env staging.
sudo python3 neo/install/source_install.py --admin-email you@yourcompany.com

# 4. Finish setup: print the one-time setup link, open it in a browser
sudo neo-setup link
```

To update later: `cd neo && git pull`, then run the command from step 3 again,
with the same options.

The setup page asks for a code, a password and your model key. With no mail
server configured, press the button that makes the code on the server and read
it with `sudo neo-setup show-code`. To turn mail on, set `NEO_SMTP_URL` and
`NEO_SMTP_FROM` ([docs/SELF-HOST.md](docs/SELF-HOST.md), step 5). When setup finishes, sign in and send Neo a
message.

What a source install is, and is not: the release is signed with a key made on
your server, so it proves the package was not changed between the build and the
install. It does not prove who wrote the code. Read what you clone. The
install records this in `/etc/neo/install-provenance.json`. Details, other ways <!-- install-path-ok: documented install layout -->
to install (invite, open channel), updating and removing Neo:
[docs/SELF-HOST.md](docs/SELF-HOST.md).

## Desktop apps

The desktop apps are optional. The Mac app is on the
[latest release](https://github.com/Nucleos-LMS/Neo/releases/latest):
[Apple silicon](https://github.com/Nucleos-LMS/Neo/releases/latest/download/Neo-mac-AppleSilicon.zip)
or [Intel](https://github.com/Nucleos-LMS/Neo/releases/latest/download/Neo-mac-Intel.zip).
It needs macOS 13 (Ventura) or newer.
Windows app: coming soon. Until then, use Neo in the browser on Windows.

A source install does not include the apps, so your server says they are not
published yet. To build them and offer them for download on your own server, see "Desktop apps" in
[docs/SELF-HOST.md](docs/SELF-HOST.md).

## Layout

| path | what it is |
|---|---|
| `neo/core/` | The engine: `runner` (runs a turn), `engine` (picks the model and backend), `storage` (SQLite), prompts, identity, permissions, the self-modification guard, config and unit names |
| `neo/domain/` | Integrations and org data: mail, calendars, CRM, browser automations, the app runtime (`org_apps`, `app_harness`), triage, scheduled jobs |
| `neo/channels/` | Transports: `slack/` (bot), `email/` (inbound poll, outbound send, watchdog), `voice/` (phone: Twilio Media Streams ↔ Deepgram STT / ElevenLabs TTS) |
| `neo/web/` | The web app (FastAPI, `python -m neo.web`, tracked assets in `static/`) and the session worker that runs every web, email and phone turn (`python -m neo.web.session_worker`) |
| `neo/install/` | Packaged installs: `install.sh`, the updater, systemd units (`units/` always installed, `units/optional/` per box) |
| `neo/release/` | Signed release artifacts and the update feed |
| `web/` | The web SPA (Vite + React); the build is published to `$NEO_WEB_ROOT` (`paths.web_root()`) |
| `desktop/`, `mac/` | Desktop browser bridge, iMessage bridge (separately distributed clients) |
| `tools/` | Operations: promotion engine (`neo_promote.py`), diagnostics, tunnels |
| `skills/` | Agent skills loaded into prompts |
| `docs/` | The guides: [self-hosting](docs/SELF-HOST.md), [connections](docs/CONNECTIONS.md), [Neo apps](docs/APPS.md), and the [plan for sharing apps between servers](docs/APP-DIRECTORY.md) (not built). Start at the [index](docs/README.md) |

## Where things live

Two settings decide every location, and `neo/core/paths.py` derives the rest:

- `NEO_HOME` — the code dir (this tree). The one app venv is
  `$NEO_HOME/.venv`, built from the root `requirements.txt`.
- `NEO_DATA` — the state dir: databases (`state.db`, `storage.db`),
  per-task `workspaces/`, `credentials/`, the phone agent's `voice/`
  (recordings, canned audio), `web-data/`, served installers in `static/`,
  `jobs/` and `logs/`.
- The instance env file is `paths.env_file()` (`$NEO_ENV_FILE`; the
  installer puts it at `$NEO_ETC/neo.env`).

Nothing under `$NEO_DATA` is ever committed. Code calls the `paths` helpers
and never spells an absolute install path.

## Running the tests

```bash
"$NEO_HOME/.venv/bin/python" -m pytest neo/web/tests/ -q   # web app + engine
"$NEO_HOME/.venv/bin/python" -m pytest neo/tests/     -q   # channels + domain
cd neo/channels/voice && <voice venv>/bin/python -m pytest tests/ -q   # phone agent (neo/channels/voice/requirements.txt)
```

Tests take their paths from `__file__` and never from an absolute checkout
path. The promotion gate runs them in a detached worktree.

## Configuration

Settings are environment variables. Read them through `neo.core.config.setting("NAME")`:

- It returns `NEO_NAME` when that is set, and otherwise the legacy `ECHO_NAME`.
- Existing env files with `ECHO_*` names keep working; new deployments use
  `NEO_*` names.
- Code holding a full name uses `env_get("NEO_NAME")` (same rule, any mapping).
  Code that sets a variable for a child process uses `stamp_env(env, "NAME", v)`,
  which writes `NEO_NAME` plus an `ECHO_NAME` mirror for pre-rename readers.

Service unit names come from `neo.core.units`:

- Every unit is `neo-*` (`neo-web`, `neo-sessions`, `neo-slack`, `neo-voice`,
  ...); the unit files are in `neo/install/units/`.
- Code never hardcodes a unit name.

## Shipping a change

Changes land on a dated `selfmod/<topic>-<date>` branch, cut fresh from the
deploy branch in a worktree (`tools/selfmod_worktree.sh`). The promotion
engine `tools/neo_promote.py` ships it:

- It gates the change: no new test failures, an `Authorized-By:` trailer,
  fast-forward only.
- It restarts every service and checks `/healthz`.
- If the box comes back unhealthy, it rolls back.

A super admin approves each promotion.
