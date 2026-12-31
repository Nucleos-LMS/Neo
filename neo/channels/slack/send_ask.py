"""Put a held send (neo/core/service_send.py) before the person who must say yes.

The question goes to that person's own chat with Neo, with the buttons of the
send guards (neo/core/send_questions.py), and to the page /approve/send/<id>,
which the bell in Neo links to. A press on either one is the only yes. The open
question lives in this process: after a restart a press is told so, nothing is
sent, and the turn's next try asks again.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

from neo.core import notify_user, org_config, send_questions, service_send
from neo.core.env_guard import assert_can_send
from neo.core.hooks import pretooluse_email_send as guard

log = logging.getLogger("neo.send_ask")

ENDS = {
    "sent": "Approved and sent",
    "denied": "Not sent: you said no",
    "expired": "Not sent: the question ran out of time",
    "failed": "Approved, but it was not sent",
    "sending": "Approved; it is being sent",
    "unknown": "Approved, but Neo cannot tell whether it went out. Check before you send it again",
}


def _all(text: Any) -> str:
    text = str(text).replace("\t", "    ")
    return guard.show(text, len(text), lines=True)


def as_text(q: dict) -> str:
    """The whole question. Each value stands in a block of its own, which its
    text cannot close, so it cannot pose as another line of the question."""
    rows = "".join(f"*{_all(' '.join(label.split()))}*\n```\n{_all(value) or '(empty)'}\n```\n" for label, value in q["show"])
    return f":octagonal_sign: *May Neo do this? {_all(q['title'])}*\nAsked by task {q['task_number']}.\n{rows}"


def _how(seconds: float, buttons: bool, link: str) -> str:
    end = f"No press within {int(seconds // 60)} minutes means no."
    page = f"<{link}|open the question in Neo>"
    if not buttons:
        return f"To answer, {page}. {end}"
    return "Press *Approve* or *Don't send* below. " + (
        f"If the buttons do nothing, {page}. " if link else "") + end + " A typed yes does not count."


def _own_chat(email: str) -> tuple[guard.SlackClient, str, bool] | None:
    """(the chat with Neo, the person's Slack id, do presses arrive), or None."""
    from neo.channels.slack import send_paths, slack_api
    token = guard._hook_bot_token({"SLACK_BOT_TOKEN": slack_api.bot_token()})
    if not token:
        return None
    client = guard.SlackClient(token, "")
    uid = str((slack_api._client().users_lookupByEmail(email=email).get("user") or {}).get("id") or "")
    if not uid or not send_paths._is_self(service_send.Caller(None, email, 0), uid):
        return None
    client.channel = str((client._api_post("conversations.open", {"users": uid}).get("channel") or {})
                         .get("id") or "")
    if not client.channel:
        return None
    assert_can_send("slack", target=client.channel)
    return client, uid, guard._buttons_arrive(token)


def _bell(store: Any, q: dict, url: str) -> bool:
    return notify_user.persist_inapp(
        store, to_email=q["requester"], kind="approval", title=f"May Neo do this? {q['title']}",
        body=next((v for k, v in q["show"] if k == "To"), "")[:200], url=url,
        task_number=q["task_number"], ref=f"held-send:{q['id']}")


def _finish(store: Any, q: dict, yes: bool, via: str) -> str:
    """The press counted: carry it out, and say how it ended."""
    broke = False
    try:
        end = service_send.decide(store, q["id"], q["digest"], by=q["requester"], yes=yes, via=via)
    except service_send.Refused:                # answered elsewhere, or too late
        end = service_send.question(store, q["id"], q["requester"])
    except Exception as e:  # noqa: BLE001 - the press is used up, so the question must close
        log.error("held send %s: the answer was not carried out: %s", q["id"], type(e).__name__)
        broke = True
        try:
            service_send.give_up(store, q["id"], "Neo could not carry out the answer.")
            end = service_send.question(store, q["id"], q["requester"])
        except Exception:  # noqa: BLE001 - the database is away: nothing is known
            end = {"status": "unknown"}
    if broke and not yes and end["status"] != "denied":
        return "Your no could not be recorded. This press sent nothing."
    note = f" {_all(end['note'])}" if end.get("note") else ""
    return ENDS.get(end["status"], "Nothing was sent") + "." + note


def ask(store: Any, q: dict) -> None:
    """The asker of ``service_send``. Raises when the person cannot be asked."""
    seconds = q["expires_at"] - time.time()
    text = as_text(q)
    try:
        chat = _own_chat(q["requester"])
    except Exception as e:  # noqa: BLE001 - the page is left
        log.warning("held send %s: not asked in Slack: %s", q["id"], type(e).__name__)
        chat = None
    client, uid, buttons = chat or (None, "", False)
    base = org_config.public_base_url()
    if not (base or buttons):
        raise RuntimeError("the person has neither a Slack chat with buttons nor a page to answer on")
    board = send_questions.BOARD
    asked = board.ask(uid, client.channel if client else "", seconds, email=q["requester"])
    ts = ""

    def then(yes: bool, via: str) -> str:
        said = _finish(store, q, yes, via)
        if ts:
            line = f"{said} {_all(q['title'])}, task {q['task_number']}."
            try:
                if not client.update_message(ts, line) and not client.post_message(line):
                    log.warning("held send %s: the person was not told how it ended", q["id"])
            except Exception:  # noqa: BLE001 - it is done either way
                log.warning("held send %s: the person was not told how it ended", q["id"])
        return said

    asked.then = then
    # The page's address is no secret: only the person's own sign-in opens it.
    link = org_config.public_url(f"/approve/send/{asked.id}") if base else ""
    try:
        if client:
            whole = text + _how(seconds, buttons, link)
            if len(whole) > guard.MAX_QUESTION:
                whole, buttons = (f":octagonal_sign: *May Neo do this? {_all(q['title'])[:200]}*\nIt is too long "
                                  f"to show here. {_how(seconds, False, link)}"), False
            if buttons or link:
                ts = client.post_message(whole, asked.id if buttons else "") or ""
        rang = bool(link) and _bell(store, q, link)
        if not (ts or rang):
            raise RuntimeError("the question could not be put to the person")
    except Exception:
        board.close(asked)
        raise
    board.place(asked, text, ts)


service_send.set_asker(ask)
