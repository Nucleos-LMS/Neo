import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { ArrowBendUpLeft } from '@phosphor-icons/react'
import { getNotifications, type Msg, type TaskSummary } from '../lib/api'
import { useHandsFree } from '../lib/handsFree'
import type { Speakable } from '../lib/speakable'
import { newAlerts, shouldPollAlerts, threadAlertsSetting } from '../lib/threadAlerts'
import { takeArrival } from '../lib/voiceCarry'
import { arrivalSpeech } from '../lib/voiceNav'
import {
  AUTO_NAV_REPLY_MS, askSpeech, autoNavDone, autoNavKey, claimAutoNav, navCardTarget,
  shouldAutoNav, stepAutoNav, trackFresh,
} from '../lib/navCard'
import { voiceTrace } from '../lib/voiceRecorder'
import type { PendingAutoNav } from '../lib/threadNav'
import { ThreadCard } from './live/ThreadCard'
import { isOwnerMsg } from '../lib/legacyNames'

const ALERT_POLL_MS = 15_000
const AUTO_NAV_TICK_MS = 200

function sessionStore(): Storage | null {
  try { return window.sessionStorage } catch { return null }
}

/**
 * The parts of cross-thread hands-free that need the live session, so they
 * sit INSIDE HandsFreeProvider (like CallAutoStart):
 *
 *  - Arrival: ANY carried jump landed here (a spoken one, a card's Go, a
 *    confirmed card offer — all go through useVoiceThreads.go and
 *    lib/voiceCarry). Once the thread has loaded, resume listening with the
 *    whole loaded backlog marked as already spoken (hf.arrive), say ONE line
 *    — "Now in task N, <title>. Want me to read the last message?" — and
 *    listen. Never auto-read history (arriving in 2294 started
 *    reading a 20-paragraph August message, silently, in barge mode).
 *  - Alerts: while the session runs and the setting is on, watch the bell's
 *    feed for replies/cards in your OTHER threads and queue one line each.
 *  - Navigation cards (lib/navCard): a thread card with `navigate: true` that
 *    ARRIVES while the session runs is OFFERED, never followed on its own:
 *    once Neo has finished reading (or was barged) and you are not talking,
 *    it asks "Task N, <title>. Jump there?" — yes goes, no / stay / cancel
 *    says "Okay, staying." (useVoiceThreads.onNavAnswer). Once per card.
 */
export function VoiceThreadBridge({
  taskNumber,
  ready,
  addItems,
  loadTasks,
  messages,
  autoNav,
  setAutoNav,
}: {
  taskNumber: number
  /** The thread's messages have loaded (so listen-first marks them read). */
  ready: boolean
  addItems: (items: Speakable[]) => void
  loadTasks: () => Promise<TaskSummary[] | null>
  /** The thread's rows, for spotting navigation cards as they arrive. */
  messages?: readonly Msg[]
  autoNav?: PendingAutoNav | null
  setAutoNav?: (v: PendingAutoNav | null) => void
}) {
  const hf = useHandsFree()
  // Taken once, at mount: the hand-off is single-use and short-lived.
  const [arrival] = useState(() => takeArrival(taskNumber))
  const resumedRef = useRef(false)

  useEffect(() => {
    if (!arrival || resumedRef.current || !ready || !hf || hf.active) return
    resumedRef.current = true
    // Mark everything this thread already holds as heard: an arrival is a
    // fresh start here, not a cue to read the backlog. (`arrive` takes the
    // items it is given, not a ref the provider publishes later.)
    if (hf.arrive) hf.arrive()
    else hf.startListening()
    let live = true
    void loadTasks().then(tasks => {
      if (!live) return
      const t = tasks?.find(x => x.task_number === taskNumber) ?? null
      const hasLast = !!messages?.some(m => (m.kind === 'message' || m.kind === 'draft') && !isOwnerMsg(m))
      addItems([{ id: `voice-say-arrive-${taskNumber}-${Date.now()}`, text: arrivalSpeech(t, taskNumber, hasLast) }])
      if (hasLast) hf.offerReadLast?.()
    })
    return () => { live = false }
  }, [arrival, ready, hf, taskNumber, addItems, loadTasks])

  const active = !!hf?.active

  // ---- navigation cards ----------------------------------------------------
  // Fresh-vs-history: the first loaded page is the baseline; only rows that
  // show up after it (and are recent) can auto-navigate.
  const seenRef = useRef<Set<Msg['id']> | null>(null)
  const titlesRef = useRef<Map<string, string>>(new Map())
  useEffect(() => {
    if (!ready || !messages) return
    const { seen, fresh } = trackFresh(seenRef.current, messages, Date.now())
    seenRef.current = seen
    if (!fresh.length || !setAutoNav) return
    const store = sessionStore()
    // The newest navigation card wins; older ones in the same batch are moot.
    for (let i = fresh.length - 1; i >= 0; i--) {
      const m = fresh[i]
      if (m.kind !== 'draft') continue
      const target = navCardTarget(m.draft_meta, taskNumber)
      if (target == null) continue
      const key = autoNavKey(taskNumber, m)
      if (!shouldAutoNav({ target, handsFree: active, fresh: true, done: autoNavDone(store, key) })) return
      claimAutoNav(store, key)
      const title = (m.draft_meta as { title?: unknown } | undefined)?.title
      titlesRef.current.set(key, typeof title === 'string' ? title : '')
      voiceTrace('nav_card_armed', { to: target, key })
      // Silent until Neo is done reading: the offer is asked by the tick below.
      setAutoNav({ key, target, phase: 'armed' })
      return
    }
  }, [ready, messages, taskNumber, active, setAutoNav, addItems])

  // The wait before the offer. Everything it reads goes through refs, and
  // its clock lives in a ref keyed by the card — a re-render (new callback
  // identities, a new message page) must never restart it or ask twice.
  const liveRef = useRef({ hf, setAutoNav, addItems })
  useEffect(() => { liveRef.current = { hf, setAutoNav, addItems } })
  const clockRef = useRef<{ key: string; phase: string; at: number; quietSince: number | null } | null>(null)
  const armedKey = autoNav?.key ?? null
  const armedPhase = autoNav?.phase ?? null
  const armedTarget = autoNav?.target ?? null
  useEffect(() => {
    if (armedKey == null || armedTarget == null || armedPhase == null) return
    const c = clockRef.current
    if (!c || c.key !== armedKey || c.phase !== armedPhase) {
      clockRef.current = { key: armedKey, phase: armedPhase, at: Date.now(), quietSince: null }
    }
    const id = window.setInterval(() => {
      const clock = clockRef.current
      const { hf: h, setAutoNav: set, addItems: add } = liveRef.current
      if (!clock || !set) return
      const now = Date.now()
      if (armedPhase !== 'armed') {
        // Asked "Jump there?" ('ask') or held: only a spoken yes
        // (useVoiceThreads) follows it now, within the answer window.
        if (!h?.active || now - clock.at >= AUTO_NAV_REPLY_MS) {
          window.clearInterval(id)
          set(null)
        }
        return
      }
      const speaking = h?.state === 'speaking' || h?.state === 'starting'
      const userTalking = !!h && (!!h.hearing || (h.pending ?? 0) > 0 || h.state === 'transcribing' || !!h.interim.trim())
      // Quiet means NOBODY is talking: the offer waits a beat after either stops.
      if (speaking || userTalking) clock.quietSince = null
      else if (clock.quietSince == null) clock.quietSince = now
      const step = stepAutoNav({
        now,
        quietSince: clock.quietSince,
        view: { active: !!h?.active, speaking, userTalking },
      })
      if (step === 'wait') return
      // Terminal: stop ticking NOW, not when React gets round to re-rendering.
      window.clearInterval(id)
      if (step === 'ask') {
        voiceTrace('nav_ask', { to: armedTarget, via: 'card' })
        set({ key: armedKey, target: armedTarget, phase: 'ask' })
        add([{ id: `voice-say-ask-${armedKey}`, text: askSpeech(armedTarget, titlesRef.current.get(armedKey)) }])
        return
      }
      set(null)
    }, AUTO_NAV_TICK_MS)
    return () => window.clearInterval(id)
  }, [armedKey, armedPhase, armedTarget])

  useEffect(() => {
    if (!shouldPollAlerts({ active, setting: threadAlertsSetting() })) return
    let sinceId: number | null = null
    let stopped = false
    const tick = async () => {
      if (document.visibilityState === 'hidden') return
      try {
        // The full feed (the server default is unread-only): a new row is
        // announced even if another tab already marked it read.
        const r = await getNotifications(30, undefined, { state: 'all' })
        if (stopped) return
        // Re-checked each tick: flipping the setting off mid-session stops it.
        if (!threadAlertsSetting()) return
        const scan = newAlerts(r.notifications, { sinceId, current: taskNumber })
        sinceId = scan.maxId
        addItems(scan.alerts)
      } catch { /* the next tick tries again */ }
    }
    void tick()
    const id = window.setInterval(() => { void tick() }, ALERT_POLL_MS)
    return () => {
      stopped = true
      window.clearInterval(id)
    }
  }, [active, taskNumber, addItems])

  return null
}

/** "Switched from #3741" — shown after a voice switch. Tapping it goes back;
 *  if hands-free is running it keeps running (a voice-style carried switch),
 *  otherwise it is a plain link and never turns hands-free on. */
export function SwitchedFromLink({ from, go }: { from: number | null; go: (to: number) => void }) {
  const hf = useHandsFree()
  const navigate = useNavigate()
  if (from == null) return null
  return (
    <div className="flex justify-center px-3 pb-1">
      <button
        type="button"
        onClick={() => {
          if (hf?.active) go(from)
          else navigate(`/tasks/${from}`)
        }}
        className="inline-flex items-center gap-1 rounded-pill bg-bubble px-2.5 py-1 text-[12px] text-ink-soft hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
        aria-label={`Back to task ${from}`}
      >
        <ArrowBendUpLeft size={12} weight="bold" />
        Switched from #{from}
      </button>
    </div>
  )
}

/**
 * The jump hands-free is asking about ("Task N, …. Jump there?"), as the
 * ordinary navigation thread card — shown HERE, locally, without a model
 * turn (the fast lane, hooks/useVoiceThreads). Its Go button and spoken
 * "yes" take the same voice-switch path; "cancel" or any other words take
 * it away again.
 */
export function JumpAskCard({ card, taskNumber }: {
  card: { key: string; task: number; title: string } | null
  taskNumber: number
}) {
  if (!card) return null
  return (
    <div className="px-3 pb-2" data-jump-ask={card.task}>
      <ThreadCard
        key={card.key}
        meta={{ type: 'thread', task: card.task, navigate: true, note: 'Jump there? Say yes, or cancel.' }}
        hubTaskNumber={taskNumber}
      />
    </div>
  )
}
