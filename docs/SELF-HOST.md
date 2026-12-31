# Self-host Neo

There are three ways to install Neo on your own server without an invite:

- **From source, one command** (works for everyone): clone this repository onto
  the server and run `neo/install/source_install.py`. See "Install from source,
  one command" below.
- **From a publisher's open channel**: one command, if a publisher runs an open
  channel. See "Install from an open channel" below.
- **From source, by hand**: build a release from this tree on any machine, sign
  it with your own key, and install it. Your server then trusts only your key.
  Steps 1 to 5 below. The one-command installer does exactly these steps.

## Install from source, one command

On a fresh Ubuntu 24.04 server (2 CPUs, 4 GB RAM, 20 GB disk), with Node.js 20
and zstd installed (step 0 below) and this repository cloned:

```bash
sudo python3 neo/install/source_install.py --admin-email you@yourcompany.com \
     --domain neo.example.com
```

This installs a production server (`--env prod` is the default of this
command), so Neo can send mail as soon as you set a mail server (step 5). For
a test copy that must never send anything, add `--env staging`. The choice is
written on the first install and a re-run does not change it: to change it
later, edit `VULCAN_ENV` in `/etc/neo/neo.env` and restart Neo. <!-- install-path-ok: documented install layout -->

Leaving `--domain` out does not by itself keep the server private. If the
server has a public IPv4 address of its own, the installer gives it a free
HTTPS address, `https://203-0-113-10.sslip.io`, and opens ports 80 and 443. If it has
none (it sits behind NAT), or the certificate check cannot reach it, the server
stays private and you reach it over an SSH tunnel or tailnet. To keep it
private in every case, put `-- --access private` at the end of the command.

Add `--plan` to see every command it would run, without root and
without changing anything. Anything after `--` goes to `install.sh` unchanged.

It makes a signing key for this server in `/etc/neo/source-signing` (once, mode <!-- install-path-ok: documented install layout -->
0600, reused for updates), runs `npm ci`, builds a release from the checkout,
verifies it, and runs `install.sh --artifact ... --pubkey ...`. The checks in
`install.sh` are the same as for any package: it verifies the signature before
it runs anything from the release, and it will not replace a key that is
already pinned.

What you trust here: the build and `install.sh` run as root straight from your
clone, and so do the install scripts of its npm packages. The key made on this
server only proves that the package did not change after it was built. So keep
the clone in root's or your own home folder. The command stops when the user
Neo runs as can change the clone.

**What a source install proves.** The signing key is made on your server, so
the signature shows the package was not changed between the build and the
install. It does not show who wrote the code. Nobody else vouches for it, so
read what you cloned. The script says this when it starts and records it in
`/etc/neo/install-provenance.json` (`"verified_by_publisher": false`). It <!-- install-path-ok: documented install layout -->
refuses a server that was installed from a publisher's invite or channel,
because that server already trusts the publisher's key.

Then go to step 5 to finish setup. To update: `git pull`, then run the same
command again (it picks the next version number).

## Install from an open channel

A publisher that has turned on its open channel serves a signed installer at
`/install-open.sh` on its feed host. On a fresh Ubuntu 24.04 server:

```bash
curl --proto '=https' --tlsv1.2 -fsSL https://<feed-host>/install-open.sh | sudo bash
```

To read it before you run it (recommended):

```bash
curl --proto '=https' --tlsv1.2 -fsSLO https://<feed-host>/install-open.sh
sha256sum install-open.sh    # compare with install-open.sh.sha256 from the publisher
sudo bash install-open.sh --email you@yourcompany.com
```

It asks one thing, your email address, which becomes the first admin. It needs
no invite and refuses one if you pass it. Add `--channel beta` for the beta
channel; the default is `stable`.

The publisher's public key is built into the script. The script downloads the
signed channel pointer and the release, and refuses to install unless both
signatures verify against that key and the release's sha256 matches the
pointer. There is no option to skip this. A server that already trusts a
different key is refused, and so is a release older than the one installed.

An open install follows the same feed without an invite, and checks the same
signatures. Update it in Settings > Updates, or run the same command again. An
install from before this was added gets it when you run the command once more.
Then go to step 5 to finish setup.

For publishers (the whole process is in [Release your own Neo](RELEASING.md)):
turn on `feed_open_channel` in the org settings (with
`publisher_enabled` on). The release job writes `install-open.sh` next to
`install.sh` every time it publishes. Until the setting is on, the open
installer and its feed paths answer 404. The invite installer (`install.sh`)
and its invites work as before. To serve the open channel from a static HTTPS
host instead, copy `install-open.sh` and the feed's `v1/channels/<channel>.json`
and `.json.sig`, and `artifacts/<release>` and `.sig`, to
`<feed-url>/v1/open/channels/` and `<feed-url>/v1/open/artifacts/`, where
`<feed-url>` is the address given to `neo_release.py emit-bootstrap --feed-url`.

## Build and install from source

## What you need

- A build machine with Python 3.11 or newer, the `cryptography` package,
  Node.js 20 or newer with npm, and `zstd` (optional; without it the release is a
  `.tar.gz`).
- A server running a fresh Ubuntu 24.04 with at least 2 CPUs, 4 GB of RAM and
  20 GB of free disk, where you can run commands as root.

## 0. Install Node.js 20 and zstd

Stock Ubuntu 24.04 has no `node`, and its apt package is version 18, which is
too old. Install Node 20 from NodeSource, and `zstd` for a `.tar.zst` release:

```bash
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt-get install -y nodejs zstd
node --version    # must print v20 or newer
```

The build checks this before it starts the web app build and stops with a
clear message when `node` is missing or older than 20.

## 1. Make a signing key

Run this once. Put the key OUTSIDE the source tree: a key inside the tree is
swept into the next build, and the leak check correctly refuses to build it.
`keygen` refuses an `--out` inside a git work tree or the source tree. Keep
`publisher.key` private and safe: every future update must be signed with it.

```bash
python3 tools/neo_release.py keygen --out ~/neo-keys
```

This writes `~/neo-keys/publisher.key` (private, mode 0600) and
`~/neo-keys/publisher.pub` (public; it goes on the server).

## 2. Build the web app's dependencies

The release includes the web app. The build fails on purpose if the web app
cannot be built, so install its dependencies first:

```bash
(cd web && npm ci)
```

## 3. Build a signed release

The source tree does not need to be a git repository. Build straight from the
directory:

```bash
python3 tools/neo_release.py build --from-dir . \
    --version 2026.12.17.1 --key ~/neo-keys/publisher.key --out ./dist-releases
```

- The version is the build number and must look like `YYYY.MM.DD.N`. Use a
  higher number for each new build.
- People see it as `Neo 3.7 (build 2026.12.17.1)`. The name comes from
  `neo/install/RELEASE_NAME` and is only shown. Updates compare the build
  number, so never pass `3.7` as the version.
- When no leak roster file exists, the build says so in one line and goes on
  with the generic leak checks. That is normal for a self-build.
- The output is `dist-releases/neo-<version>.tar.zst` and a matching `.sig`
  file. Check it with
  `python3 tools/neo_release.py verify dist-releases/neo-<version>.tar.zst --pubkey ~/neo-keys/publisher.pub`.

## 4. Install on the server

Copy the release, its `.sig` file, `~/neo-keys/publisher.pub` and
`neo/install/install.sh` to the server, keeping the release and its `.sig` in
the same directory. Then, on the server:

```bash
sudo bash install.sh \
    --artifact ./neo-2026.12.17.1.tar.zst \
    --pubkey ./publisher.pub \
    --admin-email you@yourcompany.com \
    --domain neo.example.com \
    --env prod \
    --yes
```

- `--domain` is the public host name. Point its DNS at the server first: the
  installer gets an HTTPS certificate for it. Without it, a server with a
  public IPv4 address of its own gets a free public address,
  `https://203-0-113-10.sslip.io`, and any other server stays private. AWS,
  Google Cloud and Azure usually give the server only a private address, so use
  `--domain` there.
- `--access private` keeps the server private in every case: you reach it over
  an SSH tunnel. `--access tailscale` puts it on your tailnet instead.
- `--env` is `prod` or `staging`. Outbound mail is only sent when it is `prod`.
  `install.sh` run by hand defaults to `staging`, so pass `--env prod` for a
  real server.
- `--yes` never stops to ask: it uses the defaults and fails on anything it
  must be told, such as a missing `--admin-email`.

The installer checks the signature against your key before it runs anything
from the release. It ends with a summary.

## 5. Finish setup

The first admin finishes setup from a one-time link. Neo emails that link when
the server can send mail (`NEO_SMTP_URL` in `$NEO_ETC/neo.env`, the instance env file; `$NEO_ETC` and `$NEO_HOME` are the config and install directories `install.sh` chose for this box). A self-hosted
server usually has no mail set up yet, so the summary prints the command that
shows the link in the terminal instead:

```bash
sudo neo-setup link
```

The setup page also asks for a code sent to your email. With no mail set up,
press the button that makes the code on the server, then read it there:

```bash
sudo neo-setup show-code
```

Open the link (through your SSH tunnel or tailnet if the server is private)
and follow the setup page.

Neo can only answer once it has an AI account. If you skipped that step, either
connect a Claude seat in Settings, Claude seat, or add the organization's
Anthropic API key in Settings, Models (no restart needed). You can also set the
key on the server: add `ANTHROPIC_API_KEY=<your key>` to `$NEO_ETC/neo.env` and
run `sudo systemctl restart neo-web neo-sessions`.

## What a new install keeps closed

Two choices start on the careful side. A super admin changes them in Settings
("Phone callers and update records"):

* A phone caller counts as a member only when the phone company confirms the number
  (STIR/SHAKEN level A). Others hear that the call could not be confirmed.
  `VOICE_STIR_REQUIRED=true` in `neo.env` keeps this on whatever the setting says.
* If you publish releases, a signed update record expires after 90 days.

An install that existed before these settings keeps what it did until someone chooses.

## Connections and Neo apps

Next, connect the services you use: see [Connections](CONNECTIONS.md). To let
app pages open, set up an address for them: see
[Neo apps](APPS.md#pages-need-their-own-address).

## Desktop apps

A desktop app older than 0.8.0 leaves its browser connection unlocked, so Neo does not use
that browser. The computer stays listed and can be updated from Settings.
`NEO_ALLOW_OLD_DESKTOP=true` in `neo.env` uses it anyway.

The desktop apps are optional: Neo works in the browser. The Mac app is on the
[latest release](https://github.com/Nucleos-LMS/Neo/releases/latest), with a
`SHA256SUMS` file to check the download. It needs macOS 13 (Ventura) or newer. Windows app: coming soon. Until then,
use Neo in the browser on Windows. What follows is about offering the apps from
your own server.

**Installed from a release.** The release does not contain the apps, only a
signed list of them. The first time somebody downloads one, your server gets
the file from the update feed, checks it against that list, and then hands it
out from its own address. The first person waits a few minutes and sees "Still
downloading"; after that it is immediate. It needs about 1 GB of free disk.

If your server has no internet access, put the files there yourself. On a Mac
or Linux computer with internet, in an unpacked copy of the same release:

```bash
python3 -m neo.core.desktop_files fetch \
  --feed https://<feed host>/api/neo/feed --out ~/neo-desktop-bundle
```

Copy the contents of that folder into `$NEO_DATA/desktop-bundle/` on the
server, readable by the Neo user. Each file is checked against the server's own
signed list before it is used. Do this again after an update that brings a new
app version. To see what the server has, run this in the release folder as the
Neo user, with the same `NEO_DATA`:
`python3 -m neo.core.desktop_files status`.

**Installed from source.** A source install does not include the apps,
so the home page says they are not published on this server yet. You can build
both on Linux, from this checkout, with Node.js 20. The script installs its
build tools itself, at the exact versions in `desktop/package-lock.json`, and
stops with a message if it cannot:

```bash
rm desktop/update_pubkey.pem desktop/update_pubkey_spare.pem
NEO_PUBLIC_BASE_URL=https://neo.example.com \
NEO_DESKTOP_LEGACY_ECHO=0 \
NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES=1 \
NEO_LEAK_ALLOW_NO_ROSTER=1 \
  bash tools/publish_desktop.sh --out ~/neo-desktop
git checkout -- desktop/update_pubkey.pem desktop/update_pubkey_spare.pem
```

- The first line takes out the Neo project's own update keys, and the last one
  puts them back. Apps with those keys inside accept only updates the project
  signed, so with them in place the script refuses a build you cannot sign.
- `NEO_PUBLIC_BASE_URL` is your server's address; the apps connect to it.
- `NEO_DESKTOP_LEGACY_ECHO=0` skips files that only very old installs need.
- `NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES=1` lets the apps take later updates from
  your server without a signed update list. Anyone who can write files on your
  server can then change the apps on your Macs. To prevent that, pin a key of
  your own instead: put its public half in `desktop/update_pubkey.pem` (a spare
  goes in `desktop/update_pubkey_spare.pem`), leave this setting out, and sign
  each update list. The steps are in `desktop/README.md` under "Update keys".
- `NEO_LEAK_ALLOW_NO_ROSTER=1` lets the leak check run without a list of
  private names. To check for your own names, copy
  `neo/release/leak_roster.example` instead and fill it in.

Then put the files where your server offers them (`$NEO_DATA` is the data
directory `install.sh` chose for this box):

```bash
sudo install -d -m 0755 "$NEO_DATA/static/desktop"
sudo install -m 0644 ~/neo-desktop/* "$NEO_DATA/static/desktop/"
```

Reload the home page and the downloads appear. The script prints a warning for
each part it had to leave out:

- The Mac `.zip` needs `rcodesign` in `~/bin`. Without it, Macs install with
  the command shown in Settings, Desktop app.
- The Windows `Neo-Setup.exe` needs `makensis` from electron-builder's
  download cache. Without it, Windows installs with
  `/static/desktop/install.ps1`.
- `cloudflared`, which the apps use to connect their browser to your server, is
  bundled only when it is in `desktop/vendor-cache/`, in the exact version
  named in `tools/cloudflared.sha256`. Otherwise install it on each computer.

The apps are not notarized by Apple or signed for Windows, so both systems warn
the first time one is opened. To update, build again from a newer checkout and
copy the files the same way.

## The iPhone and iPad app

The app asks for your server's address and works with any Neo. Signing in with
Google or Microsoft, and connecting a service, opens the iPhone's own sign-in
sheet, and the answer has to come back to the app. There are two ways:

- **By a one-time address of the app's own kind.** Works in every version of the
  app and on iOS 15 and later. It has one weakness: a hostile app that is already on
  the same phone can open such a sheet itself, pretend to be Neo, and get into
  the account of a person who completes that sign-in.
- **At an https address the app is signed for.** iOS lets no other app wait
  there. It needs iOS 17.4 or later, an app signed for such an address, and that
  address in this server's settings (see below). No address is built in yet, so
  today this is only for people who sign their own copy of the app. The host of
  the address is not told the sign-in code: the code sits behind a `#`, which browsers do
  not send. The phone itself asks Apple whether the app belongs to that host;
  your server asks nobody.

An app that can use the second way does. By default the first stays open for
every other app, **and so stays open to a hostile app as well**. To close it:

```
NEO_APP_RETURN=https
```

Set it only together with `NEO_APP_RETURN_ADDRESS` below: without an address no
app can use either way. Then other apps, and iPhones and iPads before iOS 17.4, can no longer sign in
with Google or Microsoft or connect a service inside the app. They are told why,
once they have closed the app and opened it again after the change. Before you
set it, make sure everyone who uses such a device, admins included, has a
password that works on this server. An emailed code is no replacement: it only
signs in personal accounts, never people of your organization. Browsers and the
desktop app are not affected.

With either way, a new connection is asked about first: a page names the
service, the Neo account and your server, and nothing is taken from the service
until the person presses Connect. That protects only a person who reads it.

If you sign and publish your own copy of the app, name its address (several are
separated by commas): `NEO_APP_RETURN_ADDRESS=https://app.example.org/neo-app/return`.
The path must be `/neo-app/return`, the host in small letters and without a port.
Use a host that serves nothing but Apple's association file.

## Upload size limit

Each server picks its own attachment limit with one setting in
`$NEO_ETC/neo.env`, in MB per file. The default is 1024 (1 GB).

```bash
NEO_MAX_UPLOAD_MB=1024
```

That one value drives the app's own cap, the composer's check before a file
is sent, and nginx's `client_max_body_size` (the limit plus 16 MB of headroom,
written to `/etc/nginx/neo-upload.conf`). A value that is not a positive whole
number is logged and the default is used. `NEO_MAX_UPLOAD_BYTES`, if set,
still overrides it.

After changing it, re-run the installer (it re-renders the nginx file), or do
the two steps by hand:

```bash
sudo python3 "$NEO_HOME/vendor/neo/core/upload_limit.py" nginx \
  --env-file "$NEO_ETC/neo.env" --out /etc/nginx/neo-upload.conf \
  && sudo nginx -t && sudo systemctl reload nginx
sudo systemctl restart neo-web neo-sessions
```

A file that would leave the server too little free space makes Neo clear
temporary files first. If there is still no room the file is refused. How much
stays free is a setting: see [Storage](STORAGE.md).

## Updating

Build a new release with a higher version (step 3), copy it to the server and
run the installer again with the same `--pubkey`. A different key is refused,
so keep using the key from step 1.

### Coming from a release where turns shared Neo's account

Neo now runs every turn, an administrator's too, under a Linux account that holds no
key (`neo-turn-NN`), and **refuses turns when it cannot**. It never goes back to the
shared account by itself. The first update to this release is still done by the old
updater, which does not make these accounts. If they are missing, run this once, after
the update:

```bash
sudo bash /opt/neo/current/tools/turn_users_provision.sh 16  # install-path-ok: documented install layout
sudo python3 -I /opt/neo/current/tools/managed_settings_install.py --code-dir /opt/neo/current  # install-path-ok: documented install layout
sudo apt-get install -y nftables
sudo python3 -I /opt/neo/current/tools/turn_firewall.py install  # install-path-ok: documented install layout
```

One account belongs to one person for good, so use a number above the people you
expect; run it again with a higher number to add more. Later updates do these steps, except
installing nftables. (Names of your own: add `--env-file`, `--group` and `--service-user`.)

What changes for you:

- Anything that sends or publishes asks you first and shows what goes out, also when you
  are the administrator.
- A turn can no longer edit Neo's code in place. It sends the change, you see all of it,
  and after your yes Neo tests it and posts the usual card.
- In a browser you are signed in to, clicking and typing on known mail, chat and social
  sites needs your yes, once for that task and site. `NEO_SEND_SITES` in `neo.env` adds
  sites of your own.
- A turn that changes an app other people can open asks you first and shows the change.
  Files that are not text it cannot change there.
- Apps that use your own browser ask once more for each script.
- A turn can read Neo's own pages in your browser but never click or type on them, with or
  without a yes: that is where you say yes. For another site it opens a new tab.
- The Home VM is the exception: Neo sees only its screen, not which page is open. Do not
  stay signed in to Neo inside it. A yes for the Home VM covers all it is signed in to.
- The Approve and Deny links in a mail or chat now ask you to sign in to Neo first.
- The second command writes a root-owned settings file for Claude Code. It applies to
  **every** Claude Code on that server: other people who use it there get the same two
  questions before a mail or a shared post. A Claude that root runs is left out, because
  root must not run files the Neo service can write. To take it away:
  `sudo python3 -I /opt/neo/current/tools/managed_settings_install.py --remove` <!-- install-path-ok: documented install layout -->

A release you built yourself (unsigned) gets none of these steps from an update,
only a `NOT CHECKED` line: run the commands after each one. The settings file calls checks that
belong to the Neo service, so an administrator who is not root and uses Claude Code on
that server runs code the service can change. Use a separate computer for that if it
matters to you.

To go on with one shared account anyway, put `NEO_ALLOW_SHARED_ACCOUNT=1` in `neo.env`
and restart Neo. Whatever takes over a turn, a hostile email for example, can then
read every key on the server and send as you. The turn firewall below is off then too:
rules for that account would stop Neo itself.

### What a task can reach

The firewall covers the turn accounts only. Other accounts, ufw and Docker's rules are
left as they are. A task can reach:

- the internet, as before. **This does not stop a task from sending data out**;
- Neo's own port and the name servers in `/etc/resolv.conf`;
- ten ports of its own out of 21000 to 21999 on this server, for a test server it starts
  itself (`$NEO_TURN_PORTS` tells it which). Every member has a separate account, so one
  member's task cannot open another's. A test server on another port
  does not answer, and neither does a browser driven over a random port (Puppeteer and
  Selenium do that; give them a port in the range, or Puppeteer `pipe: true`).
  `NEO_TURN_OWN_PORTS=low-high` changes the range: with fewer than ten ports for each
  turn account everybody gets less. A port on which another account already listens
  stays refused;
- this server's public address on ports 80 and 443, also where ufw or your cloud's
  firewall limits who may come in from outside.

Private and link-local networks, the cloud's metadata addresses, the public IPv6 network
this server is plugged into and every other port of this server are refused, also through
a name that points there. To open an inner tool, put it in `neo.env`; a task can reach it
within five minutes and Settings > Updates lists it. Neo itself reads the line when it
starts, so restart Neo after a change, above all after you remove an address:

```
NEO_TURN_INNER_ALLOW=10.0.0.5:443,10.2.0.0/24:8080,[fd12::5]:443,127.0.0.1:5432
```

Every task of every member can then reach it, and so can what Neo itself opens for a task
or an app's settings. Names are not accepted, because whoever
runs the name decides where it points. Metadata addresses cannot be opened.
`NEO_TURN_FIREWALL=0` switches the firewall off.

What Neo's own service, a stored app and the server's browser open for a task goes through
the same rule inside Neo. The live pane opens an inner host only when you name it in
`NEO_PANE_INTERNAL_HOSTS`, the other browsers on this server follow `NEO_TURN_INNER_ALLOW`,
and an app only with an approved private network of its own.

Not covered: a browser on a member's own computer, which sees that computer's network, and
programs that listen on a socket file instead of a port. An inner computer that has a
public IPv4 address counts as the internet. The IPv6 network this server is plugged into
is learned from the router, so it can stay open for the first half minute after a start,
and up to five minutes after it changes. Two kernel modules leave a gap: with `smc` a task
can find out whether an inner port is open and may read what that program says first; with
`rxrpc` it can send UDP packets of that protocol's form to inner addresses.

- **No nftables, or a kernel that refuses it:** nothing else is tried. The install or
  update says so, and Settings > Updates shows "Not on" with the reason. After
  `sudo apt-get install nftables` it switches itself on within five minutes.
- **Docker or another container:** the rules need the `NET_ADMIN` right, which containers
  do not have by default, and there is no systemd to set them again. Without it Settings
  shows "Not on", and a task can reach your Docker networks and your LAN. Either block
  those on the host, or give the container `NET_ADMIN` and run
  `python3 -I <release>/tools/turn_firewall.py install` as root at every start, and its
  `apply` every five minutes.
- **See the rules:** `sudo nft list table inet neo_turns`.
- **Remove all of it:**
  `sudo python3 -I /usr/local/lib/neo-turn-firewall/turn_firewall.py remove`. The next
  signed update puts it back unless `NEO_TURN_FIREWALL=0` is set.

## A restore that cannot finish

While a restore is half done, Neo's data is neither the old nor the new one. So Neo and
your service apps do not start, and Neo does not update, until a restore has finished.
Normally you run the same `neo-setup restore ... --apply` again; it goes on where it
stopped. When no restore can finish (the backup is lost, for example), go back to the
data from before it:

1. Stop everything: `sudo systemctl stop 'neo-*'`.
2. The databases from before are in `snapshots/restore-<number>/` in Neo's data folder,
   with `.pre-restore` at the end of their names. That folder is for root only. Put each
   one back over the database it came from. For `state.db`, with the two folders filled in:

   ```bash
   sudo cat <restore folder>/state.db.pre-restore | sudo -u neo tee <data folder>/state.db >/dev/null
   sudo rm -f <data folder>/state.db-wal <data folder>/state.db-shm
   ```

   When there is also a `state.db.pre-restore.2` or higher, look at the times
   (`sudo ls -l <restore folder>`): use the one from just before the first try of this
   restore; later ones hold what the restore had already put there. When the one you use
   has a file next to it with the same name and `-wal` at the end, the old database was
   damaged; put that one back as `state.db-wal` the same way, after the `rm`. Do the same
   for `migrations-applied.json.pre-restore`. Other files the restore replaced lie next to
   the new ones, also with `.pre-restore` at the end: rename those back.
3. Remove the note that keeps Neo down: `sudo rm /opt/neo/restore-not-finished.json`. <!-- install-path-ok: documented install layout -->
4. Restart the server.

Do not remove the note without step 2: Neo would run on half-restored data.

## Putting a backup back

This puts back the folder that step 3 of "Removing Neo" (below) makes. Neo must be installed
on the server, in the same folders as before and in the same version or a newer one.
On a new server, install Neo first and copy the backup folder there as root.

**1. Look at the plan.** This changes nothing. Use your own folder name.

```bash
sudo neo-setup restore-backup /root/neo-backup-20260131-120000  # install-path-ok: root's own folder
```

**2. Stop Neo, then put the copy back.** While Neo runs, the command refuses. It needs
as much free disk space as the backup uses.

```bash
sudo systemctl stop 'neo-*'
sudo pkill --ns 1 --nslist pid -u neo
sudo neo-setup restore-backup /root/neo-backup-20260131-120000 --apply  # install-path-ok: root's own folder
```

It ends with `RESTORED`. If a step fails, it puts everything back as it was and says so.

**3. Start Neo.** `sudo reboot` starts it. If you had taken out the scheduled jobs, put
each copy back with `sudo crontab -u <account> /root/neo-cron-<account>`. <!-- install-path-ok: root's own folder -->

Good to know:

- What was there before is not deleted. It is moved to a folder ending in
  `.before-restore-<time>`, which the command prints. Delete it when all is well.
- People, passwords and permissions are again what they were on the day of the copy.
  Someone you removed after that day is back: remove them again.
- A message that was already due is not sent by itself, because it may have gone
  out after the copy was made.
- The address, folders and publisher key of the server stay its own.
- On a new server, start each app again from its page. The copy holds what the apps
  saved, not their service files.
- `neo-setup restore` is something else: it takes over a box from before the
  packaged install.

## Removing Neo

This takes off what `install.sh`, its helpers and your apps put on the server, in
the default places. Removal is by hand because a mistake here deletes data, so do
it in four steps, one at a time, and read what each one prints. Go on to step 4 only
after step 3 has said `COPIED to`. Do not restart the server between steps 2 and 4:
that starts Neo again.

**1. Look first.** Neo's names start with `neo`, and so may something of yours.

```bash
sudo sh -c 'ls -d /etc/systemd/system/neo-* /var/lib/neo-app-* /etc/nginx/sites-enabled/* /etc/nginx/conf.d/*; ls -ld /opt/neo /etc/neo /var/lib/neo  # install-path-ok: the documented removal list'
getent passwd | grep '^neo'
sudo sh -c 'findmnt -rno TARGET | grep -E "^/(opt|etc|var/lib)/neo"  # install-path-ok: the documented removal list'
```

Stop here and leave out or change a line below if this shows anything that is not Neo's:

- **Services.** The steps below name the installer's own (`neo-web`, `neo-voice`, ...)
  and every service called `neo-app-...` (your apps), `neo-engine-...` or
  `neo-promote-...` (jobs Neo started). The full list is in the first line of step 2.
  A service of yours with one of these names would be stopped and its file deleted
  (`neo-engine-...` and `neo-promote-...` are only stopped). The backup does not hold
  service files, so copy or rename yours first. If you leave out a name instead, leave
  it out of steps 2, 3 and 4.
- **Web server.** nginx's `neo`, `neo-public`, `conf.d/neo-web-upstream.conf` and
  `conf.d/echo-managed.conf` are Neo's and go, with anything you added to them.
- **App data.** Everything called `/var/lib/neo-app-...` goes. <!-- install-path-ok: documented install layout -->
- **Accounts.** An account is removed only when it has the comment Neo gives it
  (`Neo service`, `Neo app sandbox`, `Neo turn sandbox 01`). If you had a login
  called `neo` before you installed, Neo used that one and it stays, with its
  scheduled jobs and any program still running: look through `sudo crontab -l -u neo | cat -v`
  and `ps -u neo` yourself.
- **Links and disks.** If one of the three folders is a link (`->`), only the link
  goes: delete what it points at yourself. If one is a disk, or has a disk mounted
  in it, everything on that disk goes: unmount it first if it holds anything else.
- **Other places.** If you installed with other folders or another account name
  (`--data`, `--prefix`, `--user`), put yours in every line below.

**2. Stop everything.** This also ends what Neo's own accounts still run, and takes
out their scheduled jobs. It prints little, and takes up to seven minutes if Neo is
answering someone: let it finish. A copy of the scheduled jobs is kept in `/root/neo-cron-<account>`. <!-- install-path-ok: root's own folder -->

```bash
for u in updater web web-standby sessions password-mail app-keys setup-mail slack email-poll email-send email-watchdog triage monitor disk-reaper github-token readai-sync usage-report voice voice-tunnel cert-renew look-for-app-data; do sudo systemctl stop "neo-$u.path" "neo-$u.timer" "neo-$u.service" 2>/dev/null; done
sudo systemctl stop 'neo-app-*.service' 'neo-engine-*.service' 'neo-promote-*.service'
for u in $(getent passwd | awk -F: '($1=="neo" && $5=="Neo service") || ($1~/^neo-apps(-[0-9]+)?$/ && $5=="Neo app sandbox") || ($1~/^neo-turn-[0-9]+$/ && $5~/^Neo turn sandbox [0-9]+$/) {print $1}'); do sudo sh -c 'umask 077; if crontab -l -u "$1" >/dev/null 2>&1; then crontab -l -u "$1" >> "/root/neo-cron-$1" && crontab -r -u "$1"; fi  # install-path-ok: root keeps a copy' sh "$u"; sudo pkill --ns 1 --nslist pid -u "$u"; done
sleep 5
```

**3. Back up.** This needs as much free disk space as Neo uses. It ends with
`COPIED to` and a folder. If it does not, or the sizes look too small, stop: nothing
is deleted yet. If it says `STILL RUNNING`, it copied nothing: do step 2 again. To
put the copy back later, see "Putting a backup back" above. Not copied are `/opt/neo` (the code, and the snapshots made before updates) and web server <!-- install-path-ok: documented install layout -->
or service files you edited yourself.

```bash
sudo sh -c 'set -e; r=$(systemctl list-units "neo-*.service" --state=active,activating,deactivating,reloading --no-legend --plain); if printf "%s\n" "$r" | grep -E "^neo-((updater|web|web-standby|sessions|password-mail|app-keys|setup-mail|slack|email-poll|email-send|email-watchdog|triage|monitor|disk-reaper|github-token|readai-sync|usage-report|voice|voice-tunnel|cert-renew|look-for-app-data)[.]service|(app|engine|promote)-)"; then echo "STILL RUNNING: do step 2 again"; exit 1; fi; d=/root/neo-backup-$(date +%Y%m%d-%H%M%S); mkdir -m 700 "$d" "$d/apps" "$d/private-apps"; cp -a /etc/neo/. "$d/etc"; cp -a /var/lib/neo/. "$d/data"; for p in /var/lib/neo-app-*; do [ -L "$p" ] || [ ! -e "$p" ] || cp -a "$p" "$d/apps/"; done; for p in /var/lib/private/neo-app-*; do [ -L "$p" ] || [ ! -e "$p" ] || cp -a "$p" "$d/private-apps/"; done; du -sh "$d"/*; echo "COPIED to $d"  # install-path-ok: the documented removal list'
```

**4. Remove.** Nothing below asks again. In this order: the services, what the apps
left in memory (their stored credentials included), the web server's Neo pages and
two helpers, then code, settings and **data**, which cannot be undone, and last the
accounts. If `userdel` says an account is still in use, a program of it is still
running: `ps -u <account>` shows it; end it and run the last two lines again.

```bash
for u in updater web web-standby sessions password-mail app-keys setup-mail slack email-poll email-send email-watchdog triage monitor disk-reaper github-token readai-sync usage-report voice voice-tunnel cert-renew look-for-app-data; do for k in path timer service; do sudo systemctl disable --now --quiet "neo-$u.$k" 2>/dev/null; sudo rm -f "/etc/systemd/system/neo-$u.$k"; done; done
for u in $(systemctl list-unit-files 'neo-app-*.service' --no-legend --plain | awk '{print $1}'); do sudo systemctl disable --now --quiet "$u"; sudo rm -f "/etc/systemd/system/$u"; done
sudo systemctl daemon-reload
sudo sh -c 'rm -rf /run/neo-app-*-cred /run/neo-app-*-netrelay /run/private/neo-app-*-netrelay /run/neo-app-launcher'
sudo rm -f /etc/nginx/sites-enabled/neo /etc/nginx/sites-available/neo
sudo rm -f /etc/nginx/sites-enabled/neo-public /etc/nginx/sites-available/neo-public /etc/nginx/neo-upload.conf
sudo rm -f /etc/nginx/conf.d/neo-web-upstream.conf /etc/nginx/conf.d/echo-managed.conf
sudo nginx -t && sudo systemctl reload nginx
sudo rm -f /usr/local/bin/neo-setup /etc/sudoers.d/neo-turn-users
sudo rm -f /etc/claude-code/managed-settings.d/50-neo-send-guards.json
sudo rm -rf /usr/local/lib/neo-app-launcher /etc/sudoers.d/neo-app-launcher
[ ! -f /usr/local/lib/neo-turn-firewall/turn_firewall.py ] || sudo python3 -I /usr/local/lib/neo-turn-firewall/turn_firewall.py remove
sudo sh -c 'rm -rf /opt/neo /etc/neo /var/lib/neo  # install-path-ok: the documented removal list'
sudo sh -c 'rm -rf /var/lib/neo-app-* /var/lib/private/neo-app-*  # install-path-ok: what your apps saved'
for u in $(getent passwd | awk -F: '($1=="neo" && $5=="Neo service") || ($1~/^neo-apps(-[0-9]+)?$/ && $5=="Neo app sandbox") || ($1~/^neo-turn-[0-9]+$/ && $5~/^Neo turn sandbox [0-9]+$/) {print $1}'); do sudo pkill -KILL --ns 1 --nslist pid -u "$u"; sleep 1; sudo userdel "$u"; done
sudo groupdel neo-turns
```

The installer also turned on `ufw` if it was off (SSH only, plus 80/443 for a public name),
wrote `/etc/ssh/sshd_config.d/20-neo-hardening.conf` when you had SSH keys, and
installed `nginx`, `sqlite3`, `ufw`, `nftables` and `unattended-upgrades` with other packages,
and wrote `/etc/apt/apt.conf.d/20auto-upgrades`. Those are left alone on purpose:
remove them yourself if nothing else on the server uses them. It also took nginx's
own default page out of `sites-enabled`; to have it back,
`sudo ln -s ../sites-available/default /etc/nginx/sites-enabled/default`.
The HTTPS certificate also stays; `sudo certbot delete --cert-name <your domain>`
removes it. If you chose Tailscale, its link to Neo stays: `sudo tailscale serve status`
shows every such link and `sudo tailscale serve reset` ends them all. The `tailscale` package, its package source and this server's place in your tailnet
stay. So does anything you installed by hand from `tools/`: `neo-os-lane` (its two
`/etc/systemd/system/neo-os-lane.*` files and `/usr/local/lib/neo-os-lane`), the files
from `tools/sudoers`, `/etc/systemd/journald.conf.d/neo.conf`, and copies called
`*.bak-zdt-*` next to nginx's files. Changes you made with `systemctl edit` stay too, in
`/etc/systemd/system/neo-....service.d/`.
