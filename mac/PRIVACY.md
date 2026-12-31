# iMessage Privacy & Policy — Neo

**Status:** DESIGN ONLY. No iMessage bridge code exists in this repo. This document defines the policy Neo's iMessage channel MUST conform to before any code is merged. Defaults below are "MUST be" defaults; "currently are" reflects bridge code state, which is **unimplemented (no defaults exist yet).**

---

## 0. Threat model (one paragraph)

iMessage is materially different from SMS, email, Slack, and voice because **The owner is the only consenting party**. Every other channel has the owner on one end and someone who chose to email/call/Slack a work address on the other end. iMessage carries messages from family members, friends, casual contacts, and group-chat participants who **never opted into being processed by an LLM, summarized to a third-party VPS, or stored in a Postgres row.** Apple's E2E encryption guarantee means those senders had a reasonable expectation that their plaintext lived only on the owner's devices and the recipients' devices. A bridge breaks that expectation. The policy below exists so the owner can use Neo on iMessage without (a) violating the trust of people who messaged them personally, (b) creating a liability surface under wiretap / two-party-consent statutes (some US states require two-party consent), or (c) exposing Apple-account-level TOS risk.

---

## 1. Architecture decision: BlueBubbles, not AppleScript

**Decision:** BlueBubbles (open-source Mac bridge) running on the owner's MacBook, with a hardened relay to the Neo server.

Rationale:
- AppleScript automation against Messages.app is brittle, breaks on every macOS point release, and requires Accessibility + Full Disk Access permissions on a daily-driver laptop. Worse, it can't reliably distinguish read vs. unread, can't suppress read receipts, and can't observe group membership cleanly.
- BlueBubbles reads `~/Library/Messages/chat.db` directly (SQLite, append-only WAL). It does NOT send messages through any Apple private API; it sends via AppleScript-driven `Messages.app` send, which Apple has tolerated for years (Beeper, AirMessage, BlueBubbles all use this). This is the smallest-surface option.
- Critically: chat.db is **already plaintext on the owner's Mac** once delivered. Reading it does not "break" E2E — the encryption boundary already terminated at the owner's device. The privacy concern is what we do *after* reading, not the read itself.

---

## 2. Group chats — the hardest problem

**Default MUST be: Neo is BLIND to group chats. Period.**

- Neo ingests **only 1:1 threads.** Group threads (>2 participants, including the owner) are filtered out at the bridge layer **before** any data leaves the Mac.
- Filter location: in the BlueBubbles relay shim on the Mac, not on the VPS. This means group messages never traverse the network, never hit the VPS, never enter the LLM context window, and never get logged. Defense in depth — even if VPS-side filtering had a bug, group content cannot leak because it was never sent.
- Implementation: query `chat.db` for `chat.style` — `chat.style = 43` is group, `chat.style = 45` is 1:1. Drop everything where style ≠ 45.
- **No "summarize my group chats" feature, ever.** Even if the owner asks for it, the answer is no, because the other 4 people in the chat didn't consent. This is a hard product rule, not a configurable flag.
- **Edge case:** if a 1:1 thread later adds a third participant (becomes a group), bridge drops the thread from that point forward and emits a Slack DM to the owner: "Thread with X became a group; Neo is no longer reading it."
- **Edge case:** group → 1:1 conversion. Bridge does NOT auto-resume; the owner must explicitly re-add to allowlist, because the prior context was group context.

Currently: no bridge exists, so currently there is no enforcement. This MUST land before the first allowlist entry is added.

---

## 3. Read receipts

**Default MUST be: Neo's reads NEVER trigger read receipts.**

- BlueBubbles reads chat.db directly without going through Messages.app's "mark as read" path, so by default this is satisfied. The risk is only if we ever switch to AppleScript or use Messages.app's URL handlers.
- Hard rule: the bridge MUST NOT call `Messages.app` "mark as read" or send `aps_attempted=true` markers under any circumstance.
- The owner's own reads in Messages.app continue to work normally; Neo is invisible to the Apple read-state machinery.
- Why this matters: if a contact sees a read receipt while the owner is away, an automated system has given them a false signal about what the owner did. That is deceptive, however small.

---

## 4. Typing indicators

**Default MUST be: Neo NEVER sends typing indicators.**

- Typing indicators are sent by Messages.app when the user is actively typing in the input field. The bridge sends finished messages only.
- Hard rule: no scripted "start typing" / "stop typing" simulation. If we ever feel tempted to add typing indicators "for realism," that's a sign we're impersonating the owner, which is exactly what Section 9 says we're not doing.

---

## 5. Disappearing messages

iMessage has no native disappearing-message feature (unlike Signal/WhatsApp). Some 3rd-party clients do; not relevant here. **No special handling required.** If Apple ships disappearing messages later, bridge MUST honor the disappear timestamp and purge from Neo storage at the same time the OS purges from chat.db. Tracked as a future invariant.

---

## 6. Re-encryption to the VPS

**Default MUST be: TLS 1.3 + mTLS bridge↔VPS, plus message body encryption at rest with a key the VPS cannot exfiltrate to LLM context.**

Specifically:
- Transport: bridge uses an mTLS WebSocket to a dedicated `imessage-relay` endpoint on the VPS. Cert pinned both directions. Bearer token rotates daily.
- At-rest on VPS: message bodies stored in Postgres column `body_ciphertext BYTEA`, encrypted with libsodium secretbox using a key stored in `<creds dir>/imessage_at_rest.key` (root:root 0400, same posture as other credentials per the Neo security model). LLM worker decrypts in memory only; ciphertext is what hits disk and what shows up in `pg_dump` backups.
- Plaintext is **never logged.** Bridge logs message_id + thread_id + length only. LLM trace logs scrub bodies.
- Retention: 30 days rolling for 1:1 message bodies, then hard-delete (DELETE, not soft-delete; followed by `VACUUM FULL` weekly). Metadata (who, when, length) retained 1 year for Neo's recall ("when did I last hear from Alex?").
- Backups of the encrypted column are fine; the key is **NOT** in the same backup target. Key lives on the VPS root volume, backups go to a separate object store.

This is more aggressive than Slack/email storage because the trust gradient is steeper — personal contacts did not agree to this.

---

## 7. Allowlist semantics

**Different from SMS.** SMS allowlist exists to prevent Neo from sending on the owner's behalf to wrong numbers. iMessage allowlist exists to prevent Neo from **reading** people who haven't been individually authorized.

Tiers:
- **Tier 0 — Excluded (default for everyone):** Neo sees nothing. Thread invisible.
- **Tier 1 — Metadata only:** Neo sees "you got a message from X at 2:14pm, length 47 chars." No body. Useful for "did Alex text me back?" without surfacing content. Body never leaves the Mac.
- **Tier 2 — Read-only:** Neo sees full body, can summarize, can include in inbox triage, **cannot reply.** Drafts only — drafts go to Slack DM for the owner to copy/send manually from their phone or Mac.
- **Tier 3 — Read + draft + send-with-OTP:** Neo can send a reply, but only after SMS OTP confirmation back to the owner's +12025550100. Mirrors the SMS channel's send-confirmation pattern.

**Default MUST be Tier 1** for any newly-added contact, requiring an explicit terminal-only flip (per the Neo security model: spawned Claudes can't touch flag files) to escalate to Tier 2 or 3.

**No contact should be at Tier 3 by default, including the owner sending to themselves** — Tier 3 is for high-volume work threads (e.g. an EA-style relationship with a specific PM) and should be a deliberate decision per-thread.

Currently: no allowlist exists in code. Whatever lands MUST default-deny (empty allowlist = nothing readable), matching the Slack `ALLOWED_USER_IDS` pattern.

---

## 8. Default mode: READ-ONLY

**Default MUST be: read-only, draft-mode, no autonomous send.**

- The first version of the iMessage channel ships at Tier 2 max for everyone. Tier 3 (autonomous send with OTP) is a feature flag that requires a separate code review and a written justification per-thread, kept in `<creds dir>/imessage_tier3_authorized.txt`.
- Rationale: a misfired email gets a "sorry, ignore that" reply. A misfired iMessage to a close contact damages a relationship in a way that's much harder to repair, because the medium implies the owner personally typed it.

---

## 9. Apple TOS and impersonation

**Risk summary:** the main points to check before enabling this channel.

- **Apple's terms:** check Apple's current terms before enabling this channel. Automated or bulk use may put the Apple account at risk of suspension.
- **Mitigation:** rate-limit outbound Neo-originated messages to ≤20/day, ≤3/minute. No message that reads like marketing automation. No bulk identical sends. Effectively, Neo's iMessage volume should stay at what the owner would send by hand.
- **Consent laws vary** by place. Disclose AI-drafted messages whenever Neo replies on the owner's behalf. Mitigation: signature line. See §10.
- **Sending impersonation:** Tier 3 sends messages that appear to come from the owner. This is a deception unless disclosed. Required disclosure pattern in §10.
- **Recommendation:** before enabling Tier 3 to anyone, add a one-time disclosure DM: "Hey, I sometimes use an AI assistant to help with text replies. It'll always be flagged with `[ai-draft]` when it's the assistant. — the owner." Logged in DB so we don't re-send it. This addresses the deception concern and tells the contact before any AI-drafted reply reaches them.

---

## 10. Family member privacy

This is the section that matters most.

**Default MUST be: family contacts are EXCLUDED (Tier 0) by default, even if the owner explicitly adds them later.**

Specifically: a hardcoded family list lives in `<creds dir>/imessage_family_excluded.txt` (terminal-edit only, per security model). Phone numbers / Apple IDs in this file are **forced to Tier 0** regardless of what the allowlist says. This is a fail-safe override.

Suggested entries (the owner confirms/edits from terminal):
- Close family

**To process family messages, the owner MUST do all three of:**
1. Remove the contact from the family-excluded file (terminal only)
2. Add to allowlist at Tier 1 or 2 (terminal only)
3. **Have an actual conversation with them** about Neo existing. The system has no way to enforce step 3, but this doc memorializes that step 3 is required, and that bypassing it is the owner's choice and the owner's responsibility.

**Rationale:** Family members may not expect this. None of them should learn about it from a forwarded summary or a draft reply that doesn't sound like the owner. The default protects them by making the question impossible to skip.

**Send-side rule for family:** even at Tier 3, family contacts CANNOT receive Neo-drafted sends. Hardcoded carve-out. The owner replies to family themselves, every time. Neo can suggest a draft to the owner's Slack DM, but cannot send to a family-list contact under any flag combination.

---

## 11. Audit and observability

- All Neo iMessage reads are logged: `(timestamp, thread_id, message_id, action=read|draft|send, tier)`. The owner can `grep` their own activity.
- Weekly Slack DM summary: "This week Neo read N threads from M contacts, drafted K replies, sent J replies." So the owner notices if it's reading more than expected.
- Hard kill switch: `<creds dir>/imessage_disabled` — if this file exists, bridge halts and stops streaming from chat.db within 5 seconds. Equivalent of pulling the plug.

---

## 12. Summary of "MUST be" defaults vs "currently are"

| # | Concern | MUST be (target) | Currently (no code yet) |
|---|---------|------------------|-------------------------|
| 1 | Bridge | BlueBubbles on Mac, mTLS to VPS | none |
| 2 | Group chats | filtered at bridge, never leave Mac | n/a |
| 3 | Read receipts | never sent | n/a |
| 4 | Typing indicators | never sent | n/a |
| 5 | Re-encryption | mTLS in transit, libsodium at rest, key off-backup | n/a |
| 6 | Default tier | Tier 1 (metadata only) | n/a |
| 7 | Default mode | read-only, draft-only | n/a |
| 8 | Family list | hardcoded Tier 0 override file | n/a |
| 9 | Tier 3 to family | hard-blocked even with flag | n/a |
| 10 | Disclosure | one-time `[ai-draft]` notification before any Tier 3 | n/a |
| 11 | Retention | bodies 30d encrypted, metadata 1yr | n/a |
| 12 | Kill switch | flag file, 5s halt | n/a |

---

## 13. Recommendation

**Don't ship iMessage yet.** SMS (10DLC, A2P registered) carries 80% of the value with 20% of the privacy surface, because every SMS sender has explicitly chosen SMS as a channel that's known to be processed by carriers and routinely by automation. iMessage senders made an Apple-shaped trust decision that this bridge fundamentally violates.

If the owner does want iMessage:
1. Land §10 (family exclusion) and §2 (group filter) **first**, before any read path goes live
2. Run for 30 days at Tier 1 (metadata only, default) to validate filters and audit logs
3. Have the conversation with family before escalating any contact to Tier 2
4. Tier 3 only after written sign-off the owner keeps in their own notes