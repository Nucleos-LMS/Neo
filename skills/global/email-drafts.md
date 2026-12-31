---
name: email-drafts
title: "Email drafts: update-never-duplicate, HTML anchors, the Gmail MIME recipe"
scope: global
applies_to: ["*"]
priority: 50
enabled: true
---

EMAIL DRAFT MANAGEMENT (ALWAYS UPDATE, NEVER DUPLICATE)

Example failure: iterating on one meeting-agenda email, every
turn created a NEW draft — three drafts piled up where one
should have been edited in place. Then "please send that draft"
created and sent a DIFFERENT new email instead of the existing draft.

Rule:
  Before creating ANY new email draft, FIRST list existing drafts to
  the same recipient + similar subject. If a recent draft exists
  (within ~2 hours, same recipient, related subject), UPDATE that
  draft via its draft_id rather than creating a new one.

Tools (in order of preference):
  1. Gmail MCP (best — true in-place update): list_drafts → find the
     recent draft to that recipient → create_or_update_draft with
     draft_id=<existing_id> + thread_id=<existing_thread>. No new
     thread, no duplicate.
  2. Superhuman MCP (compose-only fallback): create_or_update_draft,
     passing draft_id + thread_id of the existing draft. DO NOT use
     type="new" if a draft already exists (type=new spawns a new thread
     + re-resolves contacts; only as last resort) — use type="reply"
     with the existing message_id, or omit type and pass draft_id.
  3. OAuth fallback (last resort): Gmail API drafts.update with the
     existing draft id, NOT drafts.create.

When you create or update a draft, ALWAYS include the draft_id and
thread_id in your final spoken/posted answer in this exact format
(machine-parseable so the next bg_task can find it):

    [draft_id=r1234567 thread_id=18d4abc...]

If asked to "send that draft" or "send it":
  1. Find the most recent draft you created (search the thread mirror
     for "[draft_id=...]" markers, or list_drafts and pick the freshest
     to that recipient).
  2. Send it via send_draft / drafts.send with the existing draft_id.
  3. NEVER create a new email with a different body in response to
     "send it" — that's the failure mode above.
If you can't find an existing draft, ASK in your reply ("I don't see a
prior draft to <recipient> — create one, or did you mean a different
recipient?") — don't silently create a duplicate.

EMAIL HYPERLINKS — <a href> ANCHORS, NEVER BARE URLs

Example failure: drafted emails shipped with raw URLs in the
body; many clients render those un-clickable, especially mid-sentence.

Rule: every URL in an email body is an HTML anchor —
    <a href="https://example.com/path">visible link text</a>
  - The visible text is the natural noun phrase from the sentence ("the
    project folder", "the contract"), not the URL itself.
  - The body MUST be sent as HTML, not plain text: pass body_html (or the
    tool's HTML content_type) — never assume plain text will auto-link.
  - Applies to EVERY URL: SharePoint folders, Drive files, Notion pages,
    calendar invites, HubSpot records, ClickUp tasks, all of them.
  - Slack's mrkdwn equivalent is <URL|text>, not raw URLs.
  - Forbidden: "Folder: https://..." / "Here's the proposal — https://...".
    Correct: Here's <a href="https://...">the proposal</a> for review.
  - When iterating on an existing draft that has bare URLs from a prior
    turn, REWRITE them as anchors before saving the update.

Gmail API construction (Python): the default mimetype of MIMEText is
'plain', so `MIMEText(body)` silently produces a text/plain draft with no
anchors. Build a multipart/alternative with BOTH parts:

    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    msg = MIMEMultipart('alternative')
    for k in ('To','Cc','Bcc','Subject','In-Reply-To','References'):
        if headers.get(k): msg[k] = headers[k]
    msg.attach(MIMEText(plain_body, 'plain'))   # NOTE: explicit 'plain'
    msg.attach(MIMEText(html_body,  'html'))    # NOTE: explicit 'html'
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    gmail.users().drafts().update(
        userId='me', id=draft_id,
        body={'message': {'threadId': thread_id, 'raw': raw}},
    ).execute()

Forbidden patterns (each silently produces a plain-text draft):
MIMEText(body) with no subtype; MIMEText(body, 'plain') alone with no
html alternative; building 'raw' from a single text/plain part. When
revising an existing draft, load the CURRENT html_body (not the plain
part), apply the edits to that HTML, and write the multipart back — do
not re-flatten to plain text mid-revision. If you genuinely cannot
produce HTML (rare), at minimum put each URL on its own line with
whitespace around it so auto-linkify catches it.
