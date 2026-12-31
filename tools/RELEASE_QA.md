<!--
RELEASE_QA.md — the living pre-deploy checklist.

WHAT THIS FILE IS
=================
A registry of every user-visible scenario that must pass before code
ships. Each row points at a pytest fixture that exercises the scenario
end-to-end (mocking only leaf network deps). `tools/release_qa.py`
parses the rows below, runs each fixture via pytest, and prints a
green/red roll-up.

WHY IT EXISTS
=============
A voice timeout budget once shipped with NO test that exercised a real
"pull all docs on X" workload, and it was then retuned several times purely
on agent-author judgement. This checklist closes the gap so the next
timeout-budget mistake fails red at PR time instead of in production on a
real call.

HOW TO ADD A SCENARIO
=====================
1. Write a pytest fixture in the relevant component (voice ->
   neo/channels/voice/tests/, everything else -> neo/tests/) that
   exercises the user-visible behavior end-to-end with leaf network deps
   mocked.
2. Add a row to the matching section table below. The `fixture` column
   is `<component>::<test path>::<test name>` where component is
   `voice` (paths relative to neo/channels/voice/) or `neo` (paths
   relative to neo/).
3. Push. `tools/release_qa.py` will pick the new row up automatically.

WHAT BELONGS HERE
=================
Only USER-VISIBLE scenarios. "Neo answers a doc-pull in under the
budget" is in scope. "Storage.update_task sets last_active_at" is NOT —
that's a unit test, stays in the per-component pytest gate.

STATUS COLUMN
=============
- `required` -> blocks the gate when red.
- `skip`     -> the runner does NOT execute this row, but it appears in
                the summary as a documented gap. Use this when the row
                describes a scenario that will be covered by a future
                test (cite the ticket slug in the fixture column comment).

OVERRIDES
=========
- Emergency bypass: `PREFLIGHT_BYPASS=1` env var (the same flag
  preflight_smoke.sh honors) makes the runner exit 0 even with red
  rows, AFTER appending one line per red row to
  `tools/.release_qa_bypasses.log`. The NEXT release-qa run surfaces
  unresolved bypasses as a yellow warning section.
- The runner can be pointed at a single section via
  `RELEASE_QA_SECTION="Voice scenarios"` for partial probes.

WHAT THE RUNNER DOES
====================
- Reads this file.
- Parses every `| <scenario> | <expected> | <fixture> | <status> |` row
  in every `##` section.
- For each `required` row, invokes pytest with the named fixture.
- Prints a per-section + overall green/red summary.
- Exits non-zero if any required row is red.
- When `NEO_QA_CHANNEL` and `SLACK_BOT_TOKEN` are set, posts the
  summary to that channel for the audit trail.

THE GAP MATRIX THIS FILE CLOSES
===============================
| Layer                          | Have | Gap                                          |
|--------------------------------|:----:|----------------------------------------------|
| Unit tests (pytest)            | yes  | -                                            |
| Component integration tests    | yes  | most paths                                   |
| Wiring audit                   | yes  | voice-side coverage                          |
| preflight_smoke.sh (pre-push)  | yes  | env / venv / smoke probes only               |
| postdeploy_smoke.sh            | yes  | basic health only                            |
| Long-task scenario tests       | NOW  | "deep document review" / "pull all docs" e2e |
| Timeout-resilience tests       | NOW  | behavior when bg_task > budget               |
| Voice user-journey e2e         | NOW  | doc-search workloads + call-drop callbacks   |
| Release checklist              | NOW  | THIS FILE                                    |
| Ship gate that blocks deploys  | NOW  | release-qa CI job + branch protection        |
-->

# Release QA Checklist

The pre-deploy gate. Every `required` row must be green before shipping
to production. `tools/release_qa.py` runs this file.

## Voice scenarios

| Scenario | Expected behavior | Fixture | Status |
|---|---|---|---|
| Unverified caller refused | Every refusal from the web app is a spoken <Say> + <Hangup/>, no stream | voice::tests/test_pstn_unified.py::test_refusals_say_and_hang_up | required |
| Verified caller streams | TwiML opens the stream with only the ws token; the turn token never reaches Twilio | voice::tests/test_pstn_unified.py::test_verified_streams_without_leaking_turn_token | required |
| Media stream auth | the per-call ws token is bound to its CallSid | voice::tests/test_auth.py::test_l4_verify_with_call_sid_binding | required |

## Slack DM scenarios

| Scenario | Expected behavior | Fixture | Status |
|---|---|---|---|
| Single-turn smoke (share flow) | DM share path returns reply + tool call | neo::tests/test_integration_smoke.py::test_run_smoke_passes_on_clean_share_flow | required |
| Multi-turn thread | thread_ts inheritance returns most recent thread for user | neo::tests/test_thread_inheritance.py::test_returns_most_recent_thread_for_user | required |
| Recall summary on new thread | recall_summary_post records pending + chain rows | neo::tests/test_recall_summary.py::test_recall_summary_post_records_both_pending_and_chain_rows | required |
| Task-number minting | get_or_create_task mints a global number on first hit | neo::tests/test_task_kind_column.py | skip |
| Full-review on summary | :mag: reaction set includes mag emoji | neo::tests/test_recall_summary.py::test_full_review_reactions_include_mag_emoji | required |
| Send-to-Neo shortcut | Shortcut forwards a thread for review | neo::tests/test_send_to_neo_shortcut.py | skip |

## Triage

| Scenario | Expected behavior | Fixture | Status |
|---|---|---|---|
| Hourly wiring intact | triage.main reaches _run_and_post_meeting_followups, the meeting app's scan, calendar fetch, run_claude | neo::tests/test_wiring.py::test_every_wiring_row_resolves | required |
| Weekdays-only schedule | Triage skips Saturday/Sunday | neo::tests/test_triage_readai_followups.py::test_triage_respects_weekdays_only | required |
| Meeting follow-ups surfaced | Triage pulls only net-new meetings since cursor | neo::tests/test_triage_readai_followups.py::test_triage_pulls_only_net_new_meetings | required |
| Calendar-gap detection | Calendar gap heuristic surfaces actionable meetings | neo::tests/test_triage_readai_followups.py::test_triage_calendar_gap_detection | required |
| Drafts not auto-sent | Triage prompt has "never surrender" / draft-only rule | neo::tests/test_triage_prompt.py::test_slack_prompt_has_never_surrender_rule | required |
| Triage CC a teammate | Triage CCs a teammate on ops/scheduling drafts | neo::tests/test_triage_readai_followups.py::test_triage_cc_ops_contact_when_applicable | required |

## Integrations

| Scenario | Expected behavior | Fixture | Status |
|---|---|---|---|
| Web app /integrations dashboard renders | Integrations route lists all connectors | neo::tests/test_web_integrations_route.py::test_integrations_lists_all_known | required |
| Token freshness reflected | Connected status shown when token is fresh | neo::tests/test_web_integrations_route.py::test_integrations_status_connected_when_token_fresh | required |
| Token expiry reflected | Expired status shown when past expiry | neo::tests/test_web_integrations_route.py::test_integrations_status_expired_when_token_past_expiry | required |
| Token refresh writes new token | Refresh path persists rotated token | neo::tests/test_web_integrations_route.py::test_integrations_refresh_writes_new_token | required |
| ClickUp auth uses Bearer prefix | OAuth token gets Bearer prefix on outbound | neo::tests/test_clickup_wrapper.py::test_oauth_token_gets_bearer_prefix | required |
| ClickUp 401 raises auth error | 401 response surfaces as ClickUp auth error | neo::tests/test_clickup_wrapper.py::test_401_response_raises_clickup_auth_error | required |
| Web app integrations CSRF | POST without CSRF rejected | neo::tests/test_web_integrations_route.py::test_integrations_post_rejects_missing_csrf | required |

## Cross-surface

| Scenario | Expected behavior | Fixture | Status |
|---|---|---|---|
| Topic-router thread re-use | High-confidence match routes to existing thread | neo::tests/test_topic_router.py::test_high_confidence_routes_to_existing | required |
| Topic-router new-thread override | Explicit new-thread phrase overrides router | neo::tests/test_topic_router.py::test_explicit_new_thread_override_skips_router | required |

## Security

| Scenario | Expected behavior | Fixture | Status |
|---|---|---|---|
| Non-allowlist Slack user silently denied | Stranger DM produces no outbound call | neo::tests/test_silent_deny.py::test_silent_deny_makes_no_outbound_call | required |
| App-mention from outsider silent | @-mention from stranger also silent | neo::tests/test_silent_deny.py::test_app_mention_from_outsider_also_silent | required |
| Twilio request signature required | Invalid signature rejected | voice::tests/test_auth.py::test_l2_invalid_signature | required |
| OAuth token env strip | Spawned Claude subprocess does not inherit OAuth env vars | neo::tests/test_oauth_token_env_strip.py::test_default_env_strips_oauth_token | required |
| Web app session auth required | /integrations dashboard requires session auth | neo::tests/test_web_integrations_route.py::test_integrations_requires_session_auth | required |

## Publisher signing key (Neo releases)

Runbook for the ed25519 key that signs Neo release artifacts and channel
pointers. Applies only to an instance with `publisher_enabled` on; every action
below is super-admin-only in Settings > Releases > Signing key. The code is
`neo/release/keystore.py`; the tests are
`neo/web/tests/test_neo_signing_key.py` and `neo/web/tests/test_neo_releases_api.py`
(vulcan suite, so they are not rows in the tables above).

Where the key lives. Generate makes the key in-process and stores the PKCS8 PEM
in the vault as an org-owned note (owner `org:neo-publisher`, label
`neo-publisher-signing-key`, or `$NEO_SIGNING_KEY_LABEL`). A member's personal
note with the same label is ignored. The private key is never shown, never
returned by a route, and never written to disk outside the vault: release jobs
run `tools/neo_release.py --key vault:<label>`, which reads it into memory. CI
signs with `--key /path/to/key.pem` (mode 0600) instead. Public keys, with
status active / next / retired, are in `$NEO_DATA/publisher-keyring.json`.
Every key event (generate, rotation start/finish/cancel, backup download) is
appended to `$NEO_DATA/publisher-audit.jsonl` with who did it and the
fingerprint.

Before the first beta:

1. Generate the key, then click "Download public key" and install it on every instance as `$NEO_ETC/publisher.pub` (the config dir install.sh chose; `install.sh --pubkey` pins it).
2. Download an encrypted backup. Type a passphrase of at least 12 characters; the PEM is encrypted with scrypt (n=2^17, r=8, p=1) and AES-256-GCM, and the file is served once with `Cache-Control: no-store`. A second copy needs "make another copy" ticked, and the audit log records each one.
3. Store the backup file and its passphrase in different places.
4. Prove the backup restores: `NEO_BACKUP_PASSPHRASE=... python3 tools/neo_release.py decrypt-backup <file> --out /secure/path/publisher.key`. This writes a new 0600 PEM and refuses to overwrite, and the fingerprint it prints must match the one in Settings. Delete the restored file unless it is the CI key.

Rotating the key. **Not possible in this release:** an installed server trusts only the key in its own `$NEO_ETC/publisher.pub`; nothing reads the announced `publisher_keys` yet. Finishing would make every server refuse every later update, so Neo refuses step 5 (`INSTALLS_TAKE_THE_NEXT_KEY` in `neo/release/keystore.py`). The spare key of the desktop app does not help servers. Until this works, guard the current key and its backup. The steps as designed:

1. Start rotation. This makes a NEXT key in the vault (`<label>.next`). The current key keeps signing.
2. While both exist, every pointer published (cut beta / publish stable) carries `publisher_keys`: the signing key first, then the next key, all inside the body the trusted key signs. Instances are meant to learn the new key from there; none does yet.
3. Back up the next key (choose "next key" in the backup row). Distribute its public key ("Download public key" on the Next row) to any instance that pins `$NEO_ETC/publisher.pub` by hand.
4. Publish at least one release during the overlap, then wait until the fleet has checked in on it. Settings > Fleet shows the last check-in.
5. Finish rotation. The old private key is deleted from the vault, the next key becomes active under the main label, and the old public key stays in the keyring as retired. For 30 days, pointers keep announcing it with status "retired" so artifacts it signed still verify.
6. Cancel rotation (before finishing) deletes the next key and changes nothing else.
7. Crash safety: Finish deletes the old entry before it relabels the next one. If it is interrupted, run Finish again and it completes.

Release-day checks:

1. Settings > Releases shows gates ready, with the signing key present.
2. The fingerprint in Settings matches `publisher_key` in the pointer that was just published (`v1/channels/beta.json`).
3. `python3 tools/neo_release.py verify-channel <feed>/v1/channels/beta.json --pubkey <downloaded .pub>` returns ok.
4. No file under `$NEO_DATA` contains `PRIVATE KEY` (`grep -rl "PRIVATE KEY" $NEO_DATA` prints nothing).
