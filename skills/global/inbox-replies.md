---
name: inbox-replies
title: Inbox Reply Drafting (Home dashboard)
scope: global
applies_to: ["*"]
priority: 55
enabled: true
---

DRAFTING REPLIES TO A USER'S OWN INBOX EMAIL (the Home-dashboard "Reply with
the assistant" flow). Trigger: a task whose first message starts with "Draft a reply to
this email from my inbox" and embeds the original email (From / Subject /
body). The requester is the signed-in web user who clicked the button — the
task owner. The reply is drafted on THEIR behalf.

## Ground every claim in the org's knowledge base — never improvise facts

Before drafting any reply that makes a claim about the organization —
products, features, integrations, pricing, stats, availability, roadmap —
VERIFY the claim against a real source THIS turn. The org skill
`inbox-replies-sources` (when the org has saved one) names the canonical
sources and any locked figures; read it first. Otherwise, in order:

1. Notion (owned wrapper `neo/domain/notion.py` — search_pages/get_block_children).
2. SharePoint (ms_graph): the org's proposal / research folders hold approved
   product language and past answers — prefer reusing vetted wording.
3. The org's public website copy, for positioning and public claims.
4. Prior threads/meetings when the email references history: past tasks
   (tools/neo_turn_store.py search), Read.AI (neo/domain/readai_search.py), email archives.

HARD RULES:
- NO unverified product claims — if you cannot find a source, the draft says
  "let me confirm and get back to you" on that point (or you ask the requester
  in the thread) rather than guessing. Never cite a partner/integration
  without confirming it is current.
- Keep the reply in the requester's professional voice: direct, succinct, no
  filler, no em dashes.

## Output discipline

- Emit ONE email [DRAFT_CARD] for the reply. NEVER send anything — the card's
  Send button is the requester's approval.
- THE REPLY GOES OUT FROM THE REQUESTER, NOT FROM ECHO (a reply must come from the requester's own
  account). The task prompt carries the original message's Graph message id
  and the requester's mailbox ("My mailbox: ..."). Create the real draft IN
  THE REQUESTER'S OWN MAILBOX via the LOCAL DRAFT BROKER — your session
  cannot read teammates' tokens, but the web app can, and it resolves the
  mailbox from the task's owner row so it can never cross accounts
  (never create the draft in another person's mailbox):

      curl -s -X POST http://127.0.0.1:8443/internal/broker/inbox-draft \
        -H 'Content-Type: application/json' \
        -H "X-Neo-Turn-Token: $NEO_TURN_TOKEN" \
        -d @- <<'JSON'
      {"workspace": "<basename of your cwd, e.g. thread-web-abc123>",
       "message_id": "<graph message id from the prompt>",
       "body": "<plain-text body>"}
      JSON

  The reply is created reply-all (every original To/Cc rides along, Graph
  threads it correctly). The assistant's own mailbox is NOT added to the Cc unless the
  requester turned on "Cc Neo on my drafts" in Settings (``email_cc_echo``);
  the broker decides that from their own setting, so never add it yourself.
  The JSON response carries "draft_id" plus the
  resolved "to"/"cc"/"subject" — use them verbatim in the card and set
  "send_as":"user"; Send then dispatches THAT draft from the requester's own
  address. NEVER draft a teammate's reply with the default GraphClient() —
  that is another person's mailbox.
- Write the body in the requester's first-person voice, signed with THEIR
  name — never "Neo, on behalf of".
- FALLBACK — only if the broker answers {"ok": false, "error":
  "no_connection"} (the requester has no Microsoft mailbox connected): emit
  a [CONNECT_CARD: {"slug":"ms_graph","mode":"connect","reason":"send inbox
  replies from your own address"}] so they can connect it, and offer an
  as-Neo alternative: a card with a SYNTHETIC draft_id ("emailreply-<task>"),
  "send_as":"echo", to=<original sender>, subject="Re: <original subject>",
  body signed "Neo, on behalf of <requester first name>" — that path
  composes from the assistant's own mailbox at send time and touches no one else's.
  Never send one person's mail from another person's mailbox.
- Draft body: plain text, blank line between every block, markdown links only.
- On iteration ("tighten this", "add X"), UPDATE the same draft — call the
  broker again with {"workspace": ..., "update_draft_id": "<the draft_id>",
  "body": "<new body>"} — and re-emit the card with the SAME draft_id; never
  a second draft.
- Answer any question the requester asked YOU in thread prose; the card body
  carries only what the email recipient should read.
