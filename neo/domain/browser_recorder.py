"""Frame-by-frame recorder for remote Playwright browser runs.

Streams CDP screencast frames into a task's ``attachments/`` directory as
JPEGs plus a ``bw_<run>.json`` manifest. The Neo web app renders a
``type:"browser"`` draft card that polls the manifest: while ``live`` it
follows the newest frame like a screen-share; afterwards (and at any time)
the frame store on disk gives full rewind/scrub/replay.

THE CARD POSTS ITSELF. If it existed only when the model remembered to emit
``[DRAFT_CARD: {"type":"browser","run":...}]``, a run without the marker would
have no player, and its frames would reach the thread the only other way they
could: the session worker's "files from this turn" backstop embeds them as
inline photos. A recording is not optional
plumbing the model opts into, so ``__init__`` announces the run into the task
thread itself (deduped on ``browser-<run>``, fail-open). The marker still
works and still lands on the same card id.

ONE CARD PER SEQUENCE. Re-creating a ``BrowserRecorder``
with a ``run_id`` that already has a manifest RESUMES that run: frames and
notes append, the card flips back to live, and the thread shows one player
for the whole sequence instead of a serial card per step. So when a task does several browser steps in a row, reuse the SAME
``run_id`` for every step and call ``finish()`` after each segment as usual —
only a genuinely separate piece of work gets a new run_id/card.

Usage (sync Playwright):

    from neo.domain.browser_recorder import BrowserRecorder
    rec = BrowserRecorder(attachments_dir, run_id="apple-0728", title="Apple upload")
    rec.attach(page)                 # start streaming this page
    rec.note("Opening upload page")  # optional step captions on the timeline
    ...
    rec.finish(video="walkthrough.mp4")   # flips live=false in the manifest
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

from neo.core import safe_files


#: No screencast frame for this long, while the run is live, means the window
#: stopped being composited (minimized/hidden) — not that the page is still.
STALL_SECS = 25.0

#: A fallback snapshot must never outlive a step. See ``snapshot``.
SNAPSHOT_TIMEOUT_MS = 8000

# A query/fragment key that can carry a credential. A URL holding one is
# recorded WITHOUT its query and fragment: the card's "Open in your browser"
# button needs the page, never somebody's OAuth code or session token.
_SECRET_KEY = re.compile(
    r"(^|_|-)(code|token|access_token|id_token|refresh_token|state|nonce|"
    r"password|passwd|pwd|secret|sig|signature|key|apikey|api_key|auth|"
    r"session|sessionid|sid|otp|credential|saml\w*|ticket|assertion|jwt)($|_|-)",
    re.I,
)


def shareable_url(url: str | None) -> str | None:
    """The page address safe to put on a card, or None.

    Only http(s): about:blank, data:, chrome:// and file:// mean nothing in
    another browser. A query or fragment carrying anything credential-shaped
    is dropped (scheme+host+path survive, which is what reopening needs).
    """
    if not url:
        return None
    from urllib.parse import parse_qsl, urlsplit, urlunsplit
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    if parts.username or parts.password:
        return None
    keys = [k for k, _ in parse_qsl(parts.query, keep_blank_values=True)]
    keys += [k for k, _ in parse_qsl(parts.fragment, keep_blank_values=True)]
    # camelCase keys too: accessToken -> access_Token.
    keys = [re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", k) for k in keys]
    if any(_SECRET_KEY.search(k) for k in keys):
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return urlunsplit(parts)

class BrowserRecorder:
    def __init__(
        self,
        attachments_dir: str | Path,
        run_id: str,
        title: str | None = None,
        min_interval: float = 0.35,
        max_frames: int = 2400,
        auto: bool = False,
    ) -> None:
        self._auto = bool(auto)
        self.dir = Path(attachments_dir).absolute()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.run = str(run_id)
        self.title = title
        self.min_interval = min_interval
        self.max_frames = max_frames
        self.frames: list[dict] = []
        self.notes: list[dict] = []
        self.started_at = int(time.time() * 1000)
        self._last_saved = 0.0
        self._seq = 0
        self._lock = threading.Lock()
        self._live = True
        self._video: str | None = None
        self._size: list[int] | None = None
        self._cdp = None
        self._page = None
        self._last_frame_at = time.monotonic()
        self._unstalled = False
        self._stalled = False
        self._ended_at: int | None = None
        # The page address of the newest frame (shareable_url), so the card
        # can offer "Open in your browser" on whatever the run is showing.
        self._url: str | None = None
        # WHO is recording, so the server can tell a live run from one whose
        # process was killed without finish() (neo.domain.browser_run_state).
        # A resumed segment re-stamps this with ITS process.
        try:
            from neo.domain.browser_run_state import recorder_identity
            self._identity = recorder_identity()
        except Exception:  # noqa: BLE001 — never break a run over this
            self._identity = {}
        prior = self._load_existing()
        if prior is not None:
            # RESUME: this run_id already recorded a segment — continue it so
            # back-to-back steps share one card (module docstring). A fresh
            # segment clears the previous outcome (it's live again); frame
            # numbering continues where the last segment stopped so nothing
            # is overwritten.
            self.frames = list(prior.get("frames") or [])
            self.notes = list(prior.get("notes") or [])
            self.started_at = int(prior.get("started_at") or self.started_at)
            self.title = title or prior.get("title")
            self._video = prior.get("video")
            self._size = prior.get("size")
            self._seq = self._max_seq()
            self._url = prior.get("url")
        self._write_manifest()
        self._announce()

    @property
    def manifest_name(self) -> str:
        return f"bw_{self.run}.json"

    def attach(self, page) -> "BrowserRecorder":
        """Start a CDP screencast on ``page`` (sync API).

        ONE TAB AT A TIME (recurrence of an earlier task). The card shows
        one page, so the recorder films one page. Attaching a DIFFERENT page
        stops the previous screencast and detaches its CDP session first;
        previously, every tab a run touched kept streaming into the same
        manifest, each frame stamped with the NEWEST tab's url, so the card
        flickered between tabs and showed a GitHub PR while the Azure sign-in
        the human needed sat in another tab. Attaching the page already being
        filmed is a no-op.
        """
        if page is self._page and self._cdp is not None:
            return self
        if not self._auto:
            # A script-built recorder owns the card: the turn-wide auto
            # recorder (browser_autorecord) steps aside so the run isn't
            # streamed twice into two cards.
            _bar = sys.modules.get("neo.domain.browser_autorecord")
            if _bar is not None:
                try:
                    _bar.yield_to_manual()
                except Exception:  # noqa: BLE001
                    pass
        # Open the new session BEFORE stopping the old one: a tab that refuses
        # CDP (already closed) raises here and leaves the current filming as
        # it was, instead of a card that goes dark.
        cdp = page.context.new_cdp_session(page)
        old, self._cdp = self._cdp, cdp
        if old is not None:
            _stop_screencast(old)
        self._page = page
        self._last_frame_at = time.monotonic()

        def _on_frame(params: dict) -> None:
            # A frame from a session that is no longer the filmed one (a stop
            # that raced an in-flight frame, or a stop that failed) is dropped
            # WITHOUT an ack, so Chrome stops sending on it.
            if self._cdp is not cdp or not self._live:
                return
            # Ack FIRST so Chrome keeps sending even if we drop this frame.
            try:
                cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
            except Exception:
                pass
            now = time.monotonic()
            self._last_frame_at = now
            if now - self._last_saved < self.min_interval or self._seq >= self.max_frames:
                return
            self._last_saved = now
            self._last_frame_at = now
            try:
                data = base64.b64decode(params["data"])
            except Exception:
                return
            md = params.get("metadata") or {}
            # Stamp the frame with the url of the page that PRODUCED it, never
            # whatever page the recorder points at by the time it lands.
            try:
                url = getattr(page, "url", None)
            except Exception:  # noqa: BLE001
                url = None
            self._add_frame(data, md.get("deviceWidth"), md.get("deviceHeight"),
                            url=url, _session=cdp)

        cdp.on("Page.screencastFrame", _on_frame)
        cdp.send(
            "Page.startScreencast",
            {"format": "jpeg", "quality": 60, "maxWidth": 1280, "maxHeight": 1280,
             "everyNthFrame": 1},
        )
        return self

    def snapshot(self, page) -> None:
        """Manual fallback frame (e.g. if the screencast went quiet)."""
        try:
            # timeout is REQUIRED: Page.captureScreenshot against a minimized
            # macOS window never returns at all (measured), and an
            # un-timed snapshot would hang the whole run on a fallback frame.
            self._add_frame(page.screenshot(type="jpeg", quality=60,
                                            timeout=SNAPSHOT_TIMEOUT_MS),
                            url=getattr(page, "url", None))
        except Exception:
            pass

    def still(self, path) -> bool:
        """Register an already-saved screenshot as a frame on the timeline.

        Capture-time adoption: a script that calls ``page.screenshot(path=…)``
        on a RECORDED page (``social_browser`` wraps those pages' screenshot
        for you) has made a still OF this session, and it belongs on the
        player's timeline — not posted as a loose photo under the card (Avery:
        "it shouldn't have shown the recording screenshots in
        thread, those could either be expanded when the recording card is
        clicked"). Provenance is the whole filter: only an image saved into
        this run's own directory is taken. Anything else — a downloaded
        ticket, a cropped proof, a PDF — is a DELIVERABLE, refused here so the
        delivery backstop still posts it in the thread.
        """
        try:
            p = Path(path)
            if p.suffix.lower() not in STILL_EXTS or is_recording_artifact(p.name):
                return False
            if p.resolve().parent != self.dir.resolve():
                return False
            with self._lock:
                if all(str(f.get("n")) != p.name for f in self.frames):
                    self.frames.append({"n": p.name, "t": int(time.time() * 1000)})
                    self._write_manifest()
            return True
        except Exception:  # noqa: BLE001 — a still never breaks a run
            return False

    def note(self, label: str) -> None:
        """Caption the timeline at 'now' — shows under the player at replay."""
        with self._lock:
            self.notes.append({"t": int(time.time() * 1000), "label": str(label)[:120]})
            self._write_manifest()
        self._heal_if_blind()

    def _heal_if_blind(self) -> None:
        """If the screencast has gone silent, un-hide the window and say so.

        One task recorded 17 cards of a single blank frame each: every script
        minimized its window one line after opening the page, Chrome stopped
        compositing, and ``Page.screencastFrame`` stopped with it — while
        notes kept appending, so the manifest looked alive. Nothing noticed,
        because a recorder that receives no frames is indistinguishable from
        one filming a page that simply is not changing.

        So the recorder checks itself. Called from ``note()``, which scripts
        already call at every step boundary — the right cadence, and the main
        thread (the Playwright sync API is not thread-safe, so the daemon
        thread this wants to be is not available).

        Fail-open and strictly once: a recording never breaks a run, and a run
        that deliberately re-hides its window is not fought over.
        """
        if self._unstalled or not self._live or self._page is None:
            return
        if time.monotonic() - self._last_frame_at < STALL_SECS:
            return
        self._unstalled = True
        parked = False
        try:
            from neo.domain import social_browser  # noqa: PLC0415 — lazy: avoids an import cycle
            parked = bool(social_browser.park_page_window(self._page))
        except Exception:  # noqa: BLE001
            parked = False
        with self._lock:
            self._stalled = not parked
            self.notes.append({
                "t": int(time.time() * 1000),
                "label": ("recording had gone blank (window hidden) — "
                          "window parked, filming resumed" if parked else
                          "recording is blank: this window is not being "
                          "composited and cannot be filmed"),
            })
            self._write_manifest()

    def finish(self, video: str | None = None, *, outcome: str = "done",
               error: str | None = None) -> None:
        """Stop recording and record HOW it ended.

        ``outcome`` is "done" or "failed". The card uses it to decide what to
        show: a finished run collapses to one line, but a FAILED one stays
        open on its last frame — that is the one you actually need to look at.
        Without this the manifest said only whether a run was still live, so a
        failure was indistinguishable from a success and every card had to be
        expanded to find out (Avery: "can that be an expandable
        option so it doesn't fill up the whole chat").

        Defaults keep every existing caller correct: an un-annotated finish is
        a success, and a manifest written before this change has no outcome
        field at all, which readers must treat as "done".
        """
        cdp, self._cdp = self._cdp, None
        if cdp is not None:
            _stop_screencast(cdp)
        with self._lock:
            self._live = False
            self._ended_at = int(time.time() * 1000)
            self._video = video
            self._outcome = "failed" if outcome == "failed" else "done"
            self._error = (str(error)[:200] if error else None)
            self._write_manifest()

    # -- internals ----------------------------------------------------------

    def _load_existing(self) -> dict | None:
        """This run's manifest from an earlier segment, or None."""
        try:
            p = self.dir / self.manifest_name
            m = json.loads(safe_files.text(p) or "null")
            if isinstance(m, dict):
                return m
        except Exception:  # noqa: BLE001 — an unreadable manifest = fresh run
            pass
        return None

    def _max_seq(self) -> int:
        """Highest frame number recorded so far (resume continues after it)."""
        top = 0
        for f in self.frames:
            m = re.search(r"_(\d{5})\.jpe?g$", str(f.get("n") or ""), re.IGNORECASE)
            if m:
                top = max(top, int(m.group(1)))
        return top

    def _announce(self) -> None:
        """Post this run's player card into the task thread, once.

        Fail-open in every direction: a recording must never break because the
        store was unreadable, the attachments dir was not inside a task
        workspace, or we are running in the app sandbox (no DB at all). When
        this can't post, ``session_worker`` still cards the run at turn end.
        """
        try:
            task_number = _task_number_for_attachments(self.dir)
            if not task_number:
                return
            store = _store()
            if store is None:
                return
            draft_id = f"browser-{self.run}"
            if store.get_vulcan_draft(task_number, draft_id):
                return  # already carded (a re-run of the same id, or a marker)
            store.append_vulcan_message(
                task_number=task_number,
                author="echo",
                source="vulcan",
                kind="draft",
                draft_id=draft_id,
                draft_meta_json=json.dumps(card_meta(self.run, self.title)),
                now=int(time.time()),
            )
        except Exception:  # noqa: BLE001 — never break a run over a card
            pass

    def _page_url(self) -> str | None:
        # page.url is Playwright's cached property (no round-trip), so it is
        # safe from the screencast callback. Never break a frame over it.
        try:
            return shareable_url(getattr(self._page, "url", None))
        except Exception:  # noqa: BLE001
            return None

    def _add_frame(self, jpeg_bytes: bytes, w: int | None = None, h: int | None = None,
                   url: str | None = None, _session=None) -> None:
        u = shareable_url(url) if url else self._page_url()
        with self._lock:
            # A finished run does not grow: a frame already in flight when
            # finish() ran, or one from a screencast that is no longer the
            # filmed one, is dropped. Checked under the lock finish() holds.
            if not self._live:
                return
            if _session is not None and _session is not self._cdp:
                return
            self._seq += 1
            name = f"bw_{self.run}_{self._seq:05d}.jpg"
            safe_files.put(self.dir, name, jpeg_bytes)
            frame = {"n": name, "t": int(time.time() * 1000)}
            if u:
                # Per frame, so scrubbing back opens the page THAT frame showed.
                frame["u"] = u
                self._url = u
            self.frames.append(frame)
            if w and h:
                self._size = [int(w), int(h)]
            self._write_manifest()

    def _write_manifest(self) -> None:
        m = {
            "run": self.run,
            "title": self.title,
            "live": self._live,
            "started_at": self.started_at,
            "frames": self.frames,
            "notes": self.notes,
            "size": self._size,
            "video": self._video,
            "url": self._url,
            "capture_stalled": self._stalled,
            "outcome": getattr(self, "_outcome", None),
            "error": getattr(self, "_error", None),
            "updated_at": int(time.time() * 1000),
            "ended_at": getattr(self, "_ended_at", None),
            **getattr(self, "_identity", {}),
        }
        # The run's turn can change this folder, and this may be the service.
        safe_files.put(self.dir, self.manifest_name, json.dumps(m, separators=(",", ":")))


def _stop_screencast(cdp) -> None:
    """Stop a screencast and let go of its CDP session. Fail-open: the page
    may already be closed, and a recording never breaks a run."""
    try:
        cdp.send("Page.stopScreencast")
    except Exception:  # noqa: BLE001
        pass
    try:
        cdp.detach()
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# Recorder artifacts, and the one card that owns them.
#
# Every file this module writes is named ``bw_<run>_NNNNN.jpg`` (a frame) or
# ``bw_<run>.json`` (the manifest). They are the PLAYER's content, never
# deliverables in their own right: a run's 111 frames are 111 photos if
# anything else in the pipeline treats them as files to share. The helpers
# below let the delivery path recognise them and hand them to the card
# instead.
# ---------------------------------------------------------------------------

RUN_PREFIX = "bw_"
MANIFEST_RE = re.compile(r"^bw_(?P<run>.+)\.json$")
FRAME_RE = re.compile(r"^bw_(?P<run>.+)_\d{5}\.jpe?g$", re.IGNORECASE)

# Image types BrowserRecorder.still() accepts onto a run's timeline.
STILL_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def is_recording_artifact(name: str) -> bool:
    """True for a recorder frame or manifest — a file the player owns.

    Used by the delivery backstop so frames never post as inline photos.
    """
    n = str(name)
    return bool(FRAME_RE.match(n) or MANIFEST_RE.match(n))


def run_of_manifest(name: str) -> str | None:
    """``bw_billdevice.json`` -> ``billdevice``; None if not a manifest."""
    m = MANIFEST_RE.match(str(name))
    return m.group("run") if m else None


def card_meta(run: str, title: str | None = None) -> dict:
    """The draft_meta for a run's player card (one shape, one place)."""
    return {
        "type": "browser",
        "run": str(run),
        "draft_id": f"browser-{run}",
        "manifest": f"bw_{run}.json",
        "title": title or "Remote browser session",
    }


def _store():
    """The Store on state.db, or None if it isn't reachable.

    Mirrors ``neo.web.session_worker._open_store`` (including the
    NEO_STATE_DB override tests use) so both halves of the auto-card
    read the same thread.
    """
    try:
        from neo.core import paths as _paths
        from neo.core.storage import Store  # type: ignore

        db = os.environ.get("NEO_STATE_DB") or str(_paths.state_db_path())
        if not Path(db).exists():
            return None
        return Store.system(Path(db), reason="browser-run card announcer")
    except Exception:  # noqa: BLE001
        return None


def _task_number_for_attachments(attachments_dir: Path) -> int | None:
    """Resolve ``<workspace>/attachments`` -> the GLOBAL task number.

    The workspace directory name is NOT the task number (CLAUDE.md: workspace
    "thread-triage-254" was another task) — it carries the thread_ts, which is
    what the tasks table is keyed on.
    """
    try:
        ws = Path(attachments_dir).resolve()
        if ws.name == "attachments":
            ws = ws.parent
        thread_ts = ws.name
        if thread_ts.startswith("thread-"):
            thread_ts = thread_ts[len("thread-"):]
        if not thread_ts:
            return None
        store = _store()
        if store is None:
            return None
        row = store.get_task_by_thread_ts(thread_ts)
        return int(row["task_number"]) if row else None
    except Exception:  # noqa: BLE001
        return None
