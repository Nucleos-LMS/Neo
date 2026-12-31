# Neo installer + updater

Installs a Neo instance on a fresh Ubuntu 24.04 box from a **signed release
artifact**, then keeps it current from a release feed with automatic rollback.

## One line (recommended)

Your publisher's admin gives you two things from **Settings > Invites**: an
invite code (shown once, expires in 24h / 7d / 14d, single use) and this
command, with their feed host in it:

```bash
curl --proto '=https' --tlsv1.2 -fsSL https://<feed-host>/install.sh | sudo bash
```

It asks for the invite code at a hidden prompt. Nothing else is copied by
hand: the publisher's public key and the feed address are **embedded in
`install.sh`** when the publisher releases. Non-interactive alternatives:

```bash
sudo bash install.sh --invite-file ./neo-invite.txt        # file, then delete it
NEO_INVITE=... curl ... | sudo --preserve-env=NEO_INVITE bash
sudo bash install.sh --invite <code>     # works, but WARNS: the code lands in shell history / ps
```

Extra flags (`--admin`, `--public-base`, `--tailscale`, `--yes`, ...) pass
through to the release's own installer. `--artifact/--pubkey/--feed` are
refused: the bootstrap only ever installs what the embedded key verified.

### Verify before you run (download, check sha256, run)

Settings > Releases on the publisher shows the installer's **sha256** and the
**publisher key fingerprint**. Get them from the admin out of band, then:

```bash
curl --proto '=https' --tlsv1.2 -fsSLO https://<feed-host>/install.sh
sha256sum install.sh            # must equal the sha256 the admin read you
grep -m1 '^#   publisher key' install.sh   # must show the same ed25519: fingerprint
sudo bash install.sh
```

(`/install.sh.sha256` and `/install.sh.sig` are published next to it; the
`.sig` is ed25519 over the raw sha256 digest, the same format as artifacts.
A checksum fetched from the same host proves integrity in transit only, which
is why the out-of-band value is the one to compare.)

### What `install.sh` guarantees

* **Truncation-safe.** Every line is inside a function; the last line is
  `{ main "$@"; }`. A download cut anywhere is a syntax error, so nothing runs.
* **HTTPS only, verified.** Every request is `curl --proto '=https' --tlsv1.2
  -fsS`; there is no `-k` and no skip-verify switch; an `http://` feed is refused.
* **Invite never in argv.** It is read from `/dev/tty` with echo off (or a file /
  `NEO_INVITE`), passed to tools only through files in a 0700 temp dir, never
  logged, and redacted from errors. `NEO_INVITE` is unset before the hand-off.
* **Enroll once.** The instance ed25519 key is generated locally
  (`$NEO_DATA/feed-client/instance.key`, root:root 0600; the updater signs
  feed calls, the web process does not hold it). Redeem proves possession of
  the key; a re-run reuses the enrollment and never asks for an invite again.
* **Signed pointer, strictly.** The channel pointer must carry a header
  signature that verifies against the EMBEDDED key; version / filename / URL /
  sha256 are checked against strict patterns (no `..`, `%`, `?`); a pointer
  past its `expires_at` or with a future `issued_at` is refused; a version
  older than one already in `$NEO_PREFIX/releases` is refused (no rollback).
* **Artifact double-check.** sha256 must match the pointer AND the artifact's
  own `.sig` must verify against the embedded key. Only then does it extract
  the artifact's `neo/install/install.sh` and hand off. If `$NEO_ETC` already
  pins a DIFFERENT publisher key, it stops before redeeming.

### Publisher side (one-time)

The release job emits `install.sh`, `.sig`, `.sha256` into the feed dir on
every publish once a feed host is configured (`NEO_FEED_HOST` or the org's
`domain_feed_host`); by hand: `tools/neo_release.py emit-bootstrap --feed
<dir> --feed-url https://<feed-host>/api/neo/feed --key <spec>`. The feed host
serves only `/install.sh{,.sig,.sha256}` and `/api/neo/feed/v1/*`
(`deploy/nginx/feed.conf.tmpl`; render with `tools/neo_nginx.py`).
Pointers carry an `expires_at`: 90 days on a new install, or what a super admin
picks in Settings ("Phone callers and update records").
`--pointer-ttl-days N` or `NEO_POINTER_TTL_DAYS` goes before that setting.
Republish within the window: a server that is behind refuses to update from an
expired record, and a new install is refused too. An install that existed before
this setting keeps signing records that never expire until someone picks a number.

## Manual install (artifact in hand)

```bash
sudo bash install.sh --artifact https://feed.example/api/neo/feed/v1/artifacts/neo-2026.11.09.1.tar.zst \
                     --pubkey publisher.pub \
                     [--feed https://feed.example/api/neo/feed --invite <code>] \
                     [--admin you@your-org.example] [--public-base https://neo.your-tailnet.ts.net]
```

`install.sh` is idempotent: re-running it with the same artifact just makes
sure the services are up; with a newer artifact it upgrades through the
updater (same rollback guarantees). It never rewrites an existing key in
`$NEO_ETC/neo.env` and refuses to replace a pinned publisher key.

## What it does

| step | effect |
|---|---|
| preflight | Ubuntu 24.04 (`--force-os` to override), ≥2 CPU, ≥4 GB RAM (3.5 GiB usable), ≥20 GB free |
| packages | python3-venv/dev, python3-cryptography, nginx, sqlite3, acl, zstd, ufw, nftables, unattended-upgrades; `--tailscale` adds the package only. **`tailscale up` is always a human step.** |
| users | service user `neo` (`--user`), app sandbox user `neo-apps` (`--apps-user`); the accounts `neo-turn-NN` in group `neo-turns` that every turn runs under, a super admin's too (`--turn-pool N`, default 16, via the release's `tools/turn_users_provision.sh`; `NEO_TURN_USER_PREFIX` / `NEO_TURN_GROUP` rename them). If they cannot be made the install **stops**; `--allow-shared-account` goes on without them, for one person who accepts that whatever takes over a turn can read every key on the server. What stops a person's leftover work is `/usr/local/lib/neo-turn-stop`, a root copy of `tools/turn_stop_root.py` that the same script installs, with its line in sudoers. |
| Claude settings | `/etc/claude-code/managed-settings.d/50-neo-send-guards.json`, owned by root, by a private copy of `tools/managed_settings_install.py` (`--remove` takes it away). It keeps the two send guards on in **every** Claude Code on this server, not only Neo's, whoever starts it, except root (root must not run files the service can write). An administrator's own `managed-settings.json` is left alone |
| turn firewall | one nftables table of its own (`inet neo_turns`), for the turn accounts only: no private or link-local network, no cloud metadata address, no other port of this server. `/usr/local/lib/neo-turn-firewall`, `neo-turn-firewall.service` (boot) and `neo-turn-firewall-refresh.timer` (every 5 minutes), by a private copy of `tools/turn_firewall.py`. If it cannot be set the install goes on with a WARNING and Settings > Updates shows "Not on". See docs/SELF-HOST.md "What a task can reach" |
| app launcher | `/usr/local/lib/neo-app-launcher`, one line in `/etc/sudoers.d/neo-app-launcher` and three sandbox users (`<apps-user>-1` to `-3`), by a private copy of `tools/app_launcher_install.py` (`--uninstall` removes all of it). Documents (Word, Excel, PowerPoint) are converted for previews in the same sandbox, without a network; where it is missing they are not converted, and Settings › Updates says so. The build and the checks of a local change run in it too, away from Neo's own account; where it is missing the change is refused. A signed update refreshes it; a local change may not touch `tools/app_launcher_*`, `tools/turn_users_provision.sh`, `tools/turn_stop_root.py`, `tools/managed_settings_install.py`, `tools/install_web_standby.sh`, `tools/turn_firewall.py` or `tools/nginx/` |
| hardening | If `ufw` is off: turned on, deny-in except SSH (port 22 and any other port in its settings or in `ssh.socket`, not one given only on `sshd`'s command line). If a saved rule could keep SSH out, opens it for some addresses, network cards or source ports only, or cannot be understood, the installer stops before touching the firewall and shows the rules. If `ufw` is on and closed by default: nothing in it changes, and an SSH port no rule opens is named in a warning. If it is on and lets everything in by default: closed except SSH, unless a rule limits SSH or cannot be understood (then left as it is, with a warning). What may go out is never changed; if it is blocked by default you get a warning, since Neo needs to reach the internet; sshd key-only **only if** an authorized key exists (validated with `sshd -t`; not unless the account that runs the installer, root included, has a key of its own that the SSH settings in effect accept, and not when loading the settings would move SSH to a port your firewall may keep closed). It says "key-only" only when the settings in effect show it, and otherwise warns with the settings that still let someone in without a key; unattended-upgrades on. `--skip-hardening` skips |
| trust | pins `$NEO_ETC/publisher.pub`; verifies the artifact's ed25519 signature (over the raw sha256 digest) with openssl **before** anything from it runs |
| env | `$NEO_ETC/neo.env` (0640 root:neo): fresh random `VULCAN_SESSION_SECRET` / `ECHO_APPROVAL_SECRET`, layout paths, `VULCAN_ENV=staging`, empty allowed-domains, `example.invalid` placeholders. No publisher/org values. Vault master key in `$NEO_DATA/credentials` (0600) |
| install | the verified artifact's own `neo/install/neo_update.py --first-install` (below); units `neo-web`, `neo-sessions`, `neo-updater.{service,timer,path}` rendered from `neo/install/units/` (plus any `--with` optional units, see the header of `install.sh`); nginx on **127.0.0.1:80 only** |
| first admin | a one-time `/setup?token=` link when the release ships the setup flow (`NEO_SETUP_TOKEN_FILE`; only the token's sha256 is stored), else with `--admin` a one-hour `/auth/dev-login` link for a super admin (works only while `VULCAN_ENV` is not `prod`) |

Upload limit: `NEO_MAX_UPLOAD_MB` in `$NEO_ETC/neo.env` (MB per file, default 1024). install.sh renders `/etc/nginx/neo-upload.conf` from it on every run (`neo/core/upload_limit.py`); both vhosts include it. See docs/SELF-HOST.md "Upload size limit".

Nothing listens publicly. Expose it privately: `tailscale up && tailscale serve --bg http://127.0.0.1:80`.

## Layout

```
$NEO_PREFIX/releases/<ver>/          root-owned, read-only to neo; one per release (3 kept, plus any a live process uses)
$NEO_PREFIX/current -> releases/<ver>  NEO_HOME: the code every unit runs
$NEO_PREFIX/venvs/<pkg>-<reqsha>/    shared venvs keyed by requirements hash;
                                     <release>/.venv links the app venv
$NEO_PREFIX/downloads/, snapshots/   packages and DB copies the updater reads back (root only)
$NEO_PREFIX/bin/neo_update.py        the stable updater copy (refreshed after each HEALTHY update)
$NEO_DATA/                           data: state.db, storage.db, workspaces/, jobs/,
                                     web-data/, voice/, static/, apps/, www/,
                                     credentials, update-status.json
$NEO_ETC/neo.env, publisher.pub      config + pinned key
```

Every prefix is a flag (`--prefix`, `--data`, `--etc`, `--web-root`) or the
matching environment variable; the defaults are at the top of `install.sh`.
Each release carries a `.neo-layout` naming `NEO_HOME`, `NEO_DATA`,
`NEO_ENV_FILE` and `NEO_USER`; the code reads every runtime path through
`neo.core.paths` from those, so a release directory holds code only.

## Updater: `neo_update.py`

```
neo_update.py --status                 # update-status.json
neo_update.py --check                  # feed check only (records available_version)
neo_update.py --auto                   # timer: honours org settings (mode/channel/window)
neo_update.py --install-now            # the "Install update" button: feed, ignore mode/window
neo_update.py --artifact F [--sig F.sig] [--first-install]
neo_update.py --from-request           # neo-updater.path: run a request the web app filed
```

Run as a non-root user (the web app), `--install-now` only files
`$NEO_DATA/update-request.json`; the root `neo-updater.path` unit picks it
up. One update, in order:

1. feed check (org settings `neo_update_mode` manual|auto, `neo_update_channel`,
   `neo_update_window` `HH:MM-HH:MM`), download, **verify signature** against
   the pinned key, check `min_upgrade_from`
2. unpack to `releases/<ver>` (single top dir, no traversal/devices, per-file
   sha256 against the manifest), build/reuse venvs
   (a version already on disk is replaced only when no live process uses it, else refused)
3. if `allow_neo_mods` is on: replay local mods (`tools/neo_localmods.py replay`).
   A conflict **pauses** the update; nothing is flipped
4. drain in-flight turns, stop units, **snapshot every sqlite DB** (backup API)
5. migrations → flip `current` → start units → `/healthz` + unit-active + SPA smoke
6. **any failure** in 5: stop, flip back, restore the snapshot, start, confirm
   healthy, record `rolled_back` (exit 3). If the rollback is also unhealthy the
   state is `failed` and it says so loudly (exit 2)
7. success: refresh `$NEO_PREFIX/bin/neo_update.py`, prune to 3 releases / 3 snapshots
   (a release or venv a live process still uses stays until a later update; the log names the process ids)

Exit codes: 0 ok, 2 error, 3 rolled back, 4 paused. Status lives in
`$NEO_DATA/update-status.json` (`state`, `current_version`,
`available_version`, `last_result`, `history`, and `release_names`: build number to
public name, only for showing).

## Testing artifacts

`build_test_artifact.py` builds an artifact byte-compatible with
`tools/neo_release.py` but **skips the leak gate** and signs with a throwaway
key (`keygen`). `--break` produces a release whose web server exits at
startup, to prove rollback. Never publish one to a feed.

Unit tests: `neo/web/tests/test_neo_update.py`.

## Moving an old source-checkout box

A box that ran Neo straight from a git checkout moves by a FRESH install plus
a data import. On the new install:

```bash
sudo neo-setup restore <archive.tar.zst>                 # an archive of the old box
sudo neo-setup restore --from-legacy <old repo root>     # the old checkout on this disk
#   [--old-home <old service home>]  [--apply]   (default is a dry-run plan)
```

The importer copies (never moves) the databases, workspaces, jobs, app
records and recordings into `$NEO_DATA`, rewrites stored paths, merges the old
env files into `$NEO_ETC/neo.env` (renamed keys; conflicts are reported) and
leaves the source untouched. The old folder and setting names are spelled in
exactly one module, `neo/install/legacy_map.py`; where the old checkout and the
old home are is given or found on the disk, never built in.

The old service user's crontab is ported by `neo/install/cron_port.py`. It knows
only the jobs of the product itself. What it should do with a job of your own
goes in a file on that server, `$NEO_ETC/cron-port-rules.json`, owned by root and
writable by nobody else:

```json
{"version": 1, "rules": [
  {"match": "nightly_report\\.py", "verdict": "PORT", "name": "nightly-report",
   "why": "still wanted", "outward": true, "needs": ["file:nightly_report.py"]},
  {"match": "old_sync\\.sh", "verdict": "DROP", "why": "replaced"}
]}
```

`cron_port.py plan` prints the verdict per job and changes nothing.
