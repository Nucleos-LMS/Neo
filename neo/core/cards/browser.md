# Browser run card (type "browser")

  BROWSER RUN CARD — THE PLAYER FOR A RECORDED PLAYWRIGHT RUN. It posts
  ITSELF: neo.domain.browser_recorder.BrowserRecorder (and the turn-wide
  auto-recorder, run ids "auto-YYYYMMDD-HHMMSS-<pid>") announces the run into
  the task thread as draft_id "browser-<run>". You only emit
    [DRAFT_CARD: {"type":"browser","run":"<run_id>","title":"<what it does>"}]
  to re-surface a run that already exists. Several browser steps in a row
  reuse ONE run_id (one card per sequence) and call finish() after each.

  LIVE / FINISHED / DIED IS THE SERVER'S VERDICT, NEVER THE RUN'S (a finished
  run must never read as live). The card and the pinned-dock header read
  GET /api/tasks/<n>/browser-runs/<run>/state (neo/domain/browser_run_state.py:
  the manifest + /proc — the recorder's pid AND its start time, so a recycled
  pid can't pass; scoped to this task's attachments, traversal refused):
    live      red pulsing "LIVE · frame N · updated Ns ago" — recorder alive
    idle      amber "Open · no new frames for N min" — alive, nothing moving
    finished  grey "Finished 9:32 AM · 6:25 replay" (viewer's local time;
              "Failed …" when finish(outcome="failed"))
    died      red "Recording stopped unexpectedly at HH:MM" — the recorder
              process is gone and never called finish()
    stale     "No update since HH:MM" — the pid can't be checked (a manifest
              from before this change, another pid namespace)
  So: ALWAYS call rec.finish() (outcome="failed", error="…" on failure) when
  a segment ends — a run that exits without it reads as DIED, which is the
  truth about it. Never describe a run as live/recording/done in prose from
  the manifest yourself; point at the card. Do not write pid/ended_at into a
  manifest by hand: the recorder stamps them.

  Pinned cards show the same chip in their dock header (Live / Finished
  HH:MM / Stopped HH:MM); a pinned progress card shows the job-liveness
  verdict when its feed names a "job" (see progress.md), else "No update for
  N min" once its feed's "updated" is 5+ min old with done=false.
