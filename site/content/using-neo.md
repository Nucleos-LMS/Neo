---
title: Using Neo
description: Your first conversation with Neo 3.7, and how tasks, files, approval cards, reminders and saved preferences work.
eyebrow: Using Neo
heading: Use Neo, <em>day to day</em>.
lede: You ask for something in plain words. Neo works on it in a task you can come back to.
---

## Your first conversation {#first-conversation}

1. Open Neo in your browser, at the address your administrator gave you, and sign in.
2. Open **Tasks** and choose **New**. In some places this is a round button with a plus sign.
3. Type what you want done, then choose **Send**.

<!-- fact: web/src/pages/TaskListPage.tsx :: New conversation -->

![The sign-in page with fields for email and password and a Continue with Google button.](sign-in.webp) The sign-in page. The buttons depend on how your server is set up.

![An empty new conversation. The message box at the bottom reads: Read the attached quote and list anything that changed since the last one.](new-conversation.webp) A new conversation. The paper clip adds a file and the arrow sends.

Write to Neo the way you would write to a colleague. Say what you want, who it is for and when you need it. For example: "Read the attached quote and list anything that changed since the last one."

You can keep typing while Neo works. To change direction, send another message in the same conversation.

Neo can only read your mail, calendar or files after you connect them. See [Connect your apps](/docs/apps/).

## Tasks and threads {#tasks}

Every conversation is a task, and its messages are the thread. Your tasks are listed under **Tasks**.

- **Find one:** the search box finds tasks by what they are about, not only by exact words.
- **Rename it:** open the task and choose **Rename thread**.
- **Keep it handy:** choose **Star thread**.
- **See what needs you:** a task that needs an answer has a marker in the list.

<!-- fact: web/src/pages/TaskListPage.tsx :: Search tasks by meaning -->

Start a new conversation for a new subject. Neo then has only the messages that matter for that work.

### Bring in someone else {#share}

A thread is visible to its owner and the people added to it. If you own the thread, choose the plus sign next to the names at the top. Type a name or an email address and pick the person.

![The top of a thread. Pr is typed next to the owner's name, and Neo suggests Priya Shah.](add-person.webp) Type a few letters and Neo suggests people it knows.

<!-- fact: web/src/components/live/ParticipantsRow.tsx :: ariaLabel="Add participant" -->
<!-- fact: neo/web/routes/api.py :: Only the thread's owner can change who's on it -->
<!-- fact: neo/web/routes/api.py :: title=|naming the thread by its TITLE ONLY -->

- They can read the whole thread, including earlier messages, and reply in it.
- Only the thread's owner can add or remove people. Anyone else can only remove themselves.
- Another member who opens the link without being added sees the thread's title and a way to ask for access. They do not see the messages.
- Someone from outside your organization joins as a guest. See [what guests can do](/docs/people/#roles).

### Several jobs at once {#workers}

Neo can split a big request into jobs that run side by side. Each job has a card in the thread that shows how far it is.

![A thread where Neo compares prices at four suppliers at once. Each supplier has its own card with a progress bar and the number of items compared.](workers.webp) Four jobs, one for each supplier, with a progress card each.

While jobs run, a button at the top of the thread shows how many there are. It opens **Workers**, a list of the task's jobs. You can stop a single job there. Jobs keep running when you close the page.

<!-- fact: web/src/components/workers/WorkerPanel.tsx :: Close workers panel -->
<!-- fact: web/src/components/workers/WorkerPanel.tsx :: <WorkerStop -->

![The Workers list beside a thread. Four running jobs, each with its latest line and a Stop button.](workers-panel.webp) The Workers list. The bar at the bottom of each job shows when it was last active.

### Watch the browser {#browser}

Some work happens on websites. Choose **Open browser** at the top of a thread to see the browser next to the conversation. While you have control you can click and type in it yourself. Choose **Let Neo drive** to hand it over.

<!-- fact: web/src/components/live/BrowserHeaderButton.tsx :: Open browser -->
<!-- fact: web/src/components/live/RemoteControlBar.tsx :: Let Neo drive -->

![A thread on the left and a live browser on the right, open at example.com. The bar above it says You're driving, next to a Let Neo drive button.](browser-pane.webp) The browser next to a thread. This one runs on the server, and a person is in control.

## Files {#files}

Choose **Attach a file**, or drag files onto the message box. Then say what you want done with them.

![Neo's answer in a thread: a small cost table, and a link to the spreadsheet it made, fern-bench-cost.xlsx.](files.webp) Files that Neo makes are in its answer. Choose one to open it.

By default a file can be up to 1024 MB. Your administrator can change that limit. When the server is short of disk space, Neo first clears temporary files. If there is still no room, it refuses the file and says how much is free.

<!-- fact: neo/core/upload_limit.py :: DEFAULT_MB = 1024 -->
<!-- fact: docs/SELF-HOST.md :: If there is still no room the file is refused -->

## Approval cards {#approval-cards}

When Neo prepares an email, a chat message or a calendar invite for you, it shows it as a card in the thread. The card is a draft that you can check and act on.

1. Check who it goes to and which account it is sent from.
2. Read the text. On email and chat cards you can edit it in the card.
3. Choose **Send**. If you do not want it, choose **Discard**, where the card has it.

<!-- fact: web/src/components/live/EditableEmailDraftCard.tsx :: 'Discard this draft\? It will be deleted from your mailbox too\.' -->

![An email card in a thread with From, To, Cc and Subject, the text of the mail, and buttons to send, schedule or discard it.](email-card.webp) An email card. Nothing is sent until you choose Send.

The button depends on the card. A calendar card, for example, has only **Send invite**. If you do not want the invite, leave the card alone.

![A calendar card in a thread with the title, time and guests of a meeting, and a Send invite button.](invite-card.webp) A calendar card.

When you discard an email draft made in Microsoft 365, Neo also tries to delete it from your mailbox. A Gmail draft stays in Gmail until you delete it there.

To send an email or chat message later, choose **Schedule** and pick a time and time zone. You can cancel it until it goes out.

![The Schedule send window with a date, a time and a time zone.](schedule-send.webp) Pick when it goes out.

<!-- fact: web/src/components/live/ScheduleControl.tsx :: Schedule send -->

You can also ask for changes in the thread, such as "make it shorter". Check the card again before you send it.

Guests can read cards but cannot send from them.

<!-- fact: neo/web/draft_gate.py :: guest_cannot_send -->

For what this does and does not protect you from, see [Safety](/docs/safety/).

## Reminders {#reminders}

Ask in plain words: "Remind me on Friday at 9 to send the invoice." When it is due, Neo puts it in your notifications. If you asked in a thread, the notification opens that thread.

<!-- fact: neo/core/notify_user.py :: def notify_reminder -->

A reminder can happen **Once**, or repeat: **Daily**, **Weekdays**, **Weekly**, **Monthly** or **Yearly**. You can also ask for a gap, such as every 2 hours.

<!-- fact: neo/core/reminders.py :: _MIN_INTERVAL_SECS = 60 -->
<!-- fact: neo/core/reminders.py :: downtime produces ONE -->

- Times are in your own time zone. A 9:00 reminder stays at 9:00 when the clocks change.
- If the server was off when a repeating reminder was due, you get it once when it is back, not once for each time you missed.
- To see, change, pause or remove reminders, open **Tasks**, then the **Scheduled** tab.

![Three reminders: one on weekdays at 9:00 AM, one every Monday at 8:00 AM and one that happens once, each with its next time.](scheduled.webp) Reminders in the Scheduled tab, each with its next time.

## Saved preferences {#preferences}

Tell Neo how you like things done and ask it to remember: "Remember that I sign emails with my first name." It saves this as a skill and uses it in later conversations.

<!-- fact: web/src/pages/SkillsPage.tsx :: Tell Neo to remember how you like things done -->
<!-- fact: web/src/pages/SkillsPage.tsx :: next run -->

To see them, open **Apps**, then **Skills**. You can turn one off, or choose **Edit** to change the text. Changes apply the next time Neo runs.

![Two saved skills, each with a switch. How we write to suppliers is marked global, and Weekly order list is marked personal.](skills.webp) One skill for everyone and one that is yours. The switch turns it off for you.

Skills marked **global** apply to everyone, and only a super admin can write them. You can still turn one off for yourself.

<!-- fact: neo/core/org_skills.py :: only a super admin can write a global skill -->

## Neo on your phone {#phone}

![Neo's home page on a phone.](phone-home.webp) The home page.
![An email card on a phone, with its send button.](phone-card.webp) An email card. You can check and send it from your phone.
![Progress cards of several jobs on a phone.](phone-workers.webp) Several jobs and how far they are.

Neo works in your phone's browser, and you can add it to your home screen. See [Phone and desktop apps](/docs/self-host/#apps).
