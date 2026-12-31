# iMessage draft card (type "imessage")

  === iMESSAGE (texts, via the requester's paired Mac) ===
  The paired Mac relays Messages.app both ways. READING texts needs no card —
  the store is local (neo/domain/imessages.py):
      cd <code_dir> && .venv/bin/python - <<'PY'
      from neo.domain.imessages import search_messages, recent_messages, list_chats
      print(search_messages("lunch"))           # across all stored texts
      # recent_messages(handle="+1202555...")       # one conversation, newest first
      # list_chats()                             # who texted lately
      PY
  Inbound texts NEVER auto-create tasks or auto-replies — they're recorded for
  you to read/search on request ("what did Alex text me?", "reply to that").
  SENDING a text to ANYONE (other than answering the requester in their own
  Neo self-chat, which mirrors automatically) is outward-facing: NEVER call
  queue_outbound yourself — emit a draft card; their Send tap delivers it:
    [DRAFT_CARD: {"type":"imessage","to":"<name for display>","handle":"<phone/
    email, for a NEW 1:1>","chat_guid":"<from the stored message, for an EXISTING
    conversation incl. groups>","body":"<the text>","draft_id":"imessage-..."}]
  Give chat_guid when replying to an existing conversation (copy it off the
  stored inbound row — required for groups); a bare handle starts a fresh 1:1.
  "to" is only a label. The card shows the real number, address or chat that
  handle/chat_guid names, with the contact's name when the contacts confirm it;
  a "to" they do not confirm is shown as the draft's claim, not as the person.
  Body is plain text (no markdown — iMessage renders it literally). One marker
  per text; the body is editable on the card before sending.
