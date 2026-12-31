# Neo architecture

This document is for someone new to the codebase. [README.md](README.md) has
the layout table, and [CONTRIBUTING.md](CONTRIBUTING.md) has the rules for changes.

## One task model, one engine, many transports

```
 web composer ─┐
 email (poll) ─┤                       ┌─ neo.core.engine   (model/backend choice)
 phone (voice) ┼─► task + turn ──► neo.core.runner.run ─┤
 Slack (bot) ──┘                       └─ Claude Agent SDK  (or a non-Claude provider
                                                           via neo.core.agent_loop)
```

Everything Neo does is a turn in a task. Channels differ only in how a turn
gets in and how the reply gets out.

- **Web**
  - The SPA (`web/`, published to `$NEO_WEB_ROOT`) talks to the FastAPI
    app in `neo/web/app.py`, with routes in `neo/web/routes/`.
  - A composer turn goes to the session worker (`neo/web/session_worker.py`),
    a separate daemon. It keeps a warm SDK session per task
    (`neo/web/neo_session.py`).
  - When no warm session is available, the turn runs in a fresh subprocess
    (`python -m neo.web.neo_worker <task>`).
  - The session worker is a separate process because the SDK cannot be
    driven from inside the web server's own event loop.
- **Email**
  - `neo/channels/email/poll.py` reads the inbox and turns each message into
    a turn in the right task.
  - `send_poll.py` delivers approved outbound mail.
  - `watchdog.py` alerts when either one stalls.
- **Phone**
  - `neo/channels/voice/server.py` is a transport only. Twilio Media
    Streams → Deepgram STT → `pstn_bridge` posts each final transcript as an
    ordinary web turn (`POST /api/calls/{id}/turn`) → the reply comes back
    as ElevenLabs TTS.
  - The caller is verified by the web app (`neo/channels/voice/pstn.py`), and
    the call is a task the caller owns.
  - There is no voice-specific agent loop.
- **Slack**
  - `neo/channels/slack/bot.py` maps a Slack thread to a task and calls the
    engine directly.

## The engine

- `neo.core.runner.run()` is the one choke point every turn passes through:
  - It builds the system prompt (`shared_prompts`, `skills_loader`,
    `thread_context`).
  - It resolves who the requester is (`identity`).
  - It installs the self-modification guard (`workspace_guard`): non-super-admin
    turns cannot change Neo's own code or system config.
  - It hands the turn to `neo.core.engine`.
- `neo.core.engine` decides the backend and options for the turn. The model
  comes from `neo.domain.model_routing` (via `spawn_options`).
- Turns by non-super-admins run as a pooled per-requester OS user with a
  scrubbed environment (`neo/core/turn_user.py`, `spawn_options`).
- **Effects** that leave the system go through draft cards a human taps:
  sending mail, posting, buying. `neo/core/cards/` and
  `neo/domain/draft_send.py` handle this; `approvals` and
  `approval_resolver` handle the tap.

## Data

| what | where (`neo.core.paths`) |
|---|---|
| tasks, sessions, users, org config | `$NEO_DATA/state.db` (`state_db_path()`, `neo.core.storage`) |
| web app store | `$NEO_DATA/storage.db` (`storage_db_path()`) |
| per-task workspaces | `$NEO_DATA/workspaces/` (`workspace_base()`) |
| web app tracked assets | `$NEO_HOME/neo/web/static/` (`static_dir()`) |
| device data, served installers | `$NEO_DATA/web-data/`, `$NEO_DATA/static/` (`web_data_dir()`, `runtime_static_dir()`) |
| phone agent db, call recordings (never committed) | `$NEO_DATA/voice/` (`voice_dir()`) |
| OAuth tokens, access flags | `$NEO_DATA/credentials/` (`creds_dir()`) |
| secrets | the instance env file (`env_file()`) and the vault (`neo.core.vault`) |

`neo/core/paths.py` is the one place these paths are decided. Code anchors
on it, never on its own `__file__`.

## Integrations and apps

- `neo/domain/` holds integrations that ship with every deployment: Graph
  mail and calendar, Notion, GitHub, browser automations, and others.
- Which apps an *organisation* has is runtime data, not code. Apps are
  stored as records (`neo.domain.org_apps`, `POST /api/org/apps`). An app's
  automation runs sandboxed through `neo.domain.app_harness` /
  `tools/app_run.py`.
- Capabilities such as running in the user's own browser
  (`device_browser`) or receiving files (`files`) are declared on the record
  and granted once.
- Guides: [connections](docs/CONNECTIONS.md) and [Neo apps](docs/APPS.md).

## Services

| role | unit | runs |
|---|---|---|
| web | `neo-web` | `python -m neo.web` (port 8443, `/healthz`) |
| sessions | `neo-sessions` | `python -m neo.web.session_worker` |
| slack | `neo-slack` | the optional Slack channel |
| email-poll, email-send, email-watchdog | `neo-email-*` | the email channel |
| voice, voice-tunnel | `neo-voice`, `neo-voice-tunnel` | phone transport + its public tunnel |
| triage, usage-report, app sync jobs, monitor, disk-reaper, cred* | `neo-*` timers | scheduled jobs |

`neo.core.units` names them by role. The unit files are in
`neo/install/units/` (`neo-web`, `neo-sessions`, `neo-updater`) and
`neo/install/units/optional/` (the rest, per box). They run as the `neo`
service user (`paths.service_user()`).

## Changing Neo

- The deploy branch only moves through `tools/neo_promote.py`:
  - test gate: no new failures against the deploy commit
  - an `Authorized-By:` trailer on every commit
  - fast-forward only
  - restart all units
  - `/healthz`, with automatic rollback
- A super admin approves each promotion: a card in the task, or
  Settings → Approve & ship.
