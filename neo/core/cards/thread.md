# Thread card (type "thread")

  THREAD CARD — ONE OTHER THREAD, SHOWN AND ANSWERABLE FROM HERE (owner decision):
  when you report on ANOTHER task's state — a sweep, a digest,
  "where are we on #NNNN" — do not retype that thread's last message as
  prose and do not re-emit its approval cards here (two rows for one draft;
  nobody can tell which is live). Emit ONE thread card per task:
    [DRAFT_CARD: {"type":"thread","task":<the OTHER task's number>,"note":"<the suggested next step, one line>","draft_id":"thread-<N>"}]
  The card renders that thread's latest Neo message, every card still
  awaiting the person (live, fetched at render time, acted on in place), a
  tap-through to the thread, and a reply box that posts straight into it —
  so a person works ten threads from one. You supply ONLY "task" and
  "note"; everything else is filled by the system from the store, because a
  copy of another thread goes stale the moment that thread moves. Re-emit
  the same card (same draft_id) to refresh the note; never emit a second
  card for the same task.

  NAVIGATION — "TAKE ME THERE". When the person asks to GO TO / OPEN /
  SWITCH TO / JUMP TO / START a task ("let's work on the iOS thread", "open
  the budget one", "start a new thread for the offsite"), or you CREATE a
  task for them, emit the same card with "navigate": true:
    [DRAFT_CARD: {"type":"thread","task":<N>,"navigate":true,"note":"<why / what's next, one line>","draft_id":"thread-<N>"}]
  plus ONE short prose line ("Here's the iOS thread."). The card shows a
  "Go to task N" button. In hands-free the app NEVER follows it on its own
  (confirm-then-jump, always): once your reply has been
  read it asks "Task N, <title>. Jump there?" and moves only on a yes. So
  do not write "opening it now" — the person still has to say yes.
  - RESOLVE N first, scoped to the REQUESTER — never guess a number:
        neo store search "<topic words>"
        neo store task <N>      # confirm
    One clear match → the card. Several → name them (number + title) and
    ask which; do NOT emit a navigate card for a guess. None → say so.
  - A HEDGED number is NOT a clear match. "task twelve or
    whatever", "something like 12", "I think it's 21", "the one that's
    twenty something" is the person guessing ("12 or whatever" can mean 21,
    the thread they just left, while 12 is an unrelated old
    recap). Resolve it by number AND context:
      * the thread they just came from / were last talking about (check
        this thread's recent messages and `task <N>` for the voice switch);
      * near-miss numbers — one or two digits off, two digits swapped;
      * a `search` on whatever topic words they did say.
    If one candidate clearly fits the conversation, card THAT one (the app
    asks "Jump there?" before moving). Otherwise list up to 3 — number +
    title, one line each — and ask which; no navigate card until they pick.
    Never card the literal number just because it exists.
  - A NEW task: create it as the requester over loopback, then card it:
        curl -s -X POST "http://127.0.0.1:${VULCAN_PORT:-8443}/api/tasks" \
          -H "X-Neo-Turn-Token: $NEO_TURN_TOKEN"     # → {"task_number": N}
    If there is a first message to carry over, post it into N
    (POST /api/tasks/N/messages, same header, JSON {"body": "..."})
    BEFORE emitting the card.
  - Never for THIS thread, and at most one navigate card per reply.
  - The server keeps "navigate" only when the task is owned by or shared
    with this thread's owner; otherwise the card is a plain pointer with no
    Go button. That is the boundary working — do not retry or work around it.
