# Release your own Neo

For people who run their own distribution of Neo: you build it, sign it, and other
servers get their updates from you. To run one Neo for yourself, you need only
[Self-host Neo](SELF-HOST.md).

**What has not been tested:** the steps below come from the code and from the project's
own releases. Nobody outside the project has yet run a distribution from start to finish.
Try yours on servers you can lose before you invite anyone.

## How it fits together

Your **publisher** is a Neo server with publishing turned on. It serves a **feed**: the
web address where other servers look for new versions. Each version goes to the **beta**
channel first. The same files then go to **stable**; nothing is rebuilt.

```mermaid
flowchart TD
  A[Choose a tested commit] --> B[Cut beta]
  B --> C{Is there a new desktop app to sign?}
  C -- Yes --> D[It stops. Nothing is released]
  D --> E[Sign the app lists on another computer]
  E --> F[Attach the signatures]
  F --> B
  C -- No --> G[Test, package, sign, publish to beta]
  G --> H[Install from beta on a clean server]
  H --> I[Publish the same files to stable]
```

## The keys

Two kinds of key are yours to make. They do different jobs, and one cannot replace the other.

```mermaid
flowchart LR
  R[Server release key<br>in the publisher's vault] --> R1[Server versions]
  R --> R2[Beta and stable pointers]
  R --> R3[Installers]
  U[App update keys, current and spare<br>on a computer that is not a server] --> U1[The list that tells<br>desktop apps what to install]
  P[Apple Developer ID<br>optional] --> P1[The Mac app itself]
```

| Key | If you lose it | If someone steals it |
|---|---|---|
| Server release key | Servers that trust it can no longer be updated from you. This version cannot replace it. | They can sign a fake version. They must also get it onto the feed a server reads. |
| App update key | Sign with the spare. If both are gone, everyone reinstalls the desktop app by hand. | Switch to a new key, in a version signed with a key that is still safe. |

- The private halves of the app update keys must never be on a server. That way, someone who
  breaks into your publisher still cannot send a fake app to people's computers.
- A `.sig` file is a signature. It is not secret.
- A fingerprint is a short name for a key. Compare it to be sure you have the right key.
- The public key only checks signatures. Downloading it is not a backup.

## Set up once

1. **Install your publisher** with [Self-host Neo](SELF-HOST.md), from source.
2. **Turn on publishing.** In Settings > Org, turn on `publisher_enabled`. You must be a
   super admin.
3. **Make the server release key.** In Settings > Releases > Signing key, press
   *Generate signing key*. It is stored in the vault and is never shown.
4. **Back it up now.** Choose a passphrase of 12 characters or more and press *Download
   backup*. Keep the file and the passphrase in different places. Then
   [prove that the backup works](#prove-that-the-backup-works).
5. **List your private names.** Copy `neo/release/leak_roster.example` to
   `neo/release/leak_roster.txt` and fill it in. A release is refused if one of these names
   is in it, and also if there is no list. Git ignores the file.
6. **Replace the app update keys.** On a Mac that is not a server, this makes both, each with
   its own password:

   ```bash
   perl tools/neo_update_key.pl create
   ```

   Back up the folder it names, and save the two passwords in a password manager. Put the
   public halves in `desktop/update_pubkey.pem` and
   `desktop/update_pubkey_spare.pem`. Apps you build will then accept only your keys.
   If you do not want to ship a desktop app, set `NEO_RELEASE_DESKTOP=off` for the
   publisher instead.
7. **Decide who can install.** With the org setting `feed_open_channel` on, anyone can.
   With it off, a server needs an invite. See
   [Install from an open channel](SELF-HOST.md#install-from-an-open-channel).

More on desktop builds: [Desktop apps](SELF-HOST.md#desktop-apps) and "Update keys" in
[the desktop app's notes](../desktop/README.md). Without an Apple Developer ID, a Mac warns
the first time the app is opened.

## Make a release

1. **Cut beta.** In Settings > Releases, press *Cut beta from live*, or open *Advanced* to
   build one commit. Neo checks it, installs it as a throwaway copy of Neo and tests that, looks for private names,
   signs it and publishes it to beta.
2. **If it stops for a signature,** the message says "nothing released: the desktop app is
   built and waits for its signature" and names each build folder. There can be two: the app
   for everyone, and your publisher's own copy.
   - Copy each `manifest.json` to the computer that holds the app update keys. Check the
     version with `perl tools/neo_update_key.pl sign manifest.json`, which shows it and then
     signs it. Copy only the `.sig` file back.
   - On the publisher, attach each one:

     ```bash
     python3 -m neo.release.desktop_publish attach --build <build folder> --sig <file.sig>
     ```

     Exit code 0 means it was accepted, 1 refused, and 3 that something still waits.
   - Cut beta again. The signed build is reused.
3. **Try it like a stranger.** Install from the beta channel on a clean server. Sign in, send
   a message, and update an older server.
4. **Publish to stable.** The same files are used.

Each version number must be higher than the last. If the desktop app did not change, the
signed build is used again and there is nothing to sign.

The signed pointer runs out, on a new publisher after 90 days, so that nobody can serve an old
one for ever. Publish at least that often, or change the limit in the organization settings
(`update_record_days`).

You can also release on a schedule in Settings > Releases. It is off by default.

### Without the web pages

`tools/neo_release.py` does the same from a command line: `keygen`, `cut-beta`, `publish`,
`emit-bootstrap`, `verify` and `verify-channel`. Add `--help` to any of them. It does not
run the installed test, so run that yourself.

## Check a release

```bash
python3 tools/neo_release.py verify-channel <feed folder>/v1/channels/beta.json --pubkey <public key file>
```

It must succeed. The key fingerprint in Settings > Releases must be the same as
`publisher_key` in that file.

This is what other servers check for themselves:

```mermaid
flowchart TD
  A[Server reads your feed] --> B{Signed with the key<br>it already trusts?}
  B -- No --> X[Refuse. Nothing changes]
  B -- Yes --> C{Newer, and the file<br>matches the pointer?}
  C -- No --> X
  C -- Yes --> D[Copy the data, then install]
  D --> E{Does it start and work?}
  E -- Yes --> F[Done]
  E -- No --> G[Go back to the old version and data]
```

## If a release is bad

Do not pull it back. Fix the problem and publish a higher version. Servers that already
took the bad one do not go back to a lower number on their own.

## Change an app update key

A new version must keep at least one key that installed apps already have. Neo refuses any
other change. It also refuses an allowed change until `NEO_DESKTOP_UPDATE_KEY_CHANGE` names
that change exactly; the refusal prints the value to use. Keep it set until the version is on
stable.

The server release key cannot be changed in this version.

## Prove that the backup works

On a computer with a copy of this repository:

```bash
python3 tools/neo_release.py decrypt-backup <backup file> --out <new file>
```

It asks for the passphrase. The fingerprint it prints must be the one in Settings > Releases. Then delete the new file:
it is your key without a lock.

## Problems

### The key backup says the activity log cannot be written

Older versions show only an error such as `PermissionError`. Neo writes a line to its activity
log before it gives you the backup. That file, `publisher-audit.jsonl` in Neo's data folder,
must belong to the account Neo runs as. It can belong to root if a release command was once
run as root.

Do this **on the server**, not on your own computer. `NEO_DATA` is Neo's data folder:

```bash
ls -l "$NEO_DATA"/publisher-audit.jsonl "$NEO_DATA"/publisher-keyring.json
sudo chown --reference="$NEO_DATA/publisher-keyring.json" "$NEO_DATA/publisher-audit.jsonl"
```

The second file shows the right owner, because Neo wrote it itself. If that one belongs to
root too, use the owner of the data folder instead.

Then download the backup again with *make another copy* ticked. An older version may say that a
backup was already downloaded. If you never received a file, you have no backup.

### Download backup stays gray

The passphrase needs 12 characters or more, and both boxes must match.

### Cutting stays disabled

Look at *Gates* in Settings > Releases. Publisher mode must be on and the signing key present.

### Servers do not see the new version

Check that they follow the channel you published to. Open installs get a 404 while
`feed_open_channel` is off.
