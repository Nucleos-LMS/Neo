# Neo apps

A Neo app is a small app that lives in your Neo. It can have pages, a script, a
schedule and its own stored data, in any mix. The people you choose can open it.

## App, connection or plugin

| | What it is | Where its code runs |
|---|---|---|
| **Connection** | Access to a service: an address and a credential. See [Connections](CONNECTIONS.md) | It needs no code |
| **App** | Pages, a script, a schedule, data | Pages run in the viewer's browser. Scripts run in a sandbox |
| **Plugin** | Python code that ships as part of Neo | **Inside Neo, with everything Neo can reach** |

A plugin has no sandbox. It can read what Neo can read, including credentials.
Only plugins that ship in Neo's own source load; a record added later cannot load
one. If you change the source to add your own, trust that code as much as Neo.

There is also the **service app** (`service`): a program that keeps running,
under a user of its own. A server administrator has to start it. This page is
about ordinary apps.

## Make an app

The easy way: open **Apps**, **Add app**, **Build a Neo app**, and describe what
you want. Neo builds it in a task.

The rest of this page makes a small app by hand, to show the parts. Harbour Rota
shows who is on duty today and lets each viewer keep a private note.

Every call below uses your signed-in session. First, the record, with
`POST /api/org/apps`:

```json
{
  "slug": "harbour_rota",
  "display_name": "Harbour Rota",
  "kind": "app",
  "identity_mode": "personal",
  "category": "Productivity",
  "note": "Who is on duty at the harbour today.",
  "schedule": {
    "every": "daily",
    "writes": {"app": "harbour_rota", "key": "today", "scope": "shared"}
  }
}
```

```json
{"ok": true, "slug": "harbour_rota", "visibility": "private"}
```

## Pages

Add each file with `PUT /api/apps/harbour_rota/ui/files/<path>`. An app needs an
`index.html`:

```html
<!doctype html>
<meta charset="utf-8">
<title>Harbour rota</title>
<h1>Harbour rota</h1>
<p>On duty: <b id="duty">not worked out yet</b></p>
<label>My note <input id="note"></label>
<script src="app.js"></script>
```

And `app.js`:

```js
async function load(key, scope) {
  const r = await fetch(`_echo/data/${key}?scope=${scope}`);
  const { value } = await r.json();
  return value ? JSON.parse(value) : null;
}
const note = document.getElementById("note");

load("today", "shared").then((t) => {
  if (t) document.getElementById("duty").textContent = `${t.on_duty} (${t.date})`;
});
load("note", "user").then((n) => { if (n) note.value = n.text; });

note.addEventListener("change", () =>
  fetch("_echo/data/note?scope=user", {
    method: "PUT",
    body: JSON.stringify({ text: note.value }),
  }));
```

- Allowed: HTML, CSS, JavaScript, JSON, text, CSV, common image types, web fonts
  and source maps.
- At most 80 files, 4 MB for one file and 24 MB in all.
- Neo keeps earlier versions of the pages, and you can go back to one.

### Pages need their own address

Each app opens at its own host name, such as `harbour-rota.apps.example.org`.
This keeps app pages away from your Neo sign-in. **Until an administrator sets
this up, app pages do not open.** It needs:

1. the organisation setting `apps_base_domain`, for example `apps.example.org`
2. a DNS record for every name under that domain
3. a certificate for those names
4. a web server rule that sends them to Neo

A page can load from and send to only its own address and the domains in the
record's `egress_domains`. It can still link to another site, so do not give data
to a page you do not trust.

Neo opens a page through a signed address that works for 12 hours. It checks on
each request that you may still see the app. Do not pass that address on: it
opens the app as you.

## Data

A page stores small pieces of data by name:

| Scope | Who can read and write it |
|---|---|
| `user` | Only the viewer. Everyone has their own |
| `shared` | Everyone who can open the app |

The page above reads the shared `today` and keeps a `note` for each viewer. One
value can be 256 KB, and each scope can hold 200 names. The record field
`data_acl` can limit shared names to the people who manage the app.

Do not store keys or passwords here. Use a [connection](CONNECTIONS.md).

## Script

A script is one Python file with a function `run(app)`. Store it with
`PUT /api/apps/harbour_rota/automation`, with the text in `source` and
`"kind": "python"`:

```python
from datetime import date

CREW = ["North pier", "South pier", "Lighthouse"]


def run(app):
    today = date.today()
    team = CREW[today.toordinal() % len(CREW)]
    app.log(f"{today}: {team}")
    return {"date": today.isoformat(), "on_duty": team}
```

Run it with `POST /api/apps/harbour_rota/run`:

```json
{"ok": true, "status": "ok", "run_id": 1,
 "result": {"date": "2026-12-29", "on_duty": "Lighthouse"},
 "log": ["[09:01:36] 2026-12-29: Lighthouse"], "error": null}
```

This is a shortened answer. Because of `schedule.writes`, Neo also stores the
result as the shared `today`, and the page shows it.

- The other kind, `playwright-python`, gives the script a browser page. It is the
  default, so name `python` when you do not need a browser.
- A script can be 64 KB. A run stops after 10 minutes.
- Some imports and calls are refused when you save, for example `subprocess`,
  `socket` and `open`. This catches mistakes. It is not what keeps you safe.
- Only the owner, a co-owner or a super admin can change the script. **Everyone
  who can see the app can read the script**, so keep secrets out.
- Everyone who can see the app can also run it. It makes no difference whether
  you shared it with them by name or through a group.
- If Neo changed the app in a task, someone who manages the app approves the
  change before the app runs again. What a person saves counts as approved.

An administrator can do the same on the server with `tools/app_run.py`. Its
`--help` lists the options.

## Schedule

`every` can be `15m`, `hourly`, `daily`, `weekly` or `monthly`. Neo looks every 15
minutes for apps that are due. An app is due when its last run, by anyone, is
older than its period. So `daily` means about a day after the last run, not a
fixed time. An archived app is never due.

A scheduled run acts as the app's owner and uses no AI model. If the result is a
JSON object, Neo merges its fields into the data named in `writes`.

## The sandbox

A script runs as a separate system user, not as Neo. Neo's settings file, stored
credentials and databases are hidden from it. Its web traffic goes through a
proxy that allows the domains in the record. That means the whole registered
domain: a record that names `api.example.org` lets the script reach every name
under `example.org`. If the sandbox is not installed, Neo does not run the
script.

A script that uses a connection does get that credential, for the person who
runs it. It can send it to any domain the record allows.

**The sandbox limits a script. It does not make an unknown script safe.** Read
the script and the record's domains before you run something from somebody else.

## Permissions

Some abilities need two steps: the record asks for them, and then someone who
manages the app allows them in the app's settings under **Permissions**. Without
both, Neo refuses.

| Permission | What it allows |
|---|---|
| `files` | Read files you hand to that run |
| `device_browser` | Use the browser on your own computer. Only for `browser_session` records |
| `voice_events` | React while you talk with Neo |
| `home_vm` | Use the browser in a Neo virtual machine on your own Mac |
| `host_loopback` | Reach programs on Neo's own server. Only for service apps. Grant it only to an app you trust as much as Neo |

Neo can ask for a permission while it builds an app, but it cannot grant one. A
person has to. If the record stops asking for a permission, the grant is gone,
and asking again needs a new yes.

When Neo runs a script in your own signed-in browser, it first asks you for a yes
to that exact script. The yes holds for 90 days. If the script changes, it asks
again.

An app with `home_vm` clicks and types on the whole screen of that virtual machine.
Neo cannot tell which page is open there. If the machine is signed in to Neo itself,
the app can answer Neo's questions for you. Sign out of Neo there before you say yes,
and do not sign in to Neo there while the app may still run.

## Versions and pins

Every saved script gets a number and a fingerprint. This tells you what changed
and who changed it. The list does not hold the old text, so keep a copy.

The **App Store** in Neo lets an app's managers publish a release on your own
server. A release keeps a copy of the app as it is at that moment: its pages, its
script, its settings and its list of domains and permissions. Neo takes all of
this from the app itself. The person who publishes cannot write in something
else.

When you install a release, you are **pinned** to that version. New releases do
not install by themselves.

- You get the version you accepted, whoever or whatever runs the app for you: you
  on its page, or Neo in a task. The owner can change the app without changing
  yours.
- Neo compares the stored copy with what you accepted, each time. If they differ,
  nothing runs, and Neo tells you why. It does not run another version instead.
- A schedule and a service run once for everybody, so they follow the **owner's**
  version. If the owner has no pin, that is the app as it is now. A service
  opens only for people who have the same version as the one that is running. For
  the others, Neo says so.
- Without a pin you always use the app as it is now.

Some things are never frozen. Who can open the app, who may change shared data,
and your stored data are always as they are today. A permission that was taken
back is gone for every version. A withdrawn release cannot be installed any
more, but people who already have it keep it. Withdrawing needs a reason.

The list of domains does belong to the version. If the owner removes a domain
later, a pinned version can still reach it. When a domain is no longer safe, ask
everyone with a pin to update or unpin.

To leave a version, open the app in the App Store. Choose **Update** for a newer
one, or **Unpin** to use the app as it is now.

**Pins from an older Neo.** Earlier versions of Neo noted only the version number
and kept no copy. Neo cannot know what you accepted, so it does not run the app
for you until you choose **Update** or **Unpin**. The owner may have to publish
a new release before there is something to update to. A service must also be
restarted once after the upgrade before people with a pin can open it.

## Share it

A new app is private. In the app's settings, the owner can:

- set **Visible to** to **Just me**, **My org** or **Org + guests**
- share it with one person or with a group
- add co-owners, who can change the app. Only the owner or a super admin can add
  one

Super admins see every app. There are no public apps in this version.

**Make my own copy** makes a private app of your own from the same settings. It
does not copy the pages, script, stored data, keys or people. If the app has a
schedule, the copy writes its results to its own data, not to the first app's.

Sharing between servers is [planned, not built](APP-DIRECTORY.md).

## Archive it

**Archive** hides the app and stops it: its pages, its schedule, and its service
if it has one. Nobody can run it by hand either. A run that has already started
is not cut off. Nothing is deleted. If Neo cannot stop the service, it does not
archive the app and tells you so.

**Restore** brings the pages and the schedule back. A service stays stopped until
someone starts it.

## Remove it

**Delete** removes the record, pages, script, stored data, shares and
permissions. It cannot be undone. Archive the app if you are not sure.
