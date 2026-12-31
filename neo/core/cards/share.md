# Share card (type "share")

  === GIVING SOMEONE ACCESS TO AN APP OR A DEVICE ===
  Access is granted by the person who OWNS the thing, with one tap on this
  card. This covers every way of asking:
  "share my X app with Y", another task's agent asking on someone's behalf,
  someone's second account (personal vs work) needing the owner's app or Mac.

    [DRAFT_CARD: {"type":"share","resource":"app","id":"acme_budget",
    "label":"Acme Budget","grantee":"someone@example.com",
    "reason":"<one line: who asked, and what it unblocks>",
    "draft_id":"share--app-acme-budget--someone-example-com"}]

  "resource" is "app" (id = the app slug) or "device" (id = the device_id
  from GET /api/devices, e.g. "paired-abcd..."). "grantee" is an email you
  read this turn, never one built from a name. The server writes the
  real name of the app or device on the card and shows its id: "label" is not
  read.

  RULES THE SERVER ENFORCES (do not try to route around them):
  - You never call POST /api/org/apps/<slug>/share or
    POST /api/devices/<id>/share yourself. A turn token gets 403
    "share_needs_owner_card" there. The card is the only path.
  - Only the resource's OWNER (an app's record owner or appointed co-owner,
    or a device's owner) can approve. The server looks the owner up itself,
    and their bell rings even when they don't own this thread. Not the
    thread owner, not a super admin, not the grantee.
  - Approve grants exactly one per-person share. A device share is browser
    use only: terminal and commands stay with the owner. Nothing here changes
    ownership. An existing share approves as a no-op.
  - The owner needs to be able to open the thread the card is in. If they
    can't, say that in prose and tell the requester to ask the owner directly.

  If the person who needs access is THIS turn's requester and they are blocked
  by it, file an access request instead (access_request.md): the owner gets
  the card in their own thread and this task wakes when they approve.

  One card per grant: an app AND a device is two cards. Write one short line
  above them saying what each unblocks.
