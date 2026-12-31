"""Static legal pages: /privacy and /terms.

These exist primarily so the Microsoft Teams app manifest's ``privacyUrl`` /
``termsOfUseUrl`` resolve to real pages (Teams/Graph validate they are
reachable HTTPS URLs). They are intentionally lightweight, self-contained
HTML — no template dependency, no auth — so they render for anonymous
crawlers and the Teams app-validation fetch.
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

router = APIRouter()

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{assistant} — {title}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{
    margin: 0; padding: 2.5rem 1.25rem 4rem;
    font: 16px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    color: #1a1a1a; background: #faf8f5;
    max-width: 44rem; margin-inline: auto;
  }}
  @media (prefers-color-scheme: dark) {{
    body {{ color: #ededed; background: #0a0a0a; }}
    a {{ color: #c4b5fd; }}
  }}
  h1 {{ font-size: 1.6rem; margin-bottom: .25rem; }}
  .stripe {{ height: 3px; border-radius: 3px; margin-bottom: 1.75rem;
    background: linear-gradient(to right,#550527,#688e26,#faa613,#f44708,#a10702); }}
  .muted {{ color: #6b7280; font-size: .85rem; }}
  h2 {{ font-size: 1.05rem; margin-top: 2rem; }}
  ul {{ padding-left: 1.25rem; }}
  li {{ margin: .4rem 0; }}
</style>
</head>
<body>
  <div class="stripe"></div>
  <h1>{assistant} — {title}</h1>
  <p class="muted">{org} · last updated {updated}</p>
  {body}
{contact_line}
</body>
</html>"""

_UPDATED = "June 2026"

_PRIVACY_UPDATED = "December 2026"

# Every sentence here describes what the code does. Change the code it
# describes and this text changes with it (tests: test_privacy_page.py).
_PRIVACY_BODY = """
  <p>This page is about the <<A>> server at this address: the web app, the
  phone and computer apps that connect to it, and <<A>> on Slack, Teams, email,
  text and phone where those are set up. <<L>> runs this server and decides how
  it is used. "We" on this page means <<L>>.</p>

  <h2>What <<A>> keeps</h2>
  <ul>
    <li><b>About you:</b> your email address, name, role and settings, and your
    phone number if you add one.</li>
    <li><b>Your work:</b> your messages and <<A>>'s replies, files and photos
    you add, reminders, saved instructions, and the ratings you give
    replies.</li>
    <li><b>From services you connect:</b> what a task needs from your mail,
    calendar, files or other services. What <<A>> reads can become part of the
    thread.</li>
    <li><b>Pictures of web pages:</b> when <<A>> uses a browser for you, it can
    save pictures or a video of the pages in the thread. The Mac app also asks
    for permission to see that Mac's screen while <<A>> works on it.</li>
    <li><b>Texts on a Mac:</b> if the Mac app's Messages link is on, texts from
    that Mac are copied to this server, with the contact names, including texts
    other people sent.</li>
    <li><b>Sign-ins:</b> the access you give <<A>> to other services, and logins
    and payment cards you save in the Vault. The Vault is stored
    encrypted.</li>
    <li><b>Records of use:</b> such as when you were last here and which
    connection was used for what.</li>
  </ul>

  <h2>Microphone and voice</h2>
  <p><<A>> uses the microphone when you start dictation, hands-free mode or a
  microphone check, and your device asks for your permission first. Dictation
  listens until you stop it or it sends. If you choose to keep listening after
  sending, it starts again. Hands-free listens until you turn it off, and it can
  go on while you look at another tab or app.</p>
  <p>Your speech is sent to Deepgram, which turns it into text. The text becomes
  part of your thread. When <<A>> reads a reply aloud, the text of that reply is
  sent to ElevenLabs, which makes the voice. Phone calls with <<A>> also go
  through Twilio.</p>
  <p><<A>> does not normally keep the sound of your voice. There are two
  exceptions, both off unless someone who runs this server turns them on:</p>
  <ul>
    <li><b>Hands-free recording,</b> to find faults. An administrator turns it
    on for one account at a time; the person using that account does not turn it
    on. It keeps the microphone sound, <<A>>'s spoken replies and copies of what
    was on the page. While it records, the page says "You are being recorded".
    Leaving hands-free stops it. Recordings are removed after 14 days.</li>
    <li><b>Phone call recording,</b> on this server or at Twilio.</li>
  </ul>

  <h2>AI companies</h2>
  <p>The first time you open <<A>>, it lists the outside AI companies connected
  for you, including the ones for voice, says what each one receives, and asks
  for your permission. Nothing of yours is sent to a company you have not agreed
  to. What you share with another member can go to the companies that member
  agreed to. If one is added later, you are asked again. You can say no and still open
  your threads, files and settings, but <<A>> cannot answer you. To change your mind,
  open Settings, then General, then AI companies. That stops anything more
  from being sent. It does not take back what was already sent.</p>
  <p>To answer you, <<A>> sends your messages, and the files, mail, calendar
  entries and other content the task needs, to an AI company. Normally this is
  Anthropic, which makes Claude. If another model is chosen, it goes to that
  model's company instead: OpenAI, Google, Groq or OpenRouter. Each company
  handles it under its own terms.</p>

  <h2>Who else receives information</h2>
  <ul>
    <li><b>Services you connect,</b> when <<A>> reads from them or does
    something there for you.</li>
    <li><b>Websites</b> <<A>> opens to do a task.</li>
    <li><b>People you share with,</b> and people on a message you send.</li>
    <li><b>Your browser's notification service,</b> if you turn notifications
    on.</li>
    <li><b>Logo services</b> (icon.horse, DuckDuckGo, Google and, if set up, logo.dev), which are
    asked for a company's logo by its web domain.</li>
    <li><b>The publisher of the <<A>> software,</b> which this server asks for
    updates. The software's version and health are sent only if usage sharing is
    turned on, and never your messages or files.</li>
  </ul>
  <p><<A>> has no advertising and no ad tracking in it, and nothing in it sells
  your information.</p>

  <h2>Where it is kept, and who can see it</h2>
  <p>Threads, files and settings are kept on this server. In the app, other
  members see your threads only if you share them. The people who run the server
  can reach what is stored on it, and its main administrators can open
  hands-free recordings.</p>

  <h2>How long it is kept</h2>
  <ul>
    <li>Threads stay until you delete them. A deleted thread waits in the
    Deleted list for 30 days, so you can bring it back, and is then removed with
    its files. Archived threads stay.</li>
    <li>Some records can outlast a thread: working logs from the AI, and the
    record of which connection was used.</li>
    <li>Old or very large files may be removed sooner to free up space.</li>
    <li>Backup copies, if this server makes them, last until those backups are
    removed.</li>
  </ul>

  <h2>Disconnecting a service</h2>
  <p>You can disconnect a service under Apps. <<A>> then stops using it. The old
  sign-in is set aside on this server and is not erased until your account is
  deleted. To end it completely, also remove <<A>> in that service's own security
  settings.</p>

<<DELETE>>"""

# Only where the server really has the "Delete my account" button.
_DELETE_ROUTE = "/api/me/account/delete"

_DELETE_SELF = """  <h2>Deleting your account and data</h2>
  <p>Open Settings, then General, then Delete my account. This removes your
  threads and their files, saved logins and cards, your connections, including
  sign-ins you disconnected earlier, paired devices, reminders and settings. It
  cannot be undone.</p>
  <p>Some things stay: messages you wrote in other people's threads, shown as
  "Former member"; threads and apps other people use, which are handed over to
  them; connections that serve the whole organization; an old sign-in if this
  server cannot tell whose it was; a coded note that the account was deleted;
  and backup copies. <<A>> also stays on the list of allowed apps at Google,
  Microsoft and other services until you remove it there.</p>
  <p>The server's main owner first hands that role to another main
  administrator, on the same screen. If the role is fixed in the server's own
  settings file, the person who runs the server has to change it there. The last
  main administrator cannot delete their account until there is another
  one.</p>
"""

_DELETE_ASK = """  <h2>Deleting your account and data</h2>
  <p>You can delete your own threads, saved logins and cards in the app. To have
  your account and the rest of your information deleted, ask us or the person
  who gave you access. An administrator can remove your access right away, but that alone does not erase
  your threads and files, so say that you want those erased too.</p>
"""

_TERMS_BODY = """
  <p><<A>> is provided to <<O>> team members for internal use. By using
  <<A>> you agree to the following.</p>

  <h2>Acceptable use</h2>
  <p>Use <<A>> only for legitimate <<O>> business. Do not use it to access
  data you are not otherwise authorized to access; <<A>> enforces a
  sensitivity gate but you remain responsible for your requests.</p>

  <h2>Drafts and actions</h2>
  <p><<A>> may draft messages, emails, and other content for your review.
  You are responsible for reviewing anything <<A>> drafts before it is sent
  or acted upon.</p>

  <h2>No warranty</h2>
  <p><<A>> is provided "as is" without warranty. <<O>> is not liable for
  actions taken on the basis of <<A>>'s output.</p>

  <h2>Changes</h2>
  <p>These terms may be updated as <<A>> evolves. Continued use constitutes
  acceptance of the current terms.</p>
"""


def _render(title: str, body: str, *, updated: str = _UPDATED,
            can_delete: bool = False) -> str:
    """Fill the page with THIS instance's names. Every value is optional:
    no org name reads "the operator", no contact drops the line."""
    from html import escape
    from .. import org_settings
    assistant = escape(org_settings.assistant_name())
    org = escape(org_settings.get("org_name", "") or "") or "the operator"
    legal = escape(org_settings.get("org_legal_name", "") or "") or org
    contact = (org_settings.get("legal_contact_email", "") or ""
               ) or org_settings.primary_user_email()
    contact_line = (
        f'  <p class="muted" style="margin-top:3rem">Questions? Contact '
        f'<a href="mailto:{escape(contact)}">{escape(contact)}</a>.</p>'
        if contact else ""
    )
    body = body.replace("<<DELETE>>", _DELETE_SELF if can_delete else _DELETE_ASK)
    body = re.sub("<<([ALO])>>",
                  lambda m: {"A": assistant, "L": legal, "O": org}[m[1]], body)
    # "the operator" can open a sentence.
    body = re.sub(r"(\.\s+|<p>)the operator\b", r"\1The operator", body)
    return _PAGE.format(title=title, updated=updated, body=body,
                        assistant=assistant, org=org, contact_line=contact_line)


def _can_delete(request: Request) -> bool:
    """Whether a person can delete their own account HERE: the button's route
    exists and this server has accounts. The page never offers it otherwise."""
    from ..flags import multi_user_enabled
    return multi_user_enabled() and any(
        getattr(r, "path", "") == _DELETE_ROUTE for r in request.app.routes)


@router.get("/privacy", response_class=HTMLResponse)
def privacy(request: Request) -> HTMLResponse:
    return HTMLResponse(_render("Privacy", _PRIVACY_BODY, updated=_PRIVACY_UPDATED,
                                can_delete=_can_delete(request)))


@router.get("/terms", response_class=HTMLResponse)
def terms() -> HTMLResponse:
    return HTMLResponse(_render("Terms of Use", _TERMS_BODY))


def register_router(app) -> None:
    """Mount the legal pages (house-style callable registration)."""
    app.include_router(router)
