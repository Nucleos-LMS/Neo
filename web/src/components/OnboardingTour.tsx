import { useCallback, useEffect, useRef, useState, type CSSProperties } from 'react'
import { createPortal } from 'react-dom'
import { useLocation, useNavigate } from 'react-router-dom'
import { PaperPlaneTilt, PlugsConnected, EnvelopeSimple } from '@phosphor-icons/react'
import { getMe, getSettings, updateSettings, createTask, postMessage } from '../lib/api'
import { AccentButton } from './ui'

/**
 * First-login onboarding tour. A full-screen dimmed overlay with spotlight
 * cutouts + labeled arrows pointing at the real controls, walking a new user
 * through: Home → creating a task → a live sample task (type / attach /
 * speak) → how approval cards work → Connections → Skills. Shows once per
 * PERSON: how they left it is a user setting (`onboarding_tour`), so Skip
 * holds on every device and a second person on this browser still gets it.
 * Replayable from Settings via TOUR_REPLAY_EVENT.
 *
 * TWO RULES:
 *  1. A DEEP LINK IS NEVER REDIRECTED. On a fresh device every link to a
 *     thread landed on Home, because step 0 routes to '/'. The tour now only
 *     auto-starts when the person is already on Home; a deep link waits until
 *     they open Home themselves.
 *  2. NO CONTENT WITHOUT A TAP. Reaching the "Your first task" step must never
 *     create a task or post a message in the person's name. The sample task
 *     is an explicit "Start a sample task" button; Next just teaches from
 *     the task list.
 */

/** Whose tour this browser saw: "user:<email>". Older builds stored a bare
 *  "done" / "skipped" with no name; that counts for whoever is signed in. */
const DONE_KEY = 'echo:onboarding-tour:v1'
export const TOUR_REPLAY_EVENT = 'echo:replay-tour'

/** Seeds the sample task so Neo introduces itself while the tour finishes. */
const INTRO_PROMPT =
  "Hi Neo — I'm brand new here. Introduce yourself: what kinds of things can you take off my plate, and what should I try first?"

type Callout = {
  target: string
  label?: string
  /** Force the label pill above/below the target (default: auto by space). */
  side?: 'above' | 'below'
}

type Step = {
  /** Route for this step; 'SAMPLE_TASK' → the sample thread the person
   *  asked for, else the task list. */
  path: string
  /** Shown instead of `body` until the person taps "Start a sample task". */
  bodyNoSample?: string
  /** Offer the "Start a sample task" button on this step. */
  offerSample?: boolean
  callouts?: Callout[]
  title: string
  body: string
  examples?: string[]
  demo?: 'cards'
  place?: 'center' | 'top' | 'near'
}

const STEPS: Step[] = [
  {
    path: '/',
    place: 'center',
    title: 'Welcome to Neo',
    body: "Neo is your AI chief of staff — it drafts email, schedules meetings, and runs work across your tools. Nothing goes out without your approval. Here's a quick tour.",
  },
  {
    path: '/',
    place: 'near',
    callouts: [{ target: '[data-tour="home-hero"]' }],
    title: 'Home is your day at a glance',
    body: "Everything lands here — what Neo is working on, drafts waiting for your OK, triage, and today's meetings.",
  },
  {
    path: '/tasks',
    place: 'center',
    callouts: [{ target: '[aria-label="New conversation"]', label: 'Click here to start a task', side: 'below' }],
    title: 'Ask Neo for anything',
    body: 'Every request becomes a task. You can ask Neo to:',
    examples: [
      'Draft a reply to my latest email',
      'Find 30 minutes with Sarah next week',
      'Summarize my unread threads and flag what needs me',
      "Prep me for tomorrow's meetings",
    ],
  },
  {
    path: 'SAMPLE_TASK',
    place: 'top',
    callouts: [
      // 'below' keeps the pills clear of the top-placed card while the thread
      // is short; the geometry auto-flips them above once the composer sits
      // near the bottom.
      { target: '#composer', label: 'Type here to talk to Neo', side: 'below' },
      { target: '[aria-label="Attach a file"]', label: 'Attach files', side: 'below' },
      { target: '[aria-label="Record a voice message"]', label: 'Click to speak', side: 'below' },
    ],
    title: 'Your first task',
    body: "Neo is writing its introduction in your sample task. Talk to it like a person: type, attach files, or just speak.",
    bodyNoSample: 'Talk to Neo like a person: type, attach files, or just speak. Want to try it? Start a sample task and Neo will introduce itself.',
    offerSample: true,
  },
  {
    path: 'SAMPLE_TASK',
    place: 'center',
    demo: 'cards',
    title: 'Neo works in cards',
    body: 'When Neo drafts something or needs access, it shows a card in the thread. Drafts never send until you tap Send — and if Neo needs an app, connecting is one tap.',
  },
  {
    path: '/apps',
    place: 'near',
    callouts: [{ target: '[data-tour="nav-apps"]' }],
    title: 'Apps',
    body: 'Your connected tools and Neo apps live here — tap Add app to connect your email, calendar, and tools. The more Neo can reach, the more it can take off your plate — start with your inbox and calendar.',
  },
  {
    path: '/skills',
    place: 'near',
    callouts: [{ target: '[data-tour="nav-apps"]' }],
    title: 'Skills',
    body: "Skills are what Neo has learned about working with you — your tone, your preferences, your routines. They grow as you work together. That's the tour — go say hi to Neo.",
  },
]

type Box = { top: number; left: number; width: number; height: number }

const clamp = (n: number, lo: number, hi: number) => Math.min(Math.max(n, lo), hi)

/** Static miniature of the two card types Neo uses in threads. */
function DemoCards() {
  return (
    <div className="mt-3 space-y-2.5">
      <div className="rounded-xl border border-line bg-surface p-3">
        <p className="flex items-center gap-1.5 text-2xs font-medium uppercase tracking-wide text-ink-muted">
          <EnvelopeSimple size={12} weight="duotone" /> Email draft
        </p>
        <p className="mt-1 text-[13px] font-medium text-ink">To: jordan@acme.com · Re: Proposal</p>
        <p className="mt-0.5 line-clamp-2 text-[12px] leading-relaxed text-ink-soft">
          Hi Jordan — updated proposal attached. I folded in the pricing changes we discussed…
        </p>
        <div className="mt-2 flex gap-1.5" aria-hidden="true">
          <span className="inline-flex items-center gap-1 rounded-pill bg-blue px-2.5 py-1 text-2xs font-semibold text-on-blue">
            <PaperPlaneTilt size={11} weight="fill" /> Send
          </span>
          <span className="rounded-pill border border-line px-2.5 py-1 text-2xs font-medium text-ink-soft">Edit</span>
          <span className="rounded-pill border border-line px-2.5 py-1 text-2xs font-medium text-ink-soft">Discard</span>
        </div>
      </div>
      <div className="rounded-xl border border-line bg-surface p-3">
        <p className="flex items-center gap-1.5 text-2xs font-medium uppercase tracking-wide text-ink-muted">
          <PlugsConnected size={12} weight="duotone" /> Connect an app
        </p>
        <p className="mt-1 text-[13px] text-ink-soft">
          Neo needs your calendar to check availability.
        </p>
        <div className="mt-2" aria-hidden="true">
          <span className="rounded-pill bg-ink px-2.5 py-1 text-2xs font-semibold text-paper">Connect Google Calendar</span>
        </div>
      </div>
    </div>
  )
}

export function OnboardingTour() {
  const [step, setStep] = useState<number | null>(null)
  const [boxes, setBoxes] = useState<(Box | null)[]>([])
  // Sample-thread task number; -1 = creation failed (fall back gracefully).
  const [sampleTask, setSampleTask] = useState<number | null>(null)
  // The person tapped "Start a sample task" — the ONLY thing that creates one.
  const [wantSample, setWantSample] = useState(false)
  const creatingRef = useRef(false)
  // Which step the tour has already routed (or settled) onto. Once set for
  // the current step, a pathname mismatch means the USER navigated — never
  // navigate them back.
  const routedRef = useRef<number | null>(null)
  const navigate = useNavigate()
  const location = useLocation()

  // Start on first login: session confirmed via /api/me (a 401 redirects to
  // /login and never resolves, so the tour can't flash over the bounce).
  // Only ON HOME: opened from a deep link, the tour waits rather than
  // dragging the person off the thread they came to see.
  const onHome = location.pathname === '/'
  const startedRef = useRef(false)
  const emailRef = useRef('')
  useEffect(() => {
    if (!onHome || startedRef.current) return
    startedRef.current = true
    let cancelled = false
    let settled = false
    ;(async () => {
      const me = await getMe()
      emailRef.current = me.email
      const mine = `user:${me.email}`
      const local = localStorage.getItem(DONE_KEY)
      if (local === mine) return
      const seen = (await getSettings()).settings.onboarding_tour
      if (seen) {
        localStorage.setItem(DONE_KEY, mine)
      } else if (local && !local.startsWith('user:')) {
        // Left the tour on an older build: carry it over to the account.
        await updateSettings({ onboarding_tour: local === 'done' ? 'done' : 'skipped' })
        localStorage.setItem(DONE_KEY, mine)
      } else if (!cancelled) {
        setStep(0)
      }
    })().then(() => {
      settled = !cancelled
    }).catch(() => {
      // Unknown is not "new": show nothing, ask again next time on Home.
      startedRef.current = false
    })
    return () => {
      cancelled = true
      if (!settled) startedRef.current = false
    }
  }, [onHome])

  /** Remember how this person left the tour, on the server first of all. */
  const remember = useCallback((how: 'done' | 'skipped') => {
    updateSettings({ onboarding_tour: how }).then(() => {
      // Only once the server has it: a failed save is asked again next visit.
      if (emailRef.current) localStorage.setItem(DONE_KEY, `user:${emailRef.current}`)
    }).catch(() => {})
  }, [])

  // Settings "Replay tour" hook.
  useEffect(() => {
    const onReplay = () => {
      routedRef.current = null
      setBoxes([])
      setStep(0)
    }
    window.addEventListener(TOUR_REPLAY_EVENT, onReplay)
    return () => window.removeEventListener(TOUR_REPLAY_EVENT, onReplay)
  }, [])

  const stepPath = useCallback(
    (s: Step): string | null => {
      if (s.path !== 'SAMPLE_TASK') return s.path
      if (sampleTask == null) return wantSample ? null : '/tasks' // being created / not asked for
      if (sampleTask === -1) return '/tasks' // creation failed → teach from the list
      return `/tasks/${sampleTask}`
    },
    [sampleTask, wantSample],
  )

  // Per-step: create the sample task if needed, route there, then find and
  // track every callout target on the page.
  useEffect(() => {
    if (step == null) return
    const s = STEPS[step]

    if (s.path === 'SAMPLE_TASK' && sampleTask == null && wantSample) {
      if (creatingRef.current) return
      creatingRef.current = true
      let cancelled = false
      ;(async () => {
        try {
          const { task_number } = await createTask()
          await postMessage(task_number, INTRO_PROMPT).catch(() => {})
          if (!cancelled) setSampleTask(task_number)
        } catch {
          if (!cancelled) setSampleTask(-1)
        } finally {
          creatingRef.current = false
        }
      })()
      return () => {
        cancelled = true
      }
    }

    const path = stepPath(s)
    if (path == null) return
    if (location.pathname !== path) {
      if (routedRef.current === step) {
        // The user navigated on their own — e.g. clicked the spotlighted
        // "New conversation" button this very step points at. Forcing them
        // back here unmounted the fresh task page, whose empty-thread
        // cleanup then auto-deleted the task (Jordan's "glitch on tasks").
        // They've taken over: close the tour where they are.
        remember('skipped')
        setStep(null)
        setBoxes([])
        return
      }
      routedRef.current = step
      navigate(path)
      return // effect re-runs once the location updates
    }
    routedRef.current = step
    const callouts = s.callouts ?? []
    if (callouts.length === 0) {
      setBoxes([])
      return
    }
    let els: (Element | null)[] = callouts.map(() => null)
    let timer = 0
    let tries = 0
    const measure = () => {
      setBoxes(
        els.map(el => {
          if (!el || !el.isConnected) return null
          const r = el.getBoundingClientRect()
          return { top: r.top, left: r.left, width: r.width, height: r.height }
        }),
      )
    }
    const find = () => {
      els = callouts.map(c => document.querySelector(c.target))
      if (els.every(Boolean) || ++tries >= 60) {
        els[0]?.scrollIntoView({ block: 'nearest' })
        measure()
      } else {
        timer = window.setTimeout(find, 50) // page/data still rendering
      }
    }
    find()
    const onShift = () => measure()
    window.addEventListener('resize', onShift)
    window.addEventListener('scroll', onShift, true)
    // Streaming replies (the sample task) grow the layout without firing
    // resize/scroll, drifting the spotlight off its targets — re-measure on
    // an interval too.
    const tick = window.setInterval(measure, 400)
    return () => {
      window.clearTimeout(timer)
      window.clearInterval(tick)
      window.removeEventListener('resize', onShift)
      window.removeEventListener('scroll', onShift, true)
    }
  }, [step, location.pathname, navigate, sampleTask, stepPath, wantSample, remember])

  const end = useCallback(
    (done: boolean) => {
      remember(done ? 'done' : 'skipped')
      setStep(null)
      setBoxes([])
      // Land in the sample thread so the first real action is one keystroke
      // away. Skip (or no sample) leaves the person where they are.
      if (done && sampleTask != null && sampleTask > 0) navigate(`/tasks/${sampleTask}`)
    },
    [navigate, sampleTask, remember],
  )

  // Esc skips.
  useEffect(() => {
    if (step == null) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') end(false)
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [step, end])

  if (step == null) return null

  const s = STEPS[step]
  const last = step === STEPS.length - 1
  const callouts = s.callouts ?? []
  const vw = window.innerWidth
  const vh = window.innerHeight

  // Resolved callout geometry: hole + label pill position + arrow endpoints.
  const marks = callouts
    .map((c, i) => {
      const b = boxes[i]
      if (!b || b.width <= 0) return null
      const cx = b.left + b.width / 2
      // side is a preference — flip when it would run off-screen (a 'below'
      // label under a bottom-pinned composer, an 'above' label under the header).
      const above =
        c.side === 'above'
          ? b.top - 96 > 0
          : c.side === 'below'
            ? b.top + b.height + 96 > vh
            : b.top + b.height + 96 > vh
      const labelY = above ? b.top - 58 : b.top + b.height + 46
      return {
        box: b,
        target: c.target,
        label: c.label,
        cx: clamp(cx, 80, vw - 80),
        labelY,
        arrow: {
          x1: clamp(cx, 80, vw - 80),
          y1: above ? labelY + 26 : labelY - 2,
          x2: cx,
          y2: above ? b.top - 8 : b.top + b.height + 8,
        },
      }
    })
    .filter((m): m is NonNullable<typeof m> => m != null)

  const cardW = Math.min(s.demo || s.examples ? 400 : 344, vw - 24)
  let cardStyle: CSSProperties
  const first = marks[0]
  if (s.place === 'center' || (s.place !== 'top' && !first)) {
    cardStyle = { top: '50%', left: '50%', transform: 'translate(-50%, -50%)', width: cardW }
  } else if (s.place === 'top' || !first) {
    cardStyle = { top: 24, left: '50%', transform: 'translateX(-50%)', width: cardW }
  } else {
    const EST_H = 230
    const b = first.box
    const below = b.top + b.height + (first.label ? 96 : 18)
    const top = below + EST_H > vh - 12 ? Math.max(12, b.top - EST_H - 18) : below
    const left = clamp(b.left + b.width / 2 - cardW / 2, 12, vw - cardW - 12)
    cardStyle = { top, left, width: cardW }
  }

  return createPortal(
    <div className="fixed inset-0 z-[200]" role="dialog" aria-modal="true" aria-label="Neo tour">
      {/* Dim layer with a cutout per callout target, plus rings + arrows. */}
      <svg className="absolute inset-0 h-full w-full" width={vw} height={vh} aria-hidden="true">
        <defs>
          <mask id="tour-mask">
            <rect width="100%" height="100%" fill="white" />
            {marks.map((m, i) => (
              <rect
                key={i}
                x={m.box.left - 6}
                y={m.box.top - 6}
                width={m.box.width + 12}
                height={m.box.height + 12}
                rx={14}
                fill="black"
              />
            ))}
          </mask>
          <marker id="tour-arrowhead" markerWidth="7" markerHeight="7" refX="5" refY="3.5" orient="auto">
            <path d="M0,0 L7,3.5 L0,7 Z" fill="white" />
          </marker>
        </defs>
        <rect width="100%" height="100%" fill="rgba(0,0,0,0.58)" mask="url(#tour-mask)" />
        {marks.map((m, i) => (
          <rect
            key={i}
            x={m.box.left - 6}
            y={m.box.top - 6}
            width={m.box.width + 12}
            height={m.box.height + 12}
            rx={14}
            fill="none"
            stroke="rgba(255,255,255,0.75)"
            strokeWidth={2}
            // The label says "Click here" and this overlay is on top, so the
            // tap has to be handed to the real control underneath.
            {...(m.label && {
              pointerEvents: 'all',
              className: 'cursor-pointer',
              onClick: () => {
                const el = document.querySelector<HTMLElement>(m.target)
                el?.focus()
                el?.click()
              },
            })}
          />
        ))}
        {marks
          .filter(m => m.label)
          .map((m, i) => (
            <path
              key={i}
              d={`M ${m.arrow.x1} ${m.arrow.y1} Q ${m.arrow.x1 + (m.arrow.x2 - m.arrow.x1) / 2 + 14} ${
                (m.arrow.y1 + m.arrow.y2) / 2
              } ${m.arrow.x2} ${m.arrow.y2}`}
              fill="none"
              stroke="white"
              strokeWidth={2}
              strokeDasharray="1 5"
              strokeLinecap="round"
              markerEnd="url(#tour-arrowhead)"
            />
          ))}
      </svg>

      {/* Label pills for each arrow. */}
      {marks
        .filter(m => m.label)
        .map((m, i) => (
          <span
            key={i}
            className="absolute -translate-x-1/2 whitespace-nowrap rounded-pill bg-paper px-3 py-1 text-[13px] font-semibold text-ink shadow-lift"
            style={{ top: m.labelY, left: m.cx }}
          >
            {m.label}
          </span>
        ))}

      <div
        className="absolute overflow-hidden rounded-2xl border border-line bg-paper p-4 shadow-lift"
        style={cardStyle}
      >
        <div
          aria-hidden="true"
          className="absolute inset-x-0 top-0 h-1"
          style={{ backgroundImage: 'var(--color-stripe)' }}
        />
        <p className="text-2xs font-medium uppercase tracking-wide text-ink-muted">
          {step + 1} of {STEPS.length}
        </p>
        <h2 className="mt-1.5 text-[17px] font-semibold leading-snug text-ink">{s.title}</h2>
        <p className="mt-1.5 text-[13px] leading-relaxed text-ink-soft">
          {s.bodyNoSample && !(sampleTask != null && sampleTask > 0) && !wantSample ? s.bodyNoSample : s.body}
        </p>
        {s.offerSample && sampleTask == null && !wantSample && (
          <button
            type="button"
            data-testid="tour-start-sample"
            onClick={() => {
              routedRef.current = null // the sample thread is a tour move, not the person leaving
              setWantSample(true)
            }}
            className="mt-2.5 rounded-pill border border-line px-3 py-1.5 text-[13px] font-medium text-ink transition-colors hover:bg-canvas"
          >
            Start a sample task
          </button>
        )}
        {s.examples && (
          <ul className="mt-2.5 space-y-1.5">
            {s.examples.map(x => (
              <li
                key={x}
                className="rounded-pill border border-line bg-canvas px-3 py-1.5 text-[13px] text-ink-soft"
              >
                “{x}”
              </li>
            ))}
          </ul>
        )}
        {s.demo === 'cards' && <DemoCards />}

        <div className="mt-4 flex items-center gap-2">
          <div className="flex items-center gap-1.5" aria-hidden="true">
            {STEPS.map((_, i) => (
              <span
                key={i}
                className={
                  'h-1.5 rounded-full transition-all ' +
                  (i === step ? 'w-4 bg-ink' : 'w-1.5 bg-line')
                }
              />
            ))}
          </div>
          <button
            type="button"
            onClick={() => end(false)}
            className="ml-auto rounded-pill px-2 py-1 text-[13px] font-medium text-ink-muted transition-colors hover:text-ink"
          >
            Skip
          </button>
          {step > 0 && (
            <button
              type="button"
              onClick={() => setStep(step - 1)}
              className="rounded-pill border border-line px-3 py-1.5 text-[13px] font-medium text-ink-soft transition-colors hover:text-ink"
            >
              Back
            </button>
          )}
          <AccentButton size="md" className="px-3.5" onClick={() => (last ? end(true) : setStep(step + 1))}>
            {last ? 'Say hi to Neo' : 'Next'}
          </AccentButton>
        </div>
      </div>
    </div>,
    document.body,
  )
}
