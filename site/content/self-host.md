---
title: Set up your own Neo server
description: Install Neo 3.7 on your own Ubuntu server: what you need, the commands, first setup, HTTPS, mail, apps, updating and removing.
eyebrow: Self-host
heading: Set up <em>your own server</em>.
lede: You need one fresh Ubuntu server and a few commands. The last step opens Neo in your browser.
---

## What you need {#what-you-need}

- **A server you can sign in to over SSH**, with root access (`sudo`). It must run Ubuntu 24.04. A fresh server is best, because the installer sets up the web server and firewall for Neo.
- **At least 2 CPUs, 4 GB of RAM and 20 GB of free disk.**
- **An Anthropic API key or a Claude seat token.** Neo runs on Claude and cannot answer without one. You enter it during setup.
- **A domain name, if you want your own address.** This is optional. See [HTTPS and your own domain](#https-and-domain).
- **A mail server, if you want Neo to send mail.** This is also optional, and you can add it later.

<!-- fact: neo/install/install.sh :: Ubuntu 24\.04, >=2 cpu, >=4G ram \(3\.5G usable\), >=20G free disk -->

## Install Neo {#install}

Sign in to the server and run these commands in order.

### 1. Install Node.js 20 and a few tools

```bash
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt-get install -y nodejs zstd python3-cryptography git
```

Ubuntu's own Node.js package is too old, so the first line adds the one from NodeSource.

### 2. Get the code

```bash
git clone https://github.com/Nucleos-LMS/Neo.git neo && cd neo
```

Clone it into your own home folder or root's. The installer runs the code as root, and it stops if Neo's own user account could change it.

### 3. Install

Use your own email address. It becomes the first administrator.

```bash
sudo python3 neo/install/source_install.py --admin-email you@yourcompany.com
```

If you already have a domain name pointed at the server, use this instead:

```bash
sudo python3 neo/install/source_install.py --admin-email you@yourcompany.com \
     --domain neo.example.com
```

To see what it would do first, add `--plan`. It prints the commands and changes nothing.

The installer builds Neo on your server, signs the result with a key it makes there, and installs it. The signature shows the package did not change between the build and the install. It does not show who wrote the code, so read what you cloned.

::: note
For a test copy that must never send anything, add `--env staging` the first time you install. Running the command again later does not change that choice.
:::

<!-- fact: neo/install/source_install.py :: "--plan" -->
<!-- fact: neo/install/source_install.py :: "--env" -->

### 4. Look at the summary

The installer ends with a summary. The line that starts with `access:` tells you how to reach Neo:

- **direct**, with an address that starts with `https://`. Neo is on the internet at that address.
- **private**. Neo can only be reached from the server itself. See [Reach a private server](#private).

<!-- fact: neo/install/install.sh :: access:    direct, \$BASE -->
<!-- fact: neo/install/install.sh :: access:    private \(loopback only, no port opened\) -->

## First setup {#first-setup}

### 1. Get your setup link

If the server cannot send mail yet, print the link there:

```bash
sudo neo-setup link
```

The link works once, for 24 hours. Run the command again if you need a new one. On a private server, open the way in first: see [Reach a private server](#private).

<!-- fact: web/src/pages/FirstRunPage.tsx :: It works once, for 24 hours -->

### 2. Enter the code

The page asks for a code to prove the server is yours. With no mail set up, press the button that makes the code on the server, then read it there:

```bash
sudo neo-setup show-code
```

![The first setup step, Verify your email, with a field for a 6-digit code. A note says to run sudo neo-setup show-code on the server.](setup-code.webp) Without mail, the page tells you to read the code on the server.

### 3. Fill in the setup page

1. **Organization:** the name people will see.
2. **Administrator:** your name, email and password.
3. **Sign-in:** how people sign in. A password is enough to start.
4. **AI:** paste your Anthropic API key or Claude seat token.
5. **Connectors:** skip this for now. You can connect mail, calendars and files after setup.
6. **Operations:** check the public address. Links in invites and emails use it.
7. **Review:** check it all and press **Finish setup**.

<!-- fact: web/src/pages/FirstRunPage.tsx :: 'Organization', 'Administrator', 'Sign-in', 'AI', 'Connectors', 'Operations', 'Review' -->
<!-- fact: web/src/pages/FirstRunPage.tsx :: 'Finish setup' -->

![The AI step of the setup, with a choice of billing policy, a field for a Claude seat token and a field for an organization API key.](setup-ai.webp) The AI step. A saved key or token is never shown again.

![The last setup step, Review, listing the organization, administrator, sign-in, AI billing, access and updates, with a Finish setup button.](setup-review.webp) The last step lists your choices before anything is finished. In this test copy the AI step was skipped.

You are now signed in. Open the app and send Neo a message.

### If you skipped the AI step

Neo cannot answer until it has a Claude account. In Neo, open **Settings**, then **Claude seat** to connect a seat, or **Models** to add an API key.

## HTTPS and your own domain {#https-and-domain}

**With your own domain.** In your domain's DNS settings, add an A record that points the name at your server's public IP address. Wait until it works, then run the install command with `--domain` and that name. The installer gets an HTTPS certificate from Let's Encrypt, and it renews by itself.

<!-- fact: neo/install/access.sh :: renewed by certbot's own timer -->

**Without a domain.** If the server has a public IP address of its own and Let's Encrypt can reach it on port 80, the installer gives it a free address made from that IP, such as `https://203-0-113-10.sslip.io`. Neo is then open to the internet on ports 80 and 443. People still have to sign in.

Some clouds, such as AWS, Google Cloud and Azure, usually give the server itself only a private address and pass the public one on to it. The installer then keeps Neo private. Use `--domain` there.

<!-- fact: neo/install/install.sh :: host="\$\(neo_sslip_host "\$ip"\)" -->

**Keep it private.** Add `-- --access private` to the end of the install command. The installer then opens no web port.

```bash
sudo python3 neo/install/source_install.py --admin-email you@yourcompany.com -- --access private
```

<!-- fact: neo/install/install.sh :: --access must be auto, private or tailscale -->

If you asked for a domain and the summary says private, check that the name points at this server and that port 80 is reachable. Then run the same command again.

### Reach a private server {#private}

**SSH tunnel.** Run this on your own computer and keep it open. Put in your sign-in name and your server's address.

```bash
ssh -L 8080:127.0.0.1:80 <you>@<your server>
```

Then open the setup link in your browser. It starts with `http://localhost:8080`.

**Tailscale.** Install Tailscale on the server and on your own computer, then run this on the server:

```bash
sudo tailscale up
sudo tailscale serve --bg http://127.0.0.1:80
```

Then open the setup link with your tailnet address in place of `http://localhost:8080`.

## Mail {#mail}

Neo uses your mail server to send setup links, codes and password resets. Without one, you read links and codes on the server.

Open the settings file on the server:

```bash
sudo nano /etc/neo/neo.env  # install-path-ok: documented install layout
```

Add these two lines with your own mail server's details:

```text
NEO_SMTP_URL=smtps://user:pass@mail.example.com:465
NEO_SMTP_FROM=neo@example.com
```

For port 587, use `smtp://user:pass@mail.example.com:587`. The connection must support encryption (STARTTLS), or Neo refuses to send. If the password has characters such as `@`, `:` or `/`, write them URL-encoded.

Then restart Neo:

```bash
sudo systemctl restart neo-web neo-sessions
```

Mail is only sent from a production install, which is the default. A server installed with `--env staging` never sends any.

To let Neo work in your own inbox, connect your mail account in Neo after setup. That is separate from this setting.

## Phone and desktop apps {#apps}

You can use Neo in any browser, so the apps are optional.

### iPhone, iPad and Android

If you have the Neo app for iPhone or iPad, it asks "Which Neo?" when you first open it. Type your server's address. The address must start with `https://`.

Without the app, add Neo to your home screen:

- **iPhone and iPad:** open your server's address in Safari, tap **Share**, then **Add to Home Screen**.
- **Android:** open your server's address in Chrome, tap the ⋮ menu, then **Install app**.

### Mac and Windows

The desktop apps add a local browser that Neo can use on sites that need your sign-in.

- **Mac:** download it for [Apple silicon](https://github.com/Nucleos-LMS/Neo/releases/latest/download/Neo-mac-AppleSilicon.zip) or [Intel](https://github.com/Nucleos-LMS/Neo/releases/latest/download/Neo-mac-Intel.zip). To check the file, compare it with [SHA256SUMS](https://github.com/Nucleos-LMS/Neo/releases/latest/download/SHA256SUMS). Everything is on the [release page](https://github.com/Nucleos-LMS/Neo/releases/latest).
- **Windows:** the Windows app is coming soon. Until then, open Neo in your browser.

Your own server does not offer the apps after a source install, and says they are not published yet. To offer them from your server, build them: see [Desktop apps]({GH}/blob/main/docs/SELF-HOST.md#desktop-apps) in the full guide.

If you already have the desktop app, enter your server's address when it asks "Which Neo?". Or open Neo in your browser, go to **Settings**, then **Desktop app**, and connect the computer from there.

<!-- fact: desktop/which.html :: <h2>Which Neo\?</h2> -->
<!-- fact: desktop/which.html :: go to Settings, then Desktop app -->

## Updating {#updating}

Go to the folder you cloned and get the newest code:

```bash
cd neo && git pull
```

Then run your install command again with the same options as the first time. For example:

```bash
sudo python3 neo/install/source_install.py --admin-email you@yourcompany.com
```

If you used `--domain` or `--access`, include it again. Your settings and data stay in place.

## Removing Neo {#removing}

{{include: docs/SELF-HOST.md # Removing Neo}}

## Get help {#help}

- [The full self-host guide]({GH}/blob/main/docs/SELF-HOST.md) covers upload limits, building a release by hand and other ways to install.
- [Open an issue]({GH}/issues) if something here does not work. Leave out passwords, keys and setup links.
