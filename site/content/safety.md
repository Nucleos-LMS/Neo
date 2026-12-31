---
title: Safety
description: How Neo 3.7 handles approvals, passwords and separate users, and the limits you should know about.
eyebrow: Safety
heading: What is protected, <em>and what is not</em>.
lede: Neo can act on real accounts. This page says what the software does today and where you still need to take care.
---

## What Neo asks you {#asks}

- **Messages:** Neo shows an email, chat message or invite it has prepared for you as a card, with a button to send it. See [approval cards](/docs/using-neo/#approval-cards).
- **App permissions:** an app gets extra access only after a person grants it.
- **Neo's own code:** a change goes live only after a super admin approves it. A super admin can turn on automatic approval for their own changes. It is off on a new server. Neo puts the old version back if the new one does not come up healthy.

<!-- fact: neo/core/org_keys/selfmod_auto_ship.py :: "selfmod_auto_ship_enabled": \(\s*bool, False -->
<!-- fact: web/src/pages/settings/NeoUpdatesPane.tsx :: goes live only after a super admin approves it\. Neo puts the old version back -->
<!-- fact: tools/app_run.py :: "--grant" -->

::: note
Cards are for checking drafts. Do not treat them as a guarantee that nothing can be sent another way. Connect only the accounts Neo needs, and give each one the least access that works.
:::

## What is protected {#protected}

### Passwords and cards {#vault}

Keep passwords in the **Vault**, under **Settings**. Do not type them into a conversation.

- The vault is encrypted on the server.
- Neo's AI sees the name of an entry, the username and the last 4 digits of a card. It is not shown the password or the full card number.
- You see your own entries and any that someone shared with you. Guests have no vault.

<!-- fact: neo/core/vault.py :: redacted view . never a password, full PAN, or CVV -->
<!-- fact: neo/web/routes/vault.py :: guest_no_vault -->

The vault is off on a new server. If its page says **The vault is off**, ask the person who runs your server to turn it on. The page shows the command.

![The Vault page in the settings of a new server. It says The vault is off and shows the command sudo neo-setup vault.](vault-off.webp) The Vault page on a new server.

### One person's work from another's {#separation}

Neo uses the accounts you connect for yourself only for your requests. See [who can use a connection](/docs/apps/#who-can-use).

Neo runs each person's requests under a separate system account, super admins included. That account can reach the files of the task it is working on, and not other people's tasks. If Neo cannot separate a request this way, the request fails.

<!-- fact: neo/core/turn_user.py :: FAIL CLOSED -->
<!-- fact: neo/install/install.sh :: env_default NEO_TURN_USERS 1 -->

### Apps {#apps}

Scripts in apps run in a closed-off space and can only use the sites their record allows. See [where a run happens](/docs/build-an-app/#sandbox).

### Updates {#updates}

Neo refuses an update package that is not signed by the key your server trusts.

<!-- fact: neo/install/neo_update.py :: This package was not signed by the key this Neo trusts -->

## Honest limits {#limits}

- **Neo can be wrong.** Check names, numbers, dates and recipients before you act on an answer or send a draft.
- **Text can try to trick it.** An email, web page or file can contain instructions aimed at an AI. Be careful with content from people you do not trust, above all in a thread with powerful accounts connected.
- **The command filter is not a wall.** Neo blocks commands known to be dangerous by looking for their text. That catches mistakes. It will not stop every harmful command.
- **Super admins can change the whole server.** A task a super admin starts can change some of those settings too. Make few people super admins, and use a member account for everyday work.
- **A task can reach the internet.** Neo does not yet block a task from sending text to an outside website.
- **The server holds the keys.** The vault's key is a file on the same server. Someone who controls the server can open what Neo stores.
- **What you send to Neo goes to an AI provider.** Neo runs on Claude, so the text and files it works with are sent to the AI service your server uses.
- **Connected accounts keep their own power.** If an account can delete files, treat Neo as able to delete them too.

<!-- fact: neo/core/guard_rules.py :: a textual blocklist over Bash is a GUARDRAIL, not a security boundary -->
<!-- fact: neo/core/turn_user.py :: EVERY TURN, SUPER ADMINS AND NEO'S OWN JOBS INCLUDED -->
<!-- fact: neo/core/vault.py :: key file must both exist -->

## Good habits {#habits}

1. Keep the server up to date. See [Updating](/docs/self-host/#updating).
2. Give people the lowest role that works. See [Roles](/docs/people/#roles).
3. [Remove people](/docs/people/#remove) when they leave, and disconnect accounts you no longer use.
4. [Back up](/docs/backup-and-help/#backup) before big changes.

## Report a security problem {#report}

Do not open a public issue. Write to [neosupport@nucleos.com](mailto:neosupport@nucleos.com). The [security policy]({GH}/blob/main/SECURITY.md) says what to include and what happens next.

<!-- fact: SECURITY.md :: neosupport@nucleos\.com -->
