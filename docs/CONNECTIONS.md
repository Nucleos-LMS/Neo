# Connections

A connection lets Neo use a service for you, such as your mail or a company
tool. It has two parts:

- **The record** describes the service: its name, its web address, and how to
  sign in. It holds no secret.
- **The credential** is your key or your sign-in. Neo stores it apart from the
  record.

A connection only gives access. To build something with pages, a script or a
schedule, make a [Neo app](APPS.md).

## Add a connection

1. Open **Apps**, then **Add app**.
2. Pick the service from the list. If it is not there, choose **Connect
   something else**.
3. Follow the steps on the screen.

You can also ask Neo in a chat to connect a service. Never paste a key into a
chat. Use the key field.

A status tells you where you stand:

| Status | Meaning |
|---|---|
| Connected | Neo has a credential for you |
| Ready to connect, Disconnected | Neo has no credential for you, or the connection is paused |
| Needs auth | The sign-in no longer works. Reconnect it |
| Needs admin | An administrator has to set something up first |

### Not yet tested

An app marked **Not yet tested** comes with Neo, but nobody has tried it with a
real account. It may work, or it may need a fix first. The apps without that
mark have been used with real accounts: Google, Microsoft 365, Slack, ClickUp,
Notion and GitHub.

### Ways to sign in

| Kind | What you do | Kind name in the record |
|---|---|---|
| Sign in with the service | You approve Neo on the service's own page | `oauth` |
| API key | You paste a key from the service | `api_key` |
| Browser session | You sign in to the website in a browser that Neo controls | `browser_session` |
| Service account | An administrator installs a credential made for a program | `service_account` |

### What an administrator does

- **Set up "sign in with the service".** The service must know your server
  first. A super admin registers Neo with the service and enters the client
  details in Neo's setup steps. After that, each person signs in alone.
- **Approve the use of another app's key.** See
  [Who can use it](#who-can-use-it).

Any member of your organisation can add a connection record. It starts private.
Guests cannot add one. They can use what is shared with them.

## Where the key is kept

The credential is a file in Neo's data folder on your server. The primary
user's files are in the main credentials folder. Every other person has a
folder of their own.

**The file is not encrypted by Neo.** File permissions limit who can read it.
Anyone with administrator access to the server, or to an unprotected backup,
can read it. So:

- encrypt the server's disk and its backups
- give shell access only to people you would trust with the keys
- where a service allows it, create a key that can do only what Neo needs

Neo tries a new API key against the service before saving it. If the service
refuses the key, Neo keeps the old one. Some services block this check. Then Neo
saves the key and marks it as not verified.

## Who can use it

Each record has an `identity_mode`:

| Mode | Whose credential Neo uses |
|---|---|
| `personal` | Your own. If you have none, Neo has no access |
| `org` | One credential for the organisation |
| `split` | Your own if you have one, otherwise the organisation's |

An organisation credential also follows a sharing policy. You set it on the
connection:

| Policy | Meaning |
|---|---|
| **Only me** (`personal`) | Nobody else can act through this sign-in |
| **Ask me first** (`approve`) | Others can use it after its owner says yes. This is the default |
| **Anyone in my org** (`org`) | Every member can use it without asking. Guests cannot. The service sees the owner's account, not the person who asked |

Changing the policy to give less access also withdraws earlier approvals.

Two more rules apply:

- If you cannot see a connection's record, Neo gives you no key for it.
- A record that uses the key of a different app gets no key until a super admin
  has approved it. The approval holds for the record as it was. If the record
  changes, it needs a new approval.

Neo keeps a log of who used which connection, and when.

### Who can see the record

Seeing the record is not the same as using the key. The owner chooses under
**Visible to**: **Just me**, **My org** or **Org + guests**. The owner can also
share it with single people or groups. With mode `personal`, everyone you share
the record with still adds a key of their own. Super admins see every record.

## Pause, disconnect, delete

- **Pause** stops Neo from using the connection and keeps the key. **Enable**
  turns it on again.
- **Disconnect** stops Neo from using it and moves the key file to a folder for
  disconnected keys. **It does not delete the file, and it does not cancel the
  key at the service.** To be sure a key is dead, cancel it on the service's own
  site. Neo deletes the old file after 30 days.
- **Delete** removes the record. This cannot be undone.

Pause and disconnect act on your own credential, not on anybody else's.

## Add a service Neo does not know

You need a record. You can ask Neo to write it: name the service and link to its
API documentation. Or send it yourself with `POST /api/org/apps`, using your
signed-in session.

This example is for a made-up service, Harbour Tides. Its API answers at
`https://api.tides.example/v1`, and it wants the key in an
`Authorization: Bearer` header.

```json
{
  "slug": "tides",
  "display_name": "Harbour Tides",
  "kind": "api_key",
  "identity_mode": "personal",
  "category": "Productivity",
  "note": "Tide tables for small harbours.",
  "api_base_url": "https://api.tides.example/v1",
  "validate_endpoint": "/me",
  "auth_header_style": "bearer"
}
```

Neo answers:

```json
{"ok": true, "slug": "tides", "visibility": "private"}
```

| Field | Meaning |
|---|---|
| `slug` | A short, unique name: small letters, digits and `_`, starting with a letter. It cannot change later |
| `kind` | One of the four kinds above. It cannot change by editing |
| `identity_mode` | `personal`, `org` or `split`. Required |
| `api_base_url` | The start of every address. Without it there is no key field |
| `validate_endpoint` | A path that answers 200 when the key is good. Neo uses it to check a key |
| `auth_header_style` | `bearer` (the default), `token`, `raw`, or `basic_key` (the key as user name, with no password) |
| `login_url` | For `browser_session`: the page to sign in on |

`tides.example` is not a real address, so Neo refuses this record as it stands.
Use the address of your own service:

```json
{"error": "unresolvable_host",
 "detail": ["api_base_url host 'api.tides.example' does not resolve (no DNS record) — check the address; nothing was saved"]}
```

Next, open the connection and choose **Add key**. A wrong key is refused:

```json
{"ok": false, "slug": "tides", "error": "HTTP 401: {\"error\": \"bad key\"}"}
```

### Use it from code

Code that runs on the server asks for a client for one person and one
connection. It never handles the key itself:

```python
from neo.domain.app_client import AppClient

tides = AppClient.for_person("ben@example.com", "tides")
print(tides.get("/tides", port="example"))
```

```text
{'port': 'Example Harbour', 'high': '06:12', 'low': '12:25'}
```

A person who has not added a key gets `AppNotConnected`. The client accepts only
a path, so it cannot be pointed at a different host.

If that person is [pinned to a version](APPS.md#versions-and-pins) of the
connection, the client uses the address in that version. When a service moves to
a new address, everyone with a pin must update or unpin. Until then their key
still goes to the old address.

## Limits

- Addresses must be `https`, on the normal port, with a public host name. IP
  addresses and names inside a private network are refused.
- A record can hold up to 1 MB and up to 20 extra domains.
- A slug that Neo already uses for a built-in service cannot be taken.
- **Neo does not check that an address belongs to the service it names.** Your
  key goes to the address in the record. Check the address before you add a key
  to a record that somebody else made.
- A record cannot add code to Neo itself. See
  [App, connection or plugin](APPS.md#app-connection-or-plugin).
- Connections stay on one server. Sharing them between servers is
  [planned, not built](APP-DIRECTORY.md).
