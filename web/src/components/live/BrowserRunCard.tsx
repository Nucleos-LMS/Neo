import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type MouseEvent as RMouseEvent,
  type TouchEvent as RTouchEvent,
  type WheelEvent as RWheelEvent,
} from 'react'
import clsx from 'clsx'
import {
  Monitor,
  Play,
  Pause,
  DownloadSimple,
  Broadcast,
  CaretDown,
  ArrowsOut,
  Compass,
  X,
} from '@phosphor-icons/react'
import { openExternal } from '../../lib/openExternal'
import { runStateView, useBrowserRunState, type RunState } from '../../lib/runState'
import { StateChip, runOfMeta, useTick } from './CardStateChip'
import { AttachmentImage } from '../AttachmentImage'

/**
 * Live remote-browser card. Neo records every Playwright run as a stream of
 * JPEG frames + a manifest in the task's attachments; this card polls the
 * manifest while the run is live (screen-share style, ~1.5s latency) and
 * afterwards turns into a permanent scrub/replay player over the same frames.
 */

/** `u` = the page this frame showed (recorder), credential-
 *  bearing query strings already stripped server-side. Absent on frames
 *  recorded before then, and on frames with no web page (about:blank). */
type BwFrame = { n: string; t: number; u?: string }
type BwNote = { t: number; label: string }
type BwManifest = {
  run: string
  title?: string | null
  live: boolean
  started_at: number
  frames: BwFrame[]
  notes?: BwNote[]
  video?: string | null
  /** "done" | "failed" — absent on manifests written before this change,
   *  which must be read as "done". */
  outcome?: string | null
  error?: string | null
  updated_at: number
  /** Set by finish(); absent on older manifests. */
  ended_at?: number | null
  /** The newest frame's page. */
  url?: string | null
}

/**
 * The page to hand the user's OWN browser for the frame they're looking at
 * (Avery: "browser cards ... also have option to open in external
 * device browser like out of Neo"). The nearest frame at or before `idx` that
 * knows its page wins, so scrubbing back opens what THAT frame showed; a run
 * with no per-frame pages falls back to the manifest's newest. http(s) only.
 */
export function frameUrl(
  frames: BwFrame[],
  idx: number,
  fallback?: string | null,
): string | null {
  for (let i = Math.min(idx, frames.length - 1); i >= 0; i--) {
    const u = frames[i]?.u
    if (u) return /^https?:\/\//i.test(u) ? u : null
  }
  return fallback && /^https?:\/\//i.test(fallback) ? fallback : null
}

function OpenOutside({ url, dark, compact }: { url: string; dark?: boolean; compact?: boolean }) {
  return (
    <button
      type="button"
      onClick={e => { e.stopPropagation(); openExternal(url) }}
      title={`Open ${url} in your browser, outside Neo`}
      aria-label="Open in your browser"
      className={clsx(
        'inline-flex shrink-0 items-center gap-1 rounded-pill px-2.5 py-1 text-2xs font-medium transition-colors',
        dark ? 'bg-white/10 text-white/90 hover:bg-white/20' : 'bg-bubble text-ink-soft hover:text-ink',
      )}
    >
      <Compass size={12} weight="bold" />
      {compact ? null : 'Open in browser'}
    </button>
  )
}

const POLL_MS = 1500
// If the recorder process died without flipping live=false, stop pretending.
const STALE_MS = 60_000
const REPLAY_FRAME_MS = 350
// A finished run can be RESUMED by the next browser step (same run_id — one
// card per sequence). Keep a slow poll going while the
// manifest is still fresh so the card comes back to life for the next
// segment instead of freezing on the first one forever.
const IDLE_POLL_MS = 6000
const RESUME_WINDOW_MS = 15 * 60_000


const MAX_ZOOM = 6

/**
 * The frame, at full screen, with pinch-zoom and pan.
 *
 * The owner: *"you should be able to click a recording in a recording
 * card to make it full screen, and when full screen there should be exit full
 * screen option and ability to also zoom in and pan with two fingers on touch
 * devices"*.
 *
 * Zoom lives ONLY here, never in the inline card: a thread you scroll with
 * your thumb must not swallow that gesture, so the card stays a plain image
 * and the overlay (``touch-action: none``) is the surface that takes over
 * touch. Two fingers pinch and pan together; one finger pans once zoomed in;
 * a double tap, Escape, or the exit button gets you back out.
 */
function ZoomableFrame({ src, alt }: { src: string; alt: string }) {
  const box = useRef<HTMLDivElement | null>(null)
  const [z, setZ] = useState({ s: 1, x: 0, y: 0 })
  // Gesture bookkeeping is a ref, not state: it changes on every touchmove and
  // re-rendering per frame of a pinch is how a zoom goes jerky on a phone.
  const g = useRef<{
    mode: 'none' | 'pinch' | 'pan'
    dist: number; cx: number; cy: number
    s: number; x: number; y: number
  }>({ mode: 'none', dist: 0, cx: 0, cy: 0, s: 1, x: 0, y: 0 })

  // A zoomed-in image may only be dragged as far as its own overflow, or it
  // can be flung off the screen with no way back.
  const clamp = useCallback((s: number, x: number, y: number) => {
    const r = box.current?.getBoundingClientRect()
    const mx = r ? ((s - 1) * r.width) / 2 : 0
    const my = r ? ((s - 1) * r.height) / 2 : 0
    return {
      s,
      x: Math.max(-mx, Math.min(mx, x)),
      y: Math.max(-my, Math.min(my, y)),
    }
  }, [])

  const zoomAt = useCallback((factor: number, px: number, py: number) => {
    setZ(prev => {
      const s = Math.max(1, Math.min(MAX_ZOOM, prev.s * factor))
      if (s === prev.s) return prev
      const r = box.current?.getBoundingClientRect()
      // Keep the point under the fingers/cursor pinned while the scale moves.
      const ox = r ? px - r.left - r.width / 2 : 0
      const oy = r ? py - r.top - r.height / 2 : 0
      const k = s / prev.s
      return clamp(s, ox - (ox - prev.x) * k, oy - (oy - prev.y) * k)
    })
  }, [clamp])

  const reset = useCallback(() => setZ({ s: 1, x: 0, y: 0 }), [])

  const touchStart = (e: RTouchEvent) => {
    if (e.touches.length === 2) {
      const [a, b] = [e.touches[0], e.touches[1]]
      g.current = {
        mode: 'pinch',
        dist: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1,
        cx: (a.clientX + b.clientX) / 2,
        cy: (a.clientY + b.clientY) / 2,
        s: z.s, x: z.x, y: z.y,
      }
    } else if (e.touches.length === 1 && z.s > 1) {
      const t = e.touches[0]
      g.current = { mode: 'pan', dist: 0, cx: t.clientX, cy: t.clientY,
                    s: z.s, x: z.x, y: z.y }
    } else {
      g.current.mode = 'none'
    }
  }

  const touchMove = (e: RTouchEvent) => {
    const c = g.current
    if (c.mode === 'pinch' && e.touches.length === 2) {
      const [a, b] = [e.touches[0], e.touches[1]]
      const dist = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1
      const mx = (a.clientX + b.clientX) / 2
      const my = (a.clientY + b.clientY) / 2
      const s = Math.max(1, Math.min(MAX_ZOOM, (c.s * dist) / c.dist))
      // Two fingers zoom AND drag at once, which is what people expect.
      setZ(clamp(s, c.x + (mx - c.cx) + (s / c.s - 1) * c.x,
                    c.y + (my - c.cy) + (s / c.s - 1) * c.y))
    } else if (c.mode === 'pan' && e.touches.length === 1) {
      const t = e.touches[0]
      setZ(clamp(c.s, c.x + (t.clientX - c.cx), c.y + (t.clientY - c.cy)))
    }
  }

  const touchEnd = (e: RTouchEvent) => {
    if (e.touches.length === 0) g.current.mode = 'none'
  }

  // Desktop parity: wheel zooms, drag pans once zoomed.
  const wheel = (e: RWheelEvent) => {
    e.preventDefault()
    zoomAt(e.deltaY < 0 ? 1.12 : 1 / 1.12, e.clientX, e.clientY)
  }
  const mouseDown = (e: RMouseEvent) => {
    if (z.s <= 1) return
    e.preventDefault()
    const sx = e.clientX, sy = e.clientY, base = { ...z }
    const move = (ev: MouseEvent) =>
      setZ(clamp(base.s, base.x + (ev.clientX - sx), base.y + (ev.clientY - sy)))
    const up = () => {
      window.removeEventListener('mousemove', move)
      window.removeEventListener('mouseup', up)
    }
    window.addEventListener('mousemove', move)
    window.addEventListener('mouseup', up)
  }

  return (
    <div
      ref={box}
      className="relative flex h-full w-full touch-none select-none items-center justify-center overflow-hidden"
      onTouchStart={touchStart}
      onTouchMove={touchMove}
      onTouchEnd={touchEnd}
      onTouchCancel={touchEnd}
      onWheel={wheel}
      onMouseDown={mouseDown}
      onDoubleClick={() => (z.s > 1 ? reset() : zoomAt(2, 0, 0))}
    >
      <AttachmentImage
        src={src}
        alt={alt}
        draggable={false}
        fallbackClassName="!border-white/40 !text-white/70"
        style={{
          transform: `translate3d(${z.x}px, ${z.y}px, 0) scale(${z.s})`,
          cursor: z.s > 1 ? 'grab' : 'default',
        }}
        className="max-h-full max-w-full object-contain will-change-transform"
      />
      {z.s > 1 && (
        <button
          type="button"
          onClick={reset}
          className="absolute bottom-3 left-3 rounded-pill bg-black/55 px-2.5 py-1 text-2xs font-medium text-white/90 backdrop-blur"
        >
          {z.s.toFixed(1)}× · reset
        </button>
      )}
    </div>
  )
}

export function BrowserRunCard({
  taskNumber,
  meta,
}: {
  taskNumber: number | string
  meta?: Record<string, unknown>
}) {
  const run = runOfMeta(meta)
  const manifestName = String(meta?.manifest ?? (run ? `bw_${run}.json` : ''))
  const attachUrl = useCallback(
    (name: string) => `/api/tasks/${taskNumber}/attachments/${encodeURIComponent(name)}`,
    [taskNumber],
  )

  const [man, setMan] = useState<BwManifest | null>(null)
  const [failed, setFailed] = useState(false)
  const [idx, setIdx] = useState(0)
  const [follow, setFollow] = useState(true)
  const [playing, setPlaying] = useState(false)
  const followRef = useRef(follow)
  followRef.current = follow

  const frames = man?.frames ?? []
  // Wall-clock length of the whole run, for the collapsed summary line.
  const totalMs = frames.length > 1 && man
    ? Math.max(0, frames[frames.length - 1].t - man.started_at)
    : 0
  // LIVE / FINISHED / DIED comes from the SERVER (manifest + /proc). The recorder's own live flag can't say it was killed. Only when
  // the server has no answer (an older server) do we fall back to reading
  // the manifest, with the same labels.
  const snap = useBrowserRunState(taskNumber, run)
  const manifestLive = Boolean(
    man?.live && Date.now() - (man?.updated_at ?? 0) < STALE_MS,
  )
  const fallback: RunState | null = man
    ? {
        run,
        state: manifestLive ? 'live' : man.live ? 'stale' : 'finished',
        outcome: man.outcome ?? 'done',
        frames: frames.length,
        ended_at: man.ended_at ?? man.updated_at,
        last_activity_at: man.updated_at,
        age_secs: Math.max(0, (Date.now() - man.updated_at) / 1000),
        duration_ms: totalMs,
      }
    : null
  // Only when the server has SAID it has no answer (404): before its first
  // reply the card shows nothing rather than a manifest guess it might have
  // to take back ("No update since…" flashing into "Stopped").
  const st = snap.st ?? (snap.missing ? fallback : null)
  const isLive = st ? st.state === 'live' || st.state === 'idle' : false
  const now = useTick(st?.state === 'live')
  const view = st ? runStateView(st, snap.st ? snap.receivedAt : now, now) : null
  // A manifest from before outcomes existed has no field; that is a success.
  const runFailed = man?.outcome === 'failed'

  // COLLAPSED BY DEFAULT (a few runs at ~420px each buried
  // the conversation). Three rules, because "always collapsed" would hide the
  // two cases you actually want to see:
  //   * a LIVE run is open — watching it is the point while it happens
  //   * a FAILED run stays open, on its last frame — that is the one to look at
  //   * a finished, successful run collapses to a single summary line
  const [open, setOpen] = useState(false)
  const [touched, setTouched] = useState(false)   // the reader took control
  // A run we WATCHED live stays open when it ends ("if it's
  // not live anymore, then it's historical, just like a YouTube live video").
  // Without this the player slammed shut at the exact moment the run finished
  // — the collapse rule read the live flag flipping as "this is now an old
  // run" and took the video away from whoever was watching it.
  const [watchedLive, setWatchedLive] = useState(false)
  // Full screen. Escape exits, and the page behind it is
  // frozen so a pinch on the overlay can't scroll the thread underneath.
  const [full, setFull] = useState(false)
  useEffect(() => {
    if (isLive) setWatchedLive(true)
  }, [isLive])
  useEffect(() => {
    if (!full) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setFull(false) }
    const prev = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    window.addEventListener('keydown', onKey)
    return () => {
      document.body.style.overflow = prev
      window.removeEventListener('keydown', onKey)
    }
  }, [full])
  useEffect(() => {
    if (touched) return          // never fight a deliberate click
    setOpen(isLive || runFailed || watchedLive)
  }, [isLive, runFailed, watchedLive, touched])

  // Poll the manifest fast while live; slowly while a resume is plausible
  // (recent manifest — the next step of a sequence reuses this run); then stop.
  useEffect(() => {
    if (!manifestName) return
    let stopped = false
    let timer: number | undefined
    const tick = async () => {
      if (stopped) return
      let live = false
      let recent = false
      try {
        const res = await fetch(`${attachUrl(manifestName)}?t=${Date.now()}`, {
          credentials: 'include',
        })
        if (res.ok) {
          const m = (await res.json()) as BwManifest
          if (stopped) return
          setMan(m)
          setFailed(false)
          if (followRef.current && m.frames.length > 0) setIdx(m.frames.length - 1)
          live = Boolean(m.live && Date.now() - m.updated_at < STALE_MS)
          recent = Date.now() - m.updated_at < RESUME_WINDOW_MS
        } else if (res.status === 404) {
          setFailed(true)
        }
      } catch {
        /* transient — retry on next tick */
      }
      if (stopped) return
      if (live) timer = window.setTimeout(tick, POLL_MS)
      else if (recent) timer = window.setTimeout(tick, IDLE_POLL_MS)
    }
    void tick()
    return () => {
      stopped = true
      if (timer) window.clearTimeout(timer)
    }
  }, [manifestName, attachUrl])

  // Replay: advance frames on a fixed cadence.
  useEffect(() => {
    if (!playing) return
    const t = window.setInterval(() => {
      setIdx(i => {
        if (i + 1 < frames.length) return i + 1
        setPlaying(false)
        if (isLive) setFollow(true)
        return i
      })
    }, REPLAY_FRAME_MS)
    return () => window.clearInterval(t)
  }, [playing, frames.length, isLive])

  // Preload the next frame so replay/scrub doesn't flash.
  useEffect(() => {
    const next = frames[idx + 1]
    if (next) {
      const img = new Image()
      img.src = attachUrl(next.n)
    }
  }, [idx, frames, attachUrl])

  // A failed run opens on its last frame: the failing step is what you need.
  useEffect(() => {
    if (runFailed && frames.length > 0) setIdx(frames.length - 1)
  }, [runFailed, frames.length])

  const cur = frames[idx]
  const pageUrl = frameUrl(frames, idx, man?.url)
  const elapsed = cur && man ? Math.max(0, cur.t - man.started_at) : 0
  const activeNote = man?.notes
    ?.filter(n => cur && n.t <= cur.t + 200)
    .slice(-1)[0]

  const fmt = (ms: number) => {
    const s = Math.floor(ms / 1000)
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
  }

  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label={String(man?.title || meta?.title || 'Browser session')}
        className="ml-12 max-w-[38rem] overflow-hidden rounded-card border border-ink/15 bg-paper shadow-soft"
      >
        {/* header — also the collapse toggle. The summary lives HERE so the
            thread stays readable without expanding anything: outcome, step
            count and duration are the three things you'd expand to find. */}
        <div className="flex items-center border-b border-ink/10">
        <button
          type="button"
          onClick={() => { setTouched(true); setOpen(o => !o) }}
          aria-expanded={open}
          className="flex min-w-0 flex-1 items-center gap-2.5 px-4 py-2.5 text-left"
        >
          <span className={clsx('shrink-0', runFailed ? 'text-red' : 'text-blue')}>
            <Monitor size={18} weight="fill" />
          </span>
          <span className="min-w-0 flex-1">
            <span className="block truncate text-[13px] font-medium text-ink">
              {String(man?.title || meta?.title || 'Remote browser session')}
            </span>
            {/* The state line, open or collapsed: WHEN it ended, or that it
                is live right now — never a bare "Recorded". */}
            <span data-testid="run-state" className="block truncate text-2xs text-ink-soft">
              {view
                ? view.text
                : failed ? 'no recording' : 'starting…'}
              {/* Collapsed, the line also carries what you'd expand for:
                  step count, length (already in a finished run's "m:ss
                  replay"), and the failure reason. */}
              {!open && (
                <>
                  {frames.length > 0
                    ? ` · ${frames.length} step${frames.length === 1 ? '' : 's'}`
                    : ''}
                  {frames.length > 1 && st?.state !== 'finished' ? ` · ${fmt(totalMs)}` : ''}
                  {runFailed && man?.error ? ` · ${man.error}` : ''}
                </>
              )}
            </span>
          </span>
          {/* first/last thumbnails: enough to recognise the run at a glance */}
          {!open && frames.length > 1 && (
            <span className="flex shrink-0 items-center gap-1">
              {[frames[0], frames[frames.length - 1]].map((f, i) => (
                <AttachmentImage
                  key={i}
                  src={attachUrl(f.n)}
                  alt=""
                  className="h-7 w-11 rounded-sm border border-ink/10 object-cover"
                  compact
                  fallbackClassName="h-7 w-11 !rounded-sm"
                  draggable={false}
                />
              ))}
            </span>
          )}
          <CaretDown
            size={12}
            weight="bold"
            className={clsx('shrink-0 text-ink-muted transition-transform',
                            open && 'rotate-180')}
          />
          {view ? (
            <StateChip view={view} testId="run-chip" />
          ) : failed && !man ? (
            <span className="rounded-pill bg-bubble px-2 py-0.5 text-2xs font-medium text-ink-soft">
              Recording unavailable
            </span>
          ) : null}
        </button>
        {/* Collapsed, the header is all you see — the way out of Neo has to
            be here too, not only inside the player. */}
        {!open && pageUrl && (
          <span className="pr-3"><OpenOutside url={pageUrl} compact /></span>
        )}
        </div>

        {/* Everything below is the expanded player. Collapsed, the card is
            one line — the summary above carries what you'd expand for. */}
        {open && (<>
        {/* viewport */}
        <div className="relative flex min-h-[180px] items-center justify-center bg-ink/[0.92]">
          {cur ? (
            /* Tapping the recording opens it full screen.
               A plain <img> in the thread stays pinch-scrollable with the
               page; the zoom gesture belongs to the overlay, not here. */
            <button
              type="button"
              onClick={() => setFull(true)}
              aria-label="View recording full screen"
              className="group relative block w-full"
            >
              <AttachmentImage
                src={attachUrl(cur.n)}
                alt={`Browser frame ${idx + 1}`}
                className="block max-h-[420px] w-full object-contain"
                fallbackClassName="!border-white/40 !text-white/70"
                draggable={false}
              />
              <span className="absolute right-2 top-2 inline-flex items-center gap-1 rounded-pill bg-black/55 px-2 py-1 text-2xs font-medium text-white/90 opacity-0 backdrop-blur transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100">
                <ArrowsOut size={12} weight="bold" />
                Full screen
              </span>
            </button>
          ) : (
            <p className="py-16 text-2xs text-white/60">
              {failed ? 'No recording found for this run.' : 'Waiting for first frame…'}
            </p>
          )}
          {activeNote && cur && (
            <p className="absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/70 to-transparent px-3 pb-2 pt-6 text-[11px] font-medium text-white/90">
              {activeNote.label}
            </p>
          )}
        </div>

        {/* controls */}
        {frames.length > 0 && (
          <div className="space-y-1.5 px-3 py-2.5">
            <input
              type="range"
              min={0}
              max={Math.max(0, frames.length - 1)}
              value={idx}
              onChange={e => {
                setIdx(Number(e.target.value))
                setFollow(false)
                setPlaying(false)
              }}
              className="block w-full accent-blue"
              aria-label="Scrub recording"
            />
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => {
                  if (playing) {
                    setPlaying(false)
                  } else {
                    setFollow(false)
                    setIdx(i => (i >= frames.length - 1 ? 0 : i))
                    setPlaying(true)
                  }
                }}
                className="inline-flex items-center gap-1 rounded-pill bg-bubble px-2.5 py-1 text-2xs font-medium text-ink-soft transition-colors hover:text-ink"
              >
                {playing ? <Pause size={12} weight="fill" /> : <Play size={12} weight="fill" />}
                {playing ? 'Pause' : 'Replay'}
              </button>
              {isLive && !follow && (
                <button
                  type="button"
                  onClick={() => {
                    setPlaying(false)
                    setFollow(true)
                    setIdx(frames.length - 1)
                  }}
                  className="inline-flex items-center gap-1 rounded-pill bg-red/10 px-2.5 py-1 text-2xs font-semibold text-red transition-colors hover:bg-red/20"
                >
                  <Broadcast size={12} weight="bold" />
                  Jump to live
                </button>
              )}
              <span className="ml-auto text-2xs tabular-nums text-ink-soft">
                {fmt(elapsed)} · frame {idx + 1}/{frames.length}
              </span>
              {pageUrl && <OpenOutside url={pageUrl} />}
              {man?.video && (
                <a
                  href={`${attachUrl(man.video)}?download=1`}
                  className="inline-flex items-center gap-1 rounded-pill bg-bubble px-2.5 py-1 text-2xs font-medium text-ink-soft transition-colors hover:text-ink"
                >
                  <DownloadSimple size={12} weight="bold" />
                  Video
                </a>
              )}
            </div>
          </div>
        )}
      </>)}
      </article>

      {/* FULL SCREEN — the same frames, the whole viewport, pinch to zoom. */}
      {full && cur && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={`${String(man?.title || meta?.title || 'Browser session')} — full screen`}
          className="fixed inset-0 z-50 flex flex-col bg-black"
        >
          <div className="flex shrink-0 items-center gap-2 px-4 py-3 text-white">
            <Monitor size={16} weight="fill" className={runFailed ? 'text-red' : 'text-blue'} />
            <span className="min-w-0 flex-1 truncate text-[13px] font-medium">
              {String(man?.title || meta?.title || 'Remote browser session')}
            </span>
            {activeNote && (
              <span className="hidden min-w-0 max-w-[40%] truncate text-2xs text-white/70 sm:block">
                {activeNote.label}
              </span>
            )}
            {pageUrl && <OpenOutside url={pageUrl} dark />}
            <button
              type="button"
              onClick={() => setFull(false)}
              className="inline-flex shrink-0 items-center gap-1 rounded-pill bg-white/10 px-3 py-1.5 text-2xs font-medium text-white/90 transition-colors hover:bg-white/20"
            >
              <X size={12} weight="bold" />
              Exit full screen
            </button>
          </div>

          <div className="min-h-0 flex-1">
            <ZoomableFrame src={attachUrl(cur.n)} alt={`Browser frame ${idx + 1}`} />
          </div>

          {frames.length > 0 && (
            <div className="shrink-0 space-y-1.5 px-4 pb-[max(0.75rem,env(safe-area-inset-bottom))] pt-2">
              <input
                type="range"
                min={0}
                max={Math.max(0, frames.length - 1)}
                value={idx}
                onChange={e => {
                  setIdx(Number(e.target.value))
                  setFollow(false)
                  setPlaying(false)
                }}
                className="block w-full accent-blue"
                aria-label="Scrub recording"
              />
              <div className="flex items-center gap-2 text-white/80">
                <button
                  type="button"
                  onClick={() => {
                    if (playing) {
                      setPlaying(false)
                    } else {
                      setFollow(false)
                      setIdx(i => (i >= frames.length - 1 ? 0 : i))
                      setPlaying(true)
                    }
                  }}
                  className="inline-flex items-center gap-1 rounded-pill bg-white/10 px-2.5 py-1 text-2xs font-medium transition-colors hover:bg-white/20"
                >
                  {playing ? <Pause size={12} weight="fill" /> : <Play size={12} weight="fill" />}
                  {playing ? 'Pause' : 'Replay'}
                </button>
                {isLive && !follow && (
                  <button
                    type="button"
                    onClick={() => {
                      setPlaying(false)
                      setFollow(true)
                      setIdx(frames.length - 1)
                    }}
                    className="inline-flex items-center gap-1 rounded-pill bg-red/20 px-2.5 py-1 text-2xs font-semibold text-red transition-colors hover:bg-red/30"
                  >
                    <Broadcast size={12} weight="bold" />
                    Jump to live
                  </button>
                )}
                <span className="ml-auto text-2xs tabular-nums">
                  {fmt(elapsed)} · frame {idx + 1}/{frames.length}
                </span>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  )
}
