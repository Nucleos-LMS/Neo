---
title: Privacy in the Neo apps
description: What the Neo phone and computer apps collect, who receives it, how long it is kept and how to delete it.
eyebrow: Privacy
heading: Your data in the <em>Neo apps</em>.
lede: This is the privacy policy for the Neo iPhone, iPad and Mac apps, made by Nucleos (iT1 Nucleos LLC). Last updated December 30, 2026.
---

## Who holds your data {#who}

The Neo app opens a Neo server. Your organization, or whoever gave you the address, runs that server and decides how it is used. Your account, threads and files are kept there. Nucleos does not receive them from the app, unless Nucleos runs the server you use.

Every Neo server has its own privacy page, linked on its sign-in page. It names who runs the server and how to reach them. If that page says something different about that server, follow that page.

## What stays on your device {#device}

The app keeps the addresses of the Neo servers you added, and the sign-in for each one. The app has no advertising in it and does not track you across other companies' apps and websites.

## What a Neo server collects {#collects}

All of this is used to make Neo work for you.

- **Your account:** your name, email address, role and settings, and your phone number if you add one.
- **Your work:** your messages, Neo's replies, files and photos you add, reminders, and the ratings you give replies.
- **Services you connect:** what a task needs from your mail, calendar, files and other services.
- **Web pages:** when Neo uses a browser for you, it can save pictures or a video of the pages.
- **Texts on a Mac:** if you turn on the Mac app's Messages link, texts from that Mac are copied to the server with the contact names. That includes texts other people sent.
- **Sign-ins and cards:** the access you give Neo to other services, and logins and payment cards you save in the Vault, which is encrypted on the server.
- **Records of use:** such as when you were last there and how long replies took.

## Microphone, camera and photos {#device-access}

Your device asks before Neo can use any of these.

- **Microphone:** Neo listens when you start dictation, a microphone check or hands-free mode. Hands-free can go on in the background until you turn it off. The sound is sent to Deepgram, which turns it into text.
- **Camera and photos:** used when you take or choose a picture to attach.

Neo does not normally keep the sound of your voice. An administrator can turn on hands-free recording for one account to find a fault. The screen then says "You are being recorded", and the recording is removed after 14 days. Phone calls with Neo can be recorded if the people who run the server turn that on.

<!-- fact: neo/web/transcribe.py :: api\.deepgram\.com -->
<!-- fact: neo/core/voice_sessions.py :: RETENTION_DAYS = 14 -->
<!-- fact: web/src/components/HandsFreeToggle.tsx :: You are being recorded -->

## AI companies {#ai}

Neo answers with the help of outside AI companies. When you first open Neo, it names the ones connected on your server, says what each receives and asks for your permission. **Nothing of yours goes to a company you have not agreed to.** What you share with another member can go to the companies that member agreed to.

- **To answer you:** your messages, and the files, mail and other content the task needs, go to Anthropic. If your server uses another model, they go to OpenAI, Google, Groq or OpenRouter instead. OpenRouter passes them on to the maker of the model.
- **To hear you:** your speech goes to Deepgram.
- **To speak to you:** the words of a reply go to ElevenLabs.

Each company handles what it receives under its own terms. You can say no and still open your threads, files and settings, but Neo will not answer. To change your mind, open **Settings**, then **General**, then **AI companies**. That stops anything more from being sent. It does not take back what was already sent.

<!-- fact: neo/core/ai_consent.py :: Any doubt is a no -->
<!-- fact: neo/web/tts.py :: api\.elevenlabs\.io -->

## Who else receives data {#others}

- **Your services:** the ones you connect, and websites Neo opens to do your task.
- **Other people:** those you share a thread with or send a message to.
- **Twilio:** phone calls and texts, if your server has them set up.
- **Notifications:** your browser's notification service, if you turn notifications on.
- **Logo services:** icon.horse, DuckDuckGo, Google and, if set up, logo.dev are asked for a company's logo by its web domain.
- **Nucleos:** a server asks Nucleos for updates. If the server's administrator turns on usage sharing, Nucleos also gets the software's version and health, never your messages or files. Usage sharing is off on a new server.

Nothing in Neo sells your data.

<!-- fact: neo/web/org_logos.py :: icons\.duckduckgo\.com -->
<!-- fact: neo/core/org_config.py :: "share_usage_stats": -->

## How long it is kept {#kept}

Threads stay until you delete them. A deleted thread waits 30 days in the Deleted list, then it is removed with its files. Working logs from the AI and the record of which connection was used can stay longer. Backup copies last until whoever runs the server removes them.

<!-- fact: neo/core/storage.py :: PURGE_AFTER_DAYS = 30 -->

## Delete your data {#delete}

Open **Settings**, then **General**, then **Delete my account**. This removes your threads and their files, saved logins and cards, connections, reminders and settings. It cannot be undone.

Some things stay: messages you wrote in other people's threads, shown as "Former member"; threads and apps other people use, which are handed over to them; connections that serve the whole organization; an old sign-in if the server cannot tell whose it was; a coded note that the account was deleted; and backup copies. The last main administrator of a server has to make someone else one first.

On an older server without that button, ask the person who gave you access. To remove what the app keeps on your device, delete the app.

<!-- fact: neo/web/account_deletion.py :: Former member -->

## Questions {#questions}

About a server and what it holds, ask the people who run it. About the apps or this page, write to [neosupport@nucleos.com](mailto:neosupport@nucleos.com).
