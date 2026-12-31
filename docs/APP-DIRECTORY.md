# Sharing apps between Neo servers

> **This is not built, and it is not in the first release.** This page describes
> a plan. Nothing here works today. Details may change, and there is no date.

## What you can do today

- Share an app or a connection with people **on your own server**. See
  [Neo apps](APPS.md#share-it) and [Connections](CONNECTIONS.md#who-can-use-it).
- Move an app to another server by hand. Create the same record there, then add
  the page files and the script. Keys and stored data do not move with it.
- Read a script and check its addresses before you use something from a person
  you do not know. Neo does not do that for you.

The **App Store** in Neo covers only apps on your own server. It is not the
directory described here.

## The plan in short

There will be a public directory of apps and connections. People will publish
through a public GitHub repository. A person will review each submission. Servers
will install from a signed list. [Plugins](APPS.md#app-connection-or-plugin) will
not be in it, because a plugin runs inside Neo with everything Neo can reach.

## Publishing

1. The author will open a pull request that adds one folder for one version.
2. Automatic checks will run.
3. A person will review and merge it.
4. Signing the list will be a separate step after that.

A published version will never change. A fix will be a new version with a higher
number. The first accepted version will take the name. A name cannot be
reserved without an app.

### The manifest

Each version will have a manifest with its name, version, publisher, a one-line
summary, licence, source address, what changed, and the exact access it needs.
The checker will work out the access from the app itself. It will refuse a
manifest that says something else.

Accepted licences will be Apache-2.0, MIT, BSD, ISC and MPL-2.0.

### Automatic checks

The checks will cover files and sizes, the licence, hidden characters, names that
look like other names, web addresses, access, who owns the name, and the version
number. They will not run the app, and they will have no secrets.

These checks will be a first filter. They will not prove that an app is safe.

### Human review

A person will read every first version, every changed script and every request
for more access.

**Not decided yet: who reviews.** Recommended: one main reviewer and one
stand-in, and two people for anything that touches a key or a sign-in.

**Not decided yet: what people outside the project may publish at first.**
Recommended: connections without a script, and apps that have no script and
contact no outside address. Scripts would follow later.

Long-running services, and connections that use a person's own signed-in
browser, will stay out at first.

## Signing

The list will hold a fingerprint (a hash) of every file. A server will refuse a
file that does not match. The list will be signed with a key of its own, and that
key will not be kept on GitHub.

Each list will have a number that only goes up, and an end date 30 days ahead.
This stops anyone from showing a server an old list to hide a withdrawal. After
the end date, nothing new will install from that list. Installed apps will keep
working.

## Trust levels

| Level | Meaning |
|---|---|
| Made by us | Published by the Neo project |
| Reviewed | Published by somebody else and read by a person. This will not mean guaranteed safe |
| Private link | Not reviewed and not on the public list. Shown with a warning. Only a super admin will be able to install it |

## Installing and approving access

- The directory will be off. A super admin will have to turn it on.
- Before anything is installed, Neo will show what the app gets, in plain words.
- A yes will count for exactly those files. If one file changes, Neo will ask
  again.
- The app will be private to the person who installed it, at one exact version.

**Not decided yet: who may install.** Recommended: members may install apps that
get no access. Everything else needs a super admin.

## Updates

Apps will not update by themselves. An update that wants more access will ask
again. A changed script will lose the permissions given to the old one. An update
will not be able to send an existing key to a different address.

## Withdrawal

A bad version will be marked as withdrawn, with a reason. It will stay in the
history but will no longer install.

**Not decided yet: whether a security withdrawal also pauses the app where it is
already installed.** Recommended: yes, for security withdrawals only, with a
notice and a way for a super admin to turn it back on. The cost: whoever holds
the signing key could stop an app on other people's servers.

## Reporting abuse

There will be a place to report an app, and a private way to report a security
problem. Today, report security problems in Neo itself as described in the
[security policy](../SECURITY.md).

## A company's own directory

A company will be able to run its own directory, with the same folder layout and
tools, its own address and its own signing key. Its super admin will add it to
the company's servers.

## What a server will reveal

A server will download the whole list and search it locally. It will not send a
server id, a person's name, search words or a list of installed apps.

Two things will still be visible to whoever runs the directory: the server's
network address with the time, and which app files it downloads.
