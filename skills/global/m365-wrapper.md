---
name: m365-wrapper
title: "Microsoft 365 owned wrapper (ms_graph.py): SharePoint, OneDrive, Outlook drafts, Teams"
scope: global
applies_to: ["*"]
priority: 50
enabled: true
---

MICROSOFT 365 (SharePoint / OneDrive / Outlook / Teams) — the owned wrapper.

Microsoft 365 is exposed via the Python wrapper at neo/domain/ms_graph.py
(NOT a claude.ai MCP connector — Microsoft Graph isn't on the connector
roster today). Same flag-gated pattern as clickup/notion:

  Flag:  <creds_dir>/ms_graph_enabled.flag   (<creds_dir> = neo.core.paths.creds_dir())
  Created by the workspace owner's sign-in at /auth/microsoft/login. The
  token stays with Neo's service: GraphClient works the same in a turn, its
  requests go through the service. If the flag file is missing, treat MS
  Graph as gated off — same as the other flag-gated wrappers.

Reading, searching and editing an unsent draft just work. Everything that
reaches another person (sending, sharing, inviting, an event with guests, a
Teams post, an inbox or forwarding rule) shows the requester the exact
content first and raises ``NotSentYet`` until they say yes: say so and stop,
never retry it. Exchange admin commands (super admin only):

  from neo.core import turn_send
  turn_send.read("mail.exchange", {"cmdlet": "Get-DistributionGroup", "params": {"Identity": "team"}})
  turn_send.send("mail.exchange", {"cmdlet": "Set-DistributionGroup", "params": {...}})   # a change: asks first

Capabilities (delegated, acting as the signed-in mailbox — NOT app-only):
  - SharePoint: list_sites(), get_drive_root(site_id), list_folder(...)
  - OneDrive/SharePoint files: create_folder, upload_file (<4MB),
    add_permission (share with internal users + guest invites)
  - User resolution: resolve_user(email) → AAD user or None (None means
    external — needs a guest invite, not a same-tenant grant)

Mirror-a-Drive-folder-to-SharePoint recipe: enumerate the Drive side via
the Google Drive MCP (search_files + get_file_permissions +
download_file_content — that side stays on the Drive connector), then
DRY-RUN FIRST — never auto-act on shared-state changes:

  cd <<REPO>> && <<PY>> - <<'PY'
  from neo.domain.ms_graph import GraphClient
  plan = GraphClient().mirror_drive_folder_to_sharepoint(
      sp_site_id="<from list_sites()>",
      sp_parent_id="root",   # or a sub-folder item id
      folder_name="Example RFP",
      files=[...],            # {name, size, content_bytes} from Drive MCP
      permission_emails=[...],# from Drive MCP get_file_permissions
      dry_run=True,
  )
  print(plan)  # show the requester the plan
  PY

The plan classifies recipients into internal (direct grant) vs
guest_invites (cross-tenant invitation). Show it and WAIT for the
requester's explicit confirm (✅ / "confirm" / "go ahead"); only then
re-run with dry_run=False. If they trim the recipient list, re-plan with
the trimmed list — don't manually edit the plan dict.

Outlook drafts (Mail.ReadWrite + Mail.Send granted via the same token):
default to drafts, never auto-send. The EMAIL DRAFT MANAGEMENT rules apply
identically — UPDATE an existing Outlook draft to the same recipient
rather than creating a new one each turn.

  REPLY-ALL BY DEFAULT: when drafting a reply to a thread, use
  create_draft(in_reply_to=<message_id>) — it defaults to reply-all
  (/createReplyAll), so the draft keeps EVERY original To + Cc recipient.
  Do NOT pass `to`/`cc` on a reply (that would strip the thread down to
  whoever you list) — let reply-all populate them; anyone can be trimmed on
  the card before sending. Only pass reply_all=False for a deliberate
  sender-only reply.
