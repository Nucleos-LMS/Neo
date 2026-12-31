---
title: Connect your apps
description: Connect Neo 3.7 to mail, calendars, files and other services, choose who can use a connection, and disconnect it.
eyebrow: Apps
heading: Connect <em>the apps you use</em>.
lede: Neo can work with your mail, calendar, files and other services after you connect them. You choose which ones.
---

## Connect an app {#connect}

![The Apps page with built-in pages such as Tasks, Devices and Vault, two apps made on this server, and an Add app button.](apps.webp) The Apps page. **Add app** is at the top right.

1. Open **Apps** and choose **Add app**.
2. Find the app and choose **Connect**.
3. Read **What Neo will be able to do**.
4. Follow the steps on the screen. You either sign in on the service's own page, or enter a key from it.

<!-- fact: web/src/pages/AppsPage.tsx :: /integrations -->
<!-- fact: web/src/components/ConnectWizard.tsx :: What Neo will be able to do -->

![A list of apps to connect, with a search field and a Connect button for each one. Some are marked Not yet tested.](connect-list.webp) Pick an app from the list, or search for it.

![The Connect ClickUp window. Under What Neo will be able to do it says: find and read the pages, docs and tasks you ask about, create and update items you ask for, and nothing is written back without your approval.](connect-what.webp) Before you connect, Neo says what it will be able to do.

If you see **Ask my admin**, the app is not set up on this server yet. See [Set up sign-in for everyone](#sign-in-apps).

If a connection stops working, choose **Reconnect** and sign in again.

### Apps that use a signed-in browser {#browser-apps}

Some services have no other way in, so Neo uses a browser that you sign in to. You choose where that browser runs: on your own computer or on Neo's server. Sign in, then choose **I'm signed in**. Neo watches for a successful sign-in and does not read your password.

<!-- fact: web/src/components/ConnectWizard.tsx :: Neo watches for a successful session\. It never reads your password -->

## Yours, or the organization's {#whose}

- **Your own:** each person connects their own account. Neo uses it only for that person's requests.
- **One for the organization:** there is a single connection for everyone.
- **Your own or a shared one:** Neo uses yours if you have connected it. If you have not, it tries the organization's connection.

<!-- fact: neo/core/connections.py :: another person's token is never returned -->

Members can use the organization's connection only after it is [opened to them](#who-can-use).

<!-- fact: neo/core/connections.py :: mode in \("personal", "org", "split"\) -->

Guests never get the organization's shared connections.

<!-- fact: neo/core/connections.py :: policy == "org" and _user_role\(canon\) == "guest" -->

## Who can use a connection {#who-can-use}

This setting is about the organization's connection. Your own connections stay yours whatever it says.

Open the app and find **Who can use this sign-in**. There are three choices:

- **Only me:** members cannot use it.
- **Ask me first:** a member asks with **Ask to use it**, and can use it after its owner says yes. This is the normal setting.
- **Anyone in my org:** any member's request can use it. The service sees the connected account, not the person who asked.

![The page of the Buffer app. Visible to is set to Org + guests, and Who can use this sign-in is set to Ask me first.](who-can-use.webp) Two separate settings: who can see the app, and who can use its sign-in.

The first owner of the server can always use the organization's connection.

<!-- fact: neo/core/connections.py :: if is_requester_primary or policy == "org" -->
<!-- fact: neo/core/connections.py :: "approve"\) or "approve" -->

<!-- fact: web/src/components/CredentialSharingControl.tsx :: Ask me first -->
<!-- fact: neo/domain/org_apps.py :: a == owner or _is_super\(a\) or a in list_owners\(slug\) -->
<!-- fact: neo/web/routes/api.py :: Only this connection's owner can change this -->
<!-- fact: web/src/components/CredentialSharingControl.tsx :: await requestBorrow\(slug -->
<!-- fact: neo/web/routes/grants.py :: /connections/\{slug\}/request-borrow -->

The first owner of the server decides this for the apps that come with Neo. For an app someone made, its owners decide too.

This is separate from who can see an app. Being able to open an app does not let someone use your sign-in.

## Disconnect {#disconnect}

1. Open **Apps** and choose the app.
2. Choose **Disconnect**.
3. Open your account settings at the service itself and remove Neo's access there too.

<!-- fact: neo/core/integrations_registry.py :: DISCONNECTED_KEEP_DAYS = 30 -->
<!-- fact: neo/web/app.py :: _reg\.purge_disconnected -->

Step 3 matters. Disconnecting stops Neo from using the sign-in, but the server keeps a set-aside copy for 30 days so that a mistake can be undone. Removing access at the service makes that copy useless.

## Remove an app and add it back {#remove}

If your organization does not use an app that comes with Neo, a super admin can take it away. Open the app, open its details with the arrow, and choose **Remove from Neo**. Read the note, then choose **Remove for everyone**.

<!-- fact: web/src/components/AppOwnership.tsx :: Remove for everyone -->

![The page of the Slack app. A note in red explains what removing it does, with the buttons Remove for everyone and Keep it.](slack-remove.webp) Neo says what removing the app does before you confirm.

The note also says what happens to saved sign-ins. Some apps keep them and others delete them. To undo the removal, choose **Add back** on the app's page.

<!-- fact: web/src/components/OrgSetupCard.tsx :: Add back -->

![A line that says Slack was removed from this Neo, with an Add back button.](add-back.webp) A removed app can come back.

## Apps that come with Neo {#list}

This list is read from Neo's own app records when these pages are built.

{{apps}}

An app marked "not yet tested" comes with Neo, but nobody has tried it with a real account. It may work, or it may need a fix first.

<!-- fact: neo/web/app_catalog.py :: TRIED_WITH_REAL_ACCOUNTS = -->

"Sign in" means you sign in on the service's own page. For an API key, you create a key at the service and enter it in Neo.

Not on the list? You can [make your own app](/docs/build-an-app/).

## Set up sign-in for everyone {#sign-in-apps}

These services need a one-time setup by a super admin before anyone can connect. Open **Settings**, then **Sign-in apps**, choose the service and follow its steps. The screen shows the exact redirect address to copy. These are the steps as that screen words them.

<!-- fact: web/src/pages/settings/ConnectProvidersPane.tsx :: Members then connect with one tap -->

![The Sign-in apps page with Microsoft 365 open: the setup steps, the redirect address to copy, and empty fields for the client ID and secret.](sign-in-apps.webp) Settings, Sign-in apps, with the steps for Microsoft 365.

![The Set up Slack for everyone window with six steps and four empty fields: Bot User OAuth Token, App-Level Token, Client ID and Client Secret.](slack-form.webp) You can also start from an app's own page. This is Slack. Neo checks the values with Slack before it saves them.

{{app-steps}}

Some other apps that connect by sign-in also need a one-time setup on a new server. If connecting takes you to a setup screen, ask a super admin to finish it first.
