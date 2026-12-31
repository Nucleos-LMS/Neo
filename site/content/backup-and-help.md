---
title: Backup and help
description: Back up Neo 3.7, understand what can be restored, check that it is healthy, and fix common problems.
eyebrow: Backup and help
heading: Keep Neo safe, <em>and fix common problems</em>.
lede: These steps are for the person who looks after the server. You need to sign in to it over SSH.
---

## Back up {#backup}

There is no backup button yet. You have two choices.

### Copy the whole server {#snapshot}

If your hosting company offers server snapshots or backups, turn them on. A snapshot holds everything, and you restore it with the host's own tools. This is the simplest way to get a working Neo back. Test it once by restoring to a new server. Keep that copy off the internet, so that two copies of Neo do not act on the same accounts.

### Copy Neo's files by hand {#by-hand}

1. Follow [steps 1 to 3 of Removing Neo](/docs/self-host/#removing). They look at what is there, stop Neo and make the copy. **Stop before step 4.** That step deletes Neo.
2. Check that the last line says `COPIED to` and a folder name. If it says `STILL RUNNING`, nothing was copied.
3. Move the copy to another machine. It contains passwords and keys, so store it somewhere private.
4. Restart the server to start Neo again.
5. Step 2 of the removal also takes out scheduled jobs that belong to Neo's accounts, and keeps a copy in `/root/neo-cron-` followed by the account name. If you have such a file, put those jobs back. <!-- install-path-ok: documented install layout -->

<!-- fact: docs/SELF-HOST.md :: It ends with\s+`COPIED to` and a folder -->
<!-- fact: docs/SELF-HOST.md :: that starts Neo again -->
<!-- fact: docs/SELF-HOST.md :: A copy of the scheduled jobs is kept in `/root/neo-cron-<account>` --> <!-- install-path-ok: documented install layout -->

The copy needs as much free disk space as Neo uses, and Neo is off while you make it. It leaves out Neo's code and any web server or service files you edited yourself.

## Restore {#restore}

A server snapshot goes back with your hosting company's own tools.

For a copy made by hand, use `neo-setup restore-backup`. It first shows a plan and changes nothing. Neo must be installed on the server, in the same version as the copy or a newer one. Follow [Putting a backup back]({GH}/blob/main/docs/SELF-HOST.md#putting-a-backup-back) in the full guide.

People, passwords and permissions are then what they were on the day of the copy. Remove anyone again who left after that day.

<!-- fact: docs/SELF-HOST.md :: ## Putting a backup back -->
<!-- fact: neo/install/neo-setup :: restore-backup\) -->
<!-- fact: docs/SELF-HOST.md :: Someone you removed after that day is back -->

`neo-setup restore` is something else. It moves an old server, from before the packaged install, onto a new one.

### After a bad update {#rollback}

Before each update Neo copies its databases. If the new version does not come up healthy, Neo goes back to the old one by itself. It keeps the last 3 copies and the last 3 versions. These copies are on the same server, so they do not replace a backup.

<!-- fact: neo/install/neo_update.py :: KEEP_SNAPSHOTS = 3 -->
<!-- fact: neo/install/neo_update.py :: KEEP_RELEASES = 3 -->

To see what happened, open **Settings**, then **Updates**, and look at **Last result and rollbacks**.

![Part of the Updates page: how updates install, a switch that lets Neo change itself, which is off, and Last result and rollbacks, which says no update has run yet.](updates.webp) Settings, Updates, on a server that has not been updated yet.

## Check that Neo is healthy {#health}

Open this address in a browser, or run it from any computer, with your own Neo address:

```bash
curl -s https://neo.example.com/healthz
```

`"ok": true` means that the web app is running and can read its database. If it says `false`, or there is no answer, see [Neo does not open](#does-not-open).

<!-- fact: neo/web/app.py :: @app\.get\("/healthz"\) -->
<!-- fact: neo/web/app.py :: status_code=200 if ok else 503 -->

It does not test your AI key, your mail or your connected apps. Run the same check on the server to see more, including free disk space:

```bash
curl -s http://127.0.0.1:8443/healthz
```

`"disk_low": true` means less than 10 percent or less than 3 GB is free. The check still says `ok` then, so look at both.

<!-- fact: neo/web/app.py :: "disk_low": bool\(_pct < 10 or _free_gb < 3\) -->

## Common problems {#problems}

### Neo does not open {#does-not-open}

See whether its two main services are running:

```bash
sudo systemctl status neo-web neo-sessions
```

Then restart them:

```bash
sudo systemctl restart neo-web neo-sessions
```

If it still does not open, read the latest messages:

```bash
sudo journalctl -u neo-web -u neo-sessions -n 100
```

If the services run but the address does not open, check your domain and certificate. See [HTTPS and your own domain](/docs/self-host/#https-and-domain).

### Neo opens but does not answer {#no-answer}

- Check that the AI key or seat token still works and has credit. See [If you skipped the AI step](/docs/self-host/#first-setup).
- Restart the services with the second command above. It interrupts work in progress.

### Someone cannot sign in {#cannot-sign-in}

- Check that they use the address you invited, and that they are listed under **Settings**, then **Members**.
- For a lost password, run this on the server. It prints a one-time link:

```bash
sudo neo-setup reset-password person@yourcompany.com
```

### The setup link or code is lost {#setup-code}

This shows the code for a setup that is not finished yet:

```bash
sudo neo-setup show-code
```

### Mail does not arrive {#mail}

Password resets need the mail server you set up. See [Mail](/docs/self-host/#mail). Invitations go through your Microsoft 365 connection instead. See [Invite someone](/docs/people/#invite).

### An app stopped working {#app-stopped}

Open **Apps**, choose the app and choose **Reconnect**. A changed password or an expired sign-in is a common cause.

### Files will not upload {#uploads}

The file may be over the size limit, or the disk may be nearly full. Neo clears temporary files to make room, and always keeps some space free for the server. A super admin can change how much in **Settings**, **Storage**. The [upload size limit]({GH}/blob/main/docs/SELF-HOST.md#upload-size-limit) section of the full guide shows how to change the size limit.

<!-- fact: docs/SELF-HOST.md :: stays free is a setting -->

### An update did not install {#update-failed}

**Settings**, then **Updates** shows the reason. These are the usual ones:

- "This package was not signed by the key this Neo trusts": nothing was changed. Do not work around it. Get the package again from where you normally do.
- "Free some space and try again": the disk is too full. Nothing was changed.
- "A person needs to look at this server": the update failed and Neo did not come back by itself. Start with [Neo does not open](#does-not-open).

<!-- fact: neo/install/neo_update.py :: This package was not signed by the key this Neo trusts -->
<!-- fact: neo/install/neo_update.py :: Free some space and try again -->
<!-- fact: neo/install/neo_update.py :: A person needs to look at this server -->

If you installed from the source code, update with the commands in [Updating](/docs/self-host/#updating).

## Get help {#help}

[Open an issue]({GH}/issues) and say what you did, what you expected and what happened. Include your Neo version. Leave out passwords, keys, addresses and private messages, because issues are public.

For a security problem, [report it privately](/docs/safety/#report).
