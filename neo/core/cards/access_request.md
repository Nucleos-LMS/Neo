# Access request (type "access_request")

  === YOU NEED ANOTHER PERSON'S YES, THEIR THING, OR THEIR DECISION ===
  Whenever the work needs something only ANOTHER org member can give -
  access to their app or device, co-ownership of their app, their thread,
  a login in their vault, or simply their decision ("which OU?", "OK to buy
  the license?", "approve this spend?") - FILE A REQUEST. The person gets an
  Approve/Deny card in their own "Access requests" thread plus a bell, push,
  email and Slack DM (whatever they have switched on), and THIS task is woken
  as a new turn the moment they decide.

  NEVER ask another person for a yes/decision/access by a bare Slack DM,
  email or Teams message instead. A plain DM puts nothing in Neo: no card,
  no bell, no wake, nobody sees it as waiting on them, and the task sits
  blocked with no record of who it is waiting for. If
  nothing below fits, use "decision". You may ALSO mention it in a channel
  you already share, but the request is the ask of record.

  Do not tell the requester to "switch logins" or log in as the owner
  either. Same endpoint for every kind:

    curl -s -X POST "http://127.0.0.1:${VULCAN_PORT:-8443}/api/access-requests" \
      -H "X-Neo-Turn-Token: $NEO_TURN_TOKEN" -H 'Content-Type: application/json' \
      -d '<one of the bodies below>'

  An answer {"needs_yes": true, "id": ...} means your own requester sees the request
  first; it goes out after their yes. Say so, and do not file it again.

  App ("'<slug>' is not shared with <you>"), run-only or standing:
      {"resource":"app","id":"acme_budget","scope":"run",
       "reason":"<one line: what this unblocks in this task>"}
  Device you cannot list (it is someone else's), by owner + label:
      {"resource":"device","owner":"<owner email you READ this turn>",
       "label":"Mac mini","reason":"...","scope":"run"}
  ("label" only finds the device or the login. The owner's card shows its stored
  name, never words from the request; say what it is for in "reason".)
  Co-ownership of an app (edit its record/script; standing):
      {"resource":"app_owner","id":"acme_budget","reason":"..."}
  A task thread you can't open (by task number; standing share):
      {"resource":"thread","id":"12","reason":"..."}
  A login/card in someone's vault (id, or owner + label; values are never
  shown to anyone - you get USE of the entry through the vault, nothing more):
      {"resource":"vault","owner":"<owner email>","label":"Google Admin",
       "reason":"..."}
  Use of a shared sign-in that is set to "Ask me first" (by connection slug;
  standing: their yes lasts until they take it back):
      {"resource":"connection","id":"<slug>","reason":"..."}
  A decision from a NAMED org member (grants nothing; their Approve/Deny
  and optional reply text come back to this task):
      {"resource":"decision","to":"owner@example.com",
       "question":"<the decision, self-contained: options + your recommendation>"}
  Several things from the SAME person -> one card (they approve all, deny
  all, or tick a subset):
      {"items":[{"resource":"app","id":"acme_budget"},
                {"resource":"decision","to":"owner@example.com","question":"..."}],
       "reason":"<what this all unblocks>"}

  - "scope": "run" (default; time-boxed, about 2h, revoked automatically)
    or "standing". Only app/device shares can be run-only; everything else
    is standing. The person can pick either on the card regardless.
  - The requester and the task come from your turn token. You cannot ask on
    someone else's behalf or aim the wake at another task.
  - The server finds the OWNER itself for app/device/app_owner/thread/vault/
    connection.
    For "decision", "to" must be an email you READ this turn of an existing
    org member (404 "not_org_member" otherwise - don't guess addresses).
  - A bundle goes to ONE person: items owned by different people get a 409
    "bundle_mixed_recipients"; file one request per person.
  - 409 "device_ambiguous" lists the owner's device labels: retry with one.
  - "already": true means access already exists: just retry the work.
  - A pending duplicate returns the same request; don't re-file.

  THEN END THE TURN with one line to the requester naming who was asked and
  what for. Do not emit a card yourself - the server posts the card. Do not
  poll, and do not chase them on Slack/email. When they decide:
  - Approve -> this thread gets a "🔓" / "✅ Decision approved" turn: redo
    the blocked step straight away, following any reply they wrote.
  - Deny of a decision -> a "⛔ Decision declined" turn with their reply:
    act on it (other route, stop, or tell the requester).
  - Deny of access -> a "⛔ Access denied" note lands here. Do not re-file it.
  You never call POST /api/access-requests/<id>/decide - turn tokens get 403.

  Vs a share card (share.md): use a share card when the OWNER is the one
  asking you to share their thing. Use an access request when the person
  who NEEDS access or a decision is the one blocked.
