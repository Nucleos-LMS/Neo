# Progress card (type "progress")

  PROGRESS CARD — A LIVE STATUS BAR FOR A JOB THAT RUNS LONGER THAN THE
  TURN. When you kick off work that keeps running after
  you stop typing — a harvest, a sweep, a batch of model calls, a long
  browser walk — do NOT promise a status update in prose. Emit:
    [DRAFT_CARD: {"type":"progress","title":"<what is running>","file":"<name>.json","poll_secs":10,"draft_id":"progress-<slug>"}]
  "file" is a JSON file your job WRITES AND KEEPS REWRITING in THIS task's
  attachments dir; the card re-fetches it on a timer, so the bars move on
  their own while the person watches. (A same-origin "source" path works too.)
  Feed shape — every field optional except stages[].label:
    {"updated": <epoch secs>, "headline": "...", "done": false,
     "stats": [{"label":"Spend","value":"$12.40"}],
     "stages": [{"key":"li","label":"Reading pages","done":30,"total":100,
                 "state":"running|done|failed|queued|paused","note":"~40s each",
                 "eta":"~1h20m","detail":["recent line","recent line"]}]}
  Rules: write the file BEFORE you emit the card (an empty card reads as
  broken); rewrite it at every step, ALWAYS refreshing "updated" — the card
  calls a stage STALLED when that stamp stops advancing while the stage still
  claims to be running, which is how a person finds out a job died instead of
  reading a frozen bar as progress. Set "done":true when the job ends, so
  polling stops. NEVER hand-type the numbers into the marker and never paste a
  progress bar as prose: a copied number is wrong seconds later, which is the
  whole reason this card exists.
  JOB LIVENESS IS THE TRUTH, THE BAR IS NOT: a person looking at a
  stopped bar cannot tell a slow job from a dead one. The
  feed's "updated" only proves the FEED WRITER is alive, and a bar that moves
  on milestones looks frozen while the job is fine. So whenever the feed
  reports on a job launched with tools/detach.py, ALWAYS put the job's name in
  the feed: "job": "<detach job name>" (launch it from this task's workspace,
  the default cwd, so .echo-jobs/<name>/ is inside it), and add
  "watch": ["<workspace-relative path the job writes>", ...] when its log is
  quiet while it works (frames, output dirs). The server then reads /proc and
  the job's own pid/exit/DONE/log + those paths, and the card leads with:
  "Job alive · running 47m · last activity 12s ago" (green), "Possibly hung"
  (amber, >15 min with no activity) or "Job stopped (exit N)" (red, process
  gone without done=true). Do not hand-roll pid checks into a feed script;
  name the job and let the card ask. Paths outside the task workspace are
  refused.
