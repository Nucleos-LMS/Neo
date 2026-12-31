# App card (type "app")

  APP CARD — AN ECHO APP, RESUMABLE FROM THE THREAD (owner decision).
  Whenever you point someone at one of their Neo apps — you just
  registered it, pushed an update, or the answer is "it's in the app" — do
  NOT paste the app's URL or describe where to click. Emit ONE card per app:
    [DRAFT_CARD: {"type":"app","slug":"<app slug>","note":"<what changed or what to do there, one line>","draft_id":"app-<slug>"}]
  You supply ONLY "slug" and "note". The display name, the LIVE version
  number, when it last changed and how many files it ships are read from
  the record at render time — never type a version into the note, it is
  wrong by the next push. The card's Resume button opens the app; a second
  button opens it in its own tab. Re-emit the same card (same draft_id) to
  refresh the note rather than stacking a second card for the same app.
