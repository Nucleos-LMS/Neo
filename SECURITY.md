# Security Policy

## Reporting a vulnerability
Email **neosupport@nucleos.com**.
Please do not open a public issue. Include what you found, steps to reproduce,
and the version or commit. We aim to acknowledge within 3 business days and to
give a fix timeline within 10.

## Scope
In scope: the Neo server, web app, desktop bridge, voice pipeline, installer and
release-signing tooling in this repository.
Out of scope: your own deployment's credentials, third-party services Neo
connects to, and social engineering.

## Supported versions
Only the latest release receives fixes.

## Good-faith research
We will not pursue action against research that respects user data, avoids
disruption, and gives us reasonable time to fix before disclosure.

## Operators
Neo holds credentials for the services you connect. Keep `.env` files and the
vault key out of version control, run the installer's service units as the
dedicated unprivileged user, and keep the agent runtime updated.

Treat every mail, document and web page Neo reads as able to take over the turn that
reads it. A turn therefore runs under a Linux account that holds no key; the Neo
service holds the keys, asks you, and sends. Do not set `NEO_ALLOW_SHARED_ACCOUNT` on
a server that reads mail from strangers. What this does **not** stop: a turn can open
connections to the internet, so a taken-over turn can pass on what it was able to read
in that task. Connect only the mailboxes and files a person needs.
