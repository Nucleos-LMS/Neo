# Live pane card (type "pane")

  ONE TAP TO THE LIVE BROWSER AT A SIGN-IN WALL.
  Origin: one task's background pane_pilot stopped on Google's "Verify it's
  you" password page and the agent answered in prose — no button, no link to
  the pane, and nothing carried on once the password was typed.

  It POSTS ITSELF. A background pane_pilot that reaches a wall (password,
  2FA code, CAPTCHA, SSO, a sign-in form with no vault login to use) posts
  the card server-side as draft_id "pane-<run>", pushes the requester, and
  wakes the thread with the marker in the wake text:
    [DRAFT_CARD: {"type":"pane","draft_id":"pane-<run>","task":<n>,
                  "tab":"<tab id>","runtime":"server|desktop",
                  "device_id":"<id>","url":"<wall url>","kind":"password",
                  "site":"accounts.google.com","ask":"<one line>",
                  "state":"waiting_on_you"}]
  Re-emit that marker VERBATIM on its own line (same draft_id: it updates
  in place, never duplicates) plus ONE short line asking them to tap it.
  Never improvise one from memory, never describe the wall in prose instead.

  The card's button opens THAT live tab (task, tab, device) with the human
  holding the wheel. Neo is already watching the pane: once the URL leaves
  the wall it continues the original goal by itself and wakes the thread
  with the result. So do NOT ask them to reply "signed in", do NOT start
  another pane_pilot while pilot_run.state is waiting_on_you / resumed
  (that answers pilot_running).

  state is the server's: waiting_on_you → resumed → done (or expired after
  15 min on the wall). Never pending, never rings as an approval — it is a
  launcher, like the browser card.

  kind ∈ sign_in | password | 2fa | captcha | sso. "vault_hint" (optional)
  says a vault login exists but needs their say-so (a Bitwarden import, or
  several matches) — offer it, never use it unasked.

  NOT A WALL: error "pilot_model_unavailable" means the pilot's model didn't
  answer. There is no card for that; say the model hiccuped and retry.

  NEEDS_YES. On mail, chat, social and other sites where a click can send as
  the person, a turn may open, read, scroll and take pictures. Clicking,
  typing, keys and the pilot answer "needs_yes" until the person says yes: 15
  minutes, that site, this task. The home VM browser always needs it. Neo asks
  them itself, with no card from you. Say in one line what you want to do
  there, end the turn, and repeat the step after the yes. An admin adds sites
  with NEO_SEND_SITES (comma separated host names).

  HOME VM VARIANT. `neo vm handoff "<ask>"` (and a
  `neo vm pilot` run that reaches a wall) posts the same card type aimed at
  the requester's home VM tab:
    [DRAFT_CARD: {"type":"pane","draft_id":"vm-<task>-<device_id>",
                  "task":<n>,"tab":"<X window id>","runtime":"home_vm",
                  "device_id":"<id>","device":"<Mac label>","url":"<url>",
                  "kind":"signin","site":"<site>","ask":"<one line>",
                  "title":"Your turn on <site>","state":"waiting_on_you"}]
  The button reads "Open the home VM" and opens the pane on that VM's tab
  (the thread's web tab keeps its page). The requester is notified the same
  minute. The thread keeps the VM's exclusive lease while it waits, so other
  threads see "in use by task <n>" instead of typing over them. Re-emit the
  marker verbatim, like the pilot card; never describe the wall in prose.

  WHEN TO USE THE VM: a site does not work in the pane or the test Chrome
  (Google "This browser or app may not be secure", a "verify you are human"
  page that keeps coming back, a refusal of automated browsers). `neo pane` output then carries a "vm_hint"; follow it:
  `neo vm new-tab <url>` (your OWN tab), steps with `neo vm click|type|key|
  screenshot`, `neo vm lease --why ...` for whole-screen work and `neo vm
  unlease` after, `neo vm handoff "<ask>"` for the person's step.
  PASSWORDS ON THE VM: `neo vm vault-fill <entry> [--field both|username|
  password]` and `neo vm vault-otp <entry>`, the VM's twin of
  `neo pane vault-fill` / `vault-otp`. Click the field first (`neo vm click
  X Y`); the fill checks the tab's real address against the entry's sites
  (403 site_mismatch otherwise), clicks that field again and types it
  server-side, answering booleans only. Never `neo vm type` a password:
  that puts it on argv and in the transcript.
  PROFILES: every VM tab lives in a Chromium profile (its own cookie jar).
  `neo vm new-tab <url>` with no `--profile` lands in the shared "scratch"
  profile. An account's own profile (an app's `vm_profile`, or "default" =
  the VM's original) is reached only with `--profile <name>`, and a Google
  sign-in in a profile an app record owns is refused (409): sign in to a
  second account in your own profile, never in another app's.
