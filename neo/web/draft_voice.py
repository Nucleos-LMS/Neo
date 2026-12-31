"""Rewrite a draft card's body for the person who is actually going to send it.

In a shared thread one draft card is seen by several people, and whoever taps
Send is who it goes out as (``neo.domain.draft_send.send_draft``). So a card Neo
composed for Alex, sent by Sam, arrives from Sam -- and the body has
to be Sam's, not Alex's with Sam's name at the bottom.

WHY THIS IS NOT A SIGNATURE SWAP. A body written for one person routinely
makes first-person claims only that person can make:

    "I spoke with Jordan last week and they're on board. I'll get the SOW over
     by Friday."

Re-signed mechanically for Sam, that is Sam telling a customer they
spoke with Jordan. A false first-person claim, in outbound mail, one tap from
leaving the building -- the same class of failure as the no-unverified-claims
rule and worse, because nobody typed it. The rewrite's whole job is to move
those claims back to the person they belong to, by name:

    "Alex spoke with Jordan last week and they're on board. Alex will get the
     SOW over by Friday."

Facts survive; the speaker changes; nobody claims anyone else's actions.

The owner picked this over a mechanical swap and over a blanket "Alex asked me to
pass this along" relay ("2 is the best step").

Failure returns None, always. The caller then keeps the original body and
labels the button "Send as written" rather than quietly sending text whose
first-person claims now belong to the wrong person.
"""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.core import intelligence  # noqa: E402
from neo.core.shared_prompts import PRONOUN_RULE  # noqa: E402

log = logging.getLogger("neo.web.draft_voice")

# A draft body that exceeds this is not a draft card, it is a document; the
# rewrite would cost more than the send is worth and the model would compress
# it. Left alone (None) rather than mangled.
_MAX_CHARS = 8000

_SYSTEM = (
    "You rewrite a draft message so that it is sent by a DIFFERENT person "
    "than the one it was written for. The message has not been sent. You are "
    "changing who is speaking, nothing else.\n\n"
    "RULES, in order of importance:\n\n"
    "1. NEVER let the new sender claim something the original author did, "
    "knew, decided, or promised. Attribute it to the original author BY NAME, "
    "in the third person. \"I spoke with Jordan last week\" written for Alex and "
    "sent by Sam becomes \"Alex spoke with Jordan last week\". \"I'll send "
    "the SOW Friday\" becomes \"Alex will send the SOW Friday\". This rule is "
    "the entire point of the task: inventing a first-person claim for the new "
    "sender is the one unacceptable outcome.\n"
    "2. Keep every fact, name, number, date, link and commitment exactly as "
    "written. Do not add information. Do not add a claim, an apology, a "
    "pleasantry or an offer that was not in the original. Do not remove a "
    "point.\n"
    "3. Things that are simply true of whoever sends the message (a greeting, "
    "'thanks for sending this over', 'let me know if that works') stay in the "
    "first person and belong to the new sender.\n"
    "4. Keep the register, the length and the structure of the original. "
    "Short stays short. Do not make it more formal or more corporate.\n"
    "5. Formatting: plain text. A blank line between every block, including "
    "before the sign-off and between the closer and the name. Links stay "
    "markdown. NEVER use an em dash or an en dash; use a comma, a period, or "
    "a spaced hyphen.\n"
    "6. Sign off as the new sender. If the original had no sign-off, do not "
    "add one.\n"
    # Rule 1 turns "I" into a NAME; the next sentence must not
    # turn that name into a guessed he/she.
    "7. " + PRONOUN_RULE + "\n\n"
    "Output ONLY the rewritten message body. No preamble, no explanation, no "
    "quotation marks around it, no subject line."
)

_DASHES = re.compile(r"\s*[—–]\s*")


def _name_of(email: str, display: str | None = None) -> str:
    """A human name for the prompt. The model needs something to attribute
    claims to; an email address reads badly inside a sentence."""
    if display and display.strip():
        return display.strip()
    local = (email or "").split("@", 1)[0]
    parts = [p for p in re.split(r"[._\-]+", local) if p]
    return " ".join(p.capitalize() for p in parts) or (email or "someone")


def revoice(
    body: str,
    *,
    authored_for: str,
    sending_as: str,
    authored_for_name: str | None = None,
    sending_as_name: str | None = None,
    kind: str = "email",
    subject: str | None = None,
    timeout: float = 25.0,
    store=None,
) -> str | None:
    """``body`` rewritten to be sent by ``sending_as``. None on any failure.

    None is the single failure signal (no key, no SDK, network, a refusal, an
    answer that doesn't look like a body) -- every caller has to handle it
    anyway, so none of them are raised.
    """
    body = (body or "").strip()
    a_mail = (authored_for or "").strip().lower()
    b_mail = (sending_as or "").strip().lower()
    if not body or not a_mail or not b_mail or a_mail == b_mail:
        return None
    if len(body) > _MAX_CHARS:
        log.info("revoice skipped: body %d chars > %d", len(body), _MAX_CHARS)
        return None
    # The rewrite is FOR the person who will send it (``sending_as``).
    if not intelligence.configured(requester=b_mail, store=store):
        return None

    author = _name_of(a_mail, authored_for_name)
    sender = _name_of(b_mail, sending_as_name)
    prompt = (
        f"The message below was written to be sent by {author} <{a_mail}>.\n"
        f"It will instead be sent by {sender} <{b_mail}>.\n"
        f"It is {'an email' if kind.startswith('email') else 'a ' + kind + ' message'}"
        + (f' with the subject "{subject}".' if subject else ".")
        + "\n\nRewrite it so that it is from "
        f"{sender}, moving anything {author} personally did, knew, decided or "
        f"promised onto {author} by name.\n\n"
        "--- MESSAGE ---\n"
        f"{body}\n"
        "--- END MESSAGE ---"
    )

    out = intelligence.complete(
        prompt,
        purpose="draft_revoice",
        tier="standard",     # this text is about to be mailed to a customer
        max_tokens=2000,
        system=_SYSTEM,
        timeout=timeout,
        requester=b_mail,
        store=store,
    )
    if not out:
        return None
    out = out.strip()
    # Strip a wrapping code fence if the model added one.
    if out.startswith("```"):
        out = re.sub(r"^```[a-z]*\n", "", out)
        out = re.sub(r"\n```$", "", out).strip()
    if not out:
        return None
    # A rewrite that grew by more than half is not a rewrite -- it is the model
    # writing a new email. Refuse rather than send something nobody composed.
    if len(out) > max(400, int(len(body) * 1.6)):
        log.warning("revoice rejected: %d chars from %d", len(out), len(body))
        return None
    # Belt and braces on the one tone rule that keeps coming back.
    out = _DASHES.sub(" - ", out)
    return out


# --- Materialization --------------------------------------------------------
#
# The rewrite is a model call: seconds, sometimes a failure. A thread load
# cannot wait for it and must never render an empty card. So a viewer whose
# voice doesn't match the draft gets a body IMMEDIATELY -- the attributed
# relay, which makes no false claim because it claims nothing -- and the
# re-voice replaces it in the background, on the next poll.
#
# Both forms are WRITTEN DOWN before the card is handed over, because the send
# path reads the same row. What the person read is what leaves the building;
# there is no moment where the text swaps under a finger already on Send.

_RELAY = "relay"
_REVOICED = "revoiced"

_inflight: set[tuple] = set()
_inflight_lock = __import__("threading").Lock()


def relay_body(body: str, *, authored_for: str, authored_for_name: str | None = None) -> str:
    """The instant, always-correct fallback: hand the message along, by name.

    It changes the character of the message, which is why it isn't the default
    (the owner picked the rewrite). But it cannot put a word in the sender's mouth,
    so it is what the card shows while the rewrite is still running and what it
    keeps if the rewrite fails.
    """
    who = _name_of(authored_for, authored_for_name)
    return f"{who} asked me to pass this along:\n\n{(body or '').strip()}"


def body_for_viewer(
    store, *, task_number: int, draft_id: str, viewer_email: str,
    authored_for: str, body: str, kind: str = "email",
    subject: str | None = None, viewer_name: str | None = None,
    authored_for_name: str | None = None, background: bool = True,
) -> tuple[str, str]:
    """``(body, voice)`` for this viewer. ``voice`` is relay | revoiced.

    Never raises and never blocks on the model: a fresh rewrite is returned if
    one is already stored for this exact canonical body, otherwise the relay is
    stored and returned now and the rewrite is started behind it.

    ``source_hash`` is what makes an edit to the proposal safe -- a stored
    rewrite of last version's text does not match the current body, so it is
    treated as absent rather than sent as though it were current.
    """
    want = store.draft_body_hash(body)
    try:
        have = store.get_draft_materialization(task_number, draft_id, viewer_email)
    except Exception:  # noqa: BLE001 — a missing table must not break a thread
        return relay_body(body, authored_for=authored_for,
                          authored_for_name=authored_for_name), _RELAY
    fresh = bool(have and have.get("source_hash") == want and have.get("body"))
    if fresh and have.get("voice") == _REVOICED:
        return have["body"], _REVOICED
    if fresh:
        # A relay already written for THIS body: serve it (same text as last
        # load, same text the send path will read) but try the rewrite again.
        # A model call fails transiently -- a timeout, a rate limit -- and
        # freezing the relay forever over one blip would mean a card that can
        # never say more than "Alex asked me to pass this along". Retrying is
        # near-free when there is no key at all: revoice() returns on
        # intelligence.configured() before touching the network.
        if background:
            _start_revoice(
                store, task_number=task_number, draft_id=draft_id,
                viewer_email=viewer_email, authored_for=authored_for, body=body,
                want=want, kind=kind, subject=subject, viewer_name=viewer_name,
                authored_for_name=authored_for_name,
            )
        return have["body"], _RELAY

    fallback = relay_body(body, authored_for=authored_for,
                          authored_for_name=authored_for_name)
    try:
        store.put_draft_materialization(
            task_number, draft_id, viewer_email,
            body=fallback, voice=_RELAY, source_hash=want,
        )
    except Exception:  # noqa: BLE001
        pass
    if background:
        _start_revoice(
            store, task_number=task_number, draft_id=draft_id,
            viewer_email=viewer_email, authored_for=authored_for, body=body,
            want=want, kind=kind, subject=subject, viewer_name=viewer_name,
            authored_for_name=authored_for_name,
        )
    return fallback, _RELAY


def _start_revoice(store, **kw) -> None:
    """Upgrade the relay to a rewrite, off the request's thread.

    Deduped on (task, draft, viewer, body): a thread with ten cards reloaded
    three times must not fan out thirty model calls for the same text.
    """
    key = (kw["task_number"], kw["draft_id"], kw["viewer_email"], kw["want"])
    with _inflight_lock:
        if key in _inflight:
            return
        _inflight.add(key)

    def _run() -> None:
        try:
            out = revoice(
                kw["body"], authored_for=kw["authored_for"],
                sending_as=kw["viewer_email"], kind=kw.get("kind") or "email",
                subject=kw.get("subject"),
                authored_for_name=kw.get("authored_for_name"),
                sending_as_name=kw.get("viewer_name"),
                store=store,
            )
            if out:
                store.put_draft_materialization(
                    kw["task_number"], kw["draft_id"], kw["viewer_email"],
                    body=out, voice=_REVOICED, source_hash=kw["want"],
                )
        except Exception as e:  # noqa: BLE001 — the relay already stands
            log.warning("revoice background failed t=%s d=%s: %s",
                        kw["task_number"], kw["draft_id"], e)
        finally:
            with _inflight_lock:
                _inflight.discard(key)

    import threading
    threading.Thread(target=_run, name="draft-revoice", daemon=True).start()
