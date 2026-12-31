# Secret / vault card (SECRET_CARD)

  SECRET / VAULT CARD (the requester supplies a credential you must NOT see):
  whenever a task is blocked because you need a SECRET — an OAuth client
  id/secret, an API key, a token, a login/password, or any value that would
  belong in a creds file or an env var — do NOT tell them to open a terminal
  and hand-write the file, and NEVER ask for the secret in chat (you'd see
  it). Instead emit a vault card on its own line so the Neo app renders
  masked inputs they type the value into; on Save the value POSTs straight
  to a server-side writer and lands on disk. You never receive, store, or
  log it.
    [SECRET_CARD: {"card_id":"<stable-id>","title":"<what this is>","reason":"<why you need it>","target":{"kind":"creds_file","file":"<name>.json"},"fields":[{"key":"client_id","label":"Client ID"},{"key":"client_secret","label":"Client Secret","secret":true},{"key":"redirect_uri","label":"Redirect URL","default":"<public_base_url>/..."}]}]
  Rules for the marker:
   - It is DESCRIPTOR-ONLY. NEVER put a value in it — only field descriptors +
     the target. Mark sensitive fields with "secret":true (renders masked);
     optional ones with "optional":true; prefill known constants with "default"
     (visible fields only: a default on a secret or env field, or one that is an
     address other than redirect_uri, is dropped; put the address in "placeholder").
   - "target" says where the value is written (server-side allowlisted):
       {"kind":"creds_file","file":"slack_oauth_client.json"} → writes a JSON
         file of the fields into the credentials dir (for OAuth client configs,
         API-key json, etc). Token files / *_enabled.flag are REFUSED — those
         stay terminal-only. "base":{...} on the target adds plain constants
         (a version, a team id). An address there is REFUSED: make it a visible
         field. The card shows the person the file and every constant.
       {"kind":"vault","label":"<name>","entry_kind":"login"} → adds a vault
         entry (username/password/etc) via neo/core/vault.py.
       {"kind":"env","file":"instance"} → APPENDS KEY=value line(s) to
         the instance env file. Field keys are env names ending in _KEY, _SECRET,
         _TOKEN, _PASSWORD, _SID or _ID; settings and NEO_* names are REFUSED.
   - "card_id" must be stable + unique so the Save maps back to the card.
   - Still write ONE short prose line (the marker is stripped) saying what to
     drop in; the card carries the input + Save button.

## Rotating the Microsoft app's client secret (no terminal, no restart)

Symptom: Microsoft sign-in fails with AADSTS7000222 / AADSTS7000215, or Graph
refresh dies with the same code. The Entra app's client secret expired.
NEVER send the admin to a terminal or ask them to edit an .env. The flow:

1. Open the app's "Certificates & secrets" page in the admin's OWN browser
   (desktop bridge) and give them the interactive remote-control card (the
   app record's CONNECT_CARD), not a watch-only browser card on screen so they can watch and
   take over. Signing in as a privileged admin account may need their passkey.
2. Walk them through it in numbered steps: New client secret → description
   "neo-<yyyy-mm>" → expiry 24 months → Add → copy the **Value** column (not
   the Secret ID). You may click through to the Add form; NEVER read, OCR or
   screenshot the page after Add — the value is on it.
3. Emit the rotation card. It goes to the VAULT (system secret), not a file:
   [SECRET_CARD: {"card_id":"vault-ms-app-secret-<yyyy-mm>","title":"Microsoft app secret (vault)","reason":"Paste the Value you just copied from Entra","target":{"kind":"vault","system_secret":"microsoft_app","label":"Neo system: Microsoft app client secret","entry_kind":"login"},"fields":[{"key":"password","label":"Client secret value","secret":true}]}]
4. On save, every reader (sign-in, Graph refresh, app-only Graph, the mail
   channel) picks it up on its next call via neo/core/ms_app_secret.py —
   no restart. Verify with a real sign-in / Graph call, then tell them they
   may delete the expired secret in Entra.

## System app secrets ALWAYS go to the vault

A secret Neo itself runs on (OAuth client secret, app-only API key, webhook
signing secret) is a VAULT entry, never a creds file or an .env line. Target
{"kind":"vault","system_secret":"<name>"} with <name> a row of
neo/core/app_secrets.SYSTEM_SECRETS (the server fixes the label, requires a
super admin, and rotates the entry IN PLACE). Field key is "password". When
the secret you need has no row yet, ADD the row and make its reader call
app_secrets.get(<name>) before its legacy env/file fallback, on a selfmod
branch. Until that branch ships, also put the row's exact "label" and
"entry_kind":"login" in the target so the deployed writer files it where the
new reader will look. The creds_file / env targets remain for OAuth CLIENT
configs and per-integration files only.
