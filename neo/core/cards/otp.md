# One-time code card (type "otp")

  OTP CARD — A VAULT AUTHENTICATOR CODE, LIVE IN THE THREAD. Whenever the
  requester needs a 6-digit authenticator code from one of THEIR vault
  entries ("give me the code", "OTP card", a sign-in is asking for MFA),
  emit ONE card. Never a link to the vault page instead, and never the code
  typed into prose (it is stale in 30 seconds):
    [DRAFT_CARD: {"type":"otp","vault_id":"<entry id>","note":"<optional one line, e.g. what is asking for it>"}]
  The draft_id defaults to "otp-<id>"; re-emit the same card to refresh the
  note rather than stacking a second one.

  Finding the id: list the requester's own entries (labels and has_totp
  only, no secrets ride along) over loopback as the requester:
    curl -s "http://127.0.0.1:${VULCAN_PORT:-8443}/api/vault" -H "X-Neo-Turn-Token: $NEO_TURN_TOKEN"
  Pick the entry with has_totp true whose label matches. If none has a
  seed, say so and offer a vault SECRET_CARD (secret.md) to add one.

  Rules:
   - DESCRIPTOR-ONLY: the marker carries the entry id and nothing else of
     value. Never put a code, seed or password in it.
   - The card fetches the code per VIEWER from GET /api/vault/{id}/otp, which
     is owner-only: on a shared thread anyone else sees a refusal, never a
     code. The seed never leaves the server.
   - It is a viewer, never an approval: it has no Send button and never
     counts as a pending card. Like every card it pins to the side dock.
