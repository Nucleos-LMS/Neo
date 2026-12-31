---
title: People and roles
description: Invite people to Neo 3.7, choose what each role can do, and remove someone who has left.
eyebrow: People
heading: Add people, <em>and choose what they can do</em>.
lede: Each person signs in as themselves and has their own tasks and connections. A role decides what they can change for everyone.
---

## Invite someone {#invite}

You need to be an admin or a super admin.

1. Open **Settings**, then **Members**.
2. Under **Invite someone**, enter their email address.
3. Choose **Member** or **Admin**, then **Invite**.

<!-- fact: web/src/pages/settings/OrgPanes.tsx :: name@company\.com -->
<!-- fact: web/src/pages/settings/OrgPanes.tsx :: Invite email couldn't be sent -->

![The Members page. A field to invite robin@example.com as a member, and a list of five people with their roles.](members.webp) Settings, Members. The role of each person is next to their name.

They sign in with the address you invited. The invitation email goes out through your organization's Microsoft 365 connection. If there is none, Neo still adds the person and tells you the email was not sent. Send them your Neo address yourself.

<!-- fact: neo/web/routes/org.py :: email_sent -->

An address outside your organization is added as a guest unless a super admin invites it.

<!-- fact: web/src/pages/settings/OrgPanes.tsx :: The server makes an outside address a guest unless a super admin asks -->

### How they sign in {#sign-in}

The sign-in page shows the ways your server is set up for: email and password, **Continue with Google** or **Continue with Microsoft 365**.

If someone forgets their password, they can choose **Forgot password?**, which sends mail. If your server cannot send mail, run this on the server. It prints a one-time link for you to pass on:

```bash
sudo neo-setup reset-password person@yourcompany.com
```

## Roles {#roles}

| Role | Can do |
| --- | --- |
| Guest | Read and reply in threads they were added to. |
| Member | Start tasks, connect their own accounts, use the vault and make apps. |
| Admin | Everything a member can, and manage members, groups, who may join and which AI models people can use. |
| Super admin | Everything an admin can, and the settings that affect the whole server. |

<!-- fact: neo/core/org_skills.py :: ORG_ROLES = \("member", "admin", "super_admin", "owner"\) -->
<!-- fact: neo/install/first_admin.py :: super_admin -->

The person named when Neo was installed is the first super admin.

### Guests {#guests}

A guest is someone from outside who helps in one thread. A guest cannot:

- start a task or make an app
- send anything from an approval card
- add or remove people
- use the vault
- use a connection shared with the organization

![What a guest sees: a task list with one task in it, and the thread they were added to.](guest-view.webp) What a guest sees. Only the thread they were added to is in the list.

<!-- fact: neo/web/routes/org.py :: guest_cannot_create -->
<!-- fact: neo/web/routes/calls.py :: guest_cannot_create -->
<!-- fact: neo/web/draft_gate.py :: guest_cannot_send -->
<!-- fact: neo/web/routes/api.py :: guest_cannot_manage_participants -->
<!-- fact: neo/web/routes/vault.py :: guest_no_vault -->
<!-- fact: neo/core/connections.py :: policy == "org" and _user_role\(canon\) == "guest" -->

### What only a super admin can do {#super-admin}

- Make someone a super admin, or change or remove one.
- Set the organization's AI key.
- Set up **Sign-in apps** for Microsoft 365, Google and Slack.
- Check for updates and install them.
- Approve changes to Neo's own code.
- Turn on **Guest links**.

<!-- fact: web/src/pages/settings/ConnectProvidersPane.tsx :: Only the super admin can change sign-in apps -->
<!-- fact: web/src/pages/settings/NeoUpdatesPane.tsx :: Super admins can check and install -->
<!-- fact: web/src/pages/settings/NeoUpdatesPane.tsx :: goes live only after a super admin approves it -->
<!-- fact: web/src/pages/settings/OrgPanes.tsx :: superAdmin && <GuestLinksSection -->
<!-- fact: neo/web/routes/org_config.py :: _require_super\(request\) -->

Have at least two super admins. Then one can help if the other is locked out.

### Change a role {#change-role}

Open **Settings**, then **Members**, and pick the new role next to the person's name. Neo refuses to demote the first owner, or the only super admin who has signed in.

<!-- fact: neo/web/routes/org.py :: cannot_demote_primary_owner -->
<!-- fact: neo/web/routes/org.py :: This is the only super admin who has signed in -->

## What people can see {#privacy}

- **Tasks:** a role does not open other people's threads in the app. People see the threads they own or were added to.
- **Personal connections:** Neo uses an account someone connected for themselves only for that person's requests. The organization's connections are separate. See [who can use a connection](/docs/apps/#who-can-use).
- **The server:** anyone with administrator access to the server itself can reach the data stored on it. Give that access only to people you trust with everything in Neo.

<!-- fact: neo/web/routes/api.py :: existence is never\s+disclosed to someone outside the org -->

## Groups {#groups}

A group is a list of people you can share an app with in one step. Open **Settings**, then **Groups**, and choose **Create group**. When someone joins or leaves the group, what they can open changes too.

Deleting a group also ends what was shared with it. Groups do not give access to tasks.

<!-- fact: web/src/pages/settings/OrgPanes.tsx :: Its shares go too -->

## Who may join {#access}

Under **Settings**, then **Access**:

- **Allowed domains** lists the email domains that belong to your organization.
- **Open access** lets any account that signs in join. Leave it off unless you want that.
- **Guest links** let someone outside read one thread through a link, after they confirm a code sent to their address. This is off until a super admin turns it on.

![The Access page with switches for Open access and Guest links, both off, and a field to add an allowed domain.](access.webp) Settings, Access. On this server Open access and Guest links are off.

<!-- fact: web/src/pages/settings/OrgPanes.tsx :: any account that signs in is admitted -->
<!-- fact: neo/core/guest_links.py :: read-only -->

## Remove someone {#remove}

1. Open **Settings**, then **Members**.
2. Choose the bin next to their name and confirm.

<!-- fact: web/src/pages/settings/OrgPanes.tsx :: from the organization\? -->
<!-- fact: neo/web/cut_access.py :: Their threads and data are\s+not touched -->
<!-- fact: neo/web/routes/org.py :: Could not sign them out everywhere, so nobody was -->

Neo signs them out everywhere, clears their password, and unpairs their computers. They cannot come back until someone invites them again. If Neo cannot sign them out everywhere, it removes nobody and says so. Try again.

Their threads and data stay on the server. Before you remove someone, also check:

- **Apps they made.** Add another owner to any app the team still needs.
- **Accounts they connected for everyone.** Connect another account first, or the apps that use it may stop.
- **Access outside Neo.** Removing someone from Neo does not close their Microsoft, Google or other accounts.
