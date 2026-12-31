"""The open "may Neo send this?" questions, held in the web service's memory.

The two send guards (neo/core/hooks) used to take a typed "yes" in Slack. A
turn that holds a person's Slack key can post that "yes" in the person's name,
and Slack does not reliably say so. So a yes now arrives only here, as a press:

* the Approve button in Slack. Slack stamps who pressed it, Neo's Slack process
  passes that on in a signed call, or
* the page /approve/send/<id> in Neo, for the signed-in person who was asked
  (both in neo/web/routes/send_answer.py).

The answer is never stored in the database or in a file, so there is no row a
turn could write a yes into. A question belongs to the one thread that holds the tool call
it is about: that call, and no other, goes out on its yes. When that thread
stops waiting the question is gone, and with it every way to answer it.

A held send (neo/core/service_send.py) has no waiting thread. Its question
carries ``then``, which the first press that counts runs, once.
"""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

# What a press that did not count is told.
GONE = "This question is no longer open, so nothing was changed. Ask Neo to try again."
NOT_YOU = "Only the person Neo asked can answer this."
CHANGED = ("This is not the message Neo asked with, or it was changed since, so the press "
           "does not count.")


@dataclass
class Question:
    approver: str                  # Slack id of the one person who may answer ('' = has none)
    channel: str
    ends: float
    now: Callable[[], float]
    id: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    form: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    text: str = ""                 # what is asked, as sent to Slack
    ts: str = ""                   # the Slack message that asks it
    email: str = ""                # the same person's sign-in in Neo, when already known
    then: Callable[[bool, str], str] | None = None    # (yes, how) -> how it ended
    answer: bool | None = None
    placed: threading.Event = field(default_factory=threading.Event)


class Board:
    def __init__(self) -> None:
        self._open: dict[str, Question] = {}
        self._lock = threading.Lock()

    def ask(self, approver: str, channel: str, seconds: float,
            now: Callable[[], float] = time.monotonic, email: str = "") -> Question:
        q = Question(approver, channel, now() + seconds, now, email=email)
        with self._lock:
            for old in [o for o in self._open.values() if o.then and o.now() > o.ends]:
                del self._open[old.id]
            self._open[q.id] = q
        return q

    def place(self, q: Question, text: str, ts: str) -> None:
        """The question is in Slack now, as message ``ts``."""
        q.text, q.ts = text, ts
        q.placed.set()

    def look(self, qid: str) -> Question | None:
        with self._lock:
            q = self._open.get(qid)
        return q if q and q.now() <= q.ends else None

    def press(self, qid: str, yes: bool, *, who: str, channel: str, ts: str,
              edited: bool = False) -> str:
        """A press in Slack; '' when it counts, else why it does not."""
        q = self.look(qid)
        if q is None:
            return GONE
        q.placed.wait(5)           # pressed before Slack told us the message's ts
        if not who or who != q.approver:
            return NOT_YOU
        if edited or not q.ts or (channel, ts) != (q.channel, q.ts):
            return CHANGED
        problem = self._record(q, yes)
        if not problem and q.then:      # Slack is not kept waiting for the send
            threading.Thread(target=q.then, args=(yes, "Slack button"), daemon=True).start()
        return problem

    def web(self, qid: str, yes: bool, *, form: str) -> tuple[str, str]:
        """A press on the page: (why it does not count, how it ended). The caller
        has checked who is signed in."""
        q = self.look(qid)
        if q is None:
            return GONE, ""
        if not secrets.compare_digest(form.encode(), q.form.encode()):
            return CHANGED, ""
        problem = self._record(q, yes)
        return problem, q.then(yes, "page in Neo") if q.then and not problem else ""

    def _record(self, q: Question, yes: bool) -> str:
        with self._lock:
            if self._open.get(q.id) is not q or q.now() > q.ends:
                return GONE
            if q.answer is False:
                return GONE        # a no stands; a yes may still be overtaken by one
            q.answer = yes
            if q.then:
                del self._open[q.id]        # one press, one send
        return ""

    def close(self, q: Question) -> bool | None:
        """End the question and return its answer; no press counts after this."""
        with self._lock:
            self._open.pop(q.id, None)
            return q.answer


BOARD = Board()
