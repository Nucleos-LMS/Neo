import { useCallback, useEffect, useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { getTasks, getThreadCard, getVoiceOpenCards, postHandsFreeIntent, type HandsFreeIntent, type Msg, type TaskSummary } from '../lib/api'
import type { Speakable } from '../lib/speakable'
import { decideNav, hasNavCue, parseNavCommand, speakChoices } from '../lib/voiceNav'
import { isEverywhereList, openCards, speakListEverywhere } from '../lib/voiceCards'
import { requestCarry } from '../lib/voiceCarry'
import { AUTO_NAV_FRESH_MS, AUTO_NAV_REPLY_MS, askSpeech, classifyNavReply, isDeicticGo } from '../lib/navCard'
import type { PendingAutoNav } from '../lib/threadNav'
import { voiceTrace, voiceRec } from '../lib/voiceRecorder'

/** How long a numbered list Neo read out stays pickable ("number 2"). */
const CHOICES_MS = 120_000
/** How long the task list is reused for topic matching. */
const TASKS_TTL_MS = 60_000
/** The longest the fast lane may hold an utterance back from the brain. */
export const FAST_INTENT_MS = 2500

/** What the fast lane did with one utterance (for the recorder + provider). */
export type FastIntentOutcome = {
  /** True = it was a jump and is handled; the words must NOT go to the brain. */
  handled: boolean
  ms: number
  result: HandsFreeIntent['intent'] | 'timeout' | 'error' | 'skipped'
  task?: number
  candidates?: number[]
}

/** The jump card hands-free shows locally while it asks "Jump there?". */
export type FastJumpCard = { key: string; task: number; title: string }

/**
 * Hands-free across threads, as one hook the thread page
 * wires into its HandsFreeProvider:
 *
 *  - `onVoiceCommand` — the provider's first look at a whole utterance:
 *    "go to task 3741", "go to the iOS app thread", "number 2", "go back",
 *    "what's waiting on me everywhere". Anything else returns false and the
 *    provider carries on exactly as before (cards, send, skip, …).
 *  - `extraItems` — lines appended to the thread's readable queue: the
 *    "Now in task N" arrival line and alerts from other threads. Appended,
 *    so the provider's floor rule decides when they're heard.
 *  - `from` — the thread a voice switch came from (the back link, "go back").
 *
 * Switching keeps the session: lib/voiceCarry hands the mic and the unlocked
 * audio element across the remount, and the router navigates — no reload.
 */
export function useVoiceThreads(taskNumber: number) {
  const navigate = useNavigate()
  const location = useLocation()
  const [from] = useState<number | null>(() => {
    const f = (location.state as { voiceFrom?: unknown } | null)?.voiceFrom
    return typeof f === 'number' && f !== taskNumber ? f : null
  })
  const [extraItems, setExtraItems] = useState<Speakable[]>([])
  const tasksRef = useRef<{ tasks: TaskSummary[]; at: number } | null>(null)
  const choicesRef = useRef<{ list: number[]; at: number } | null>(null)
  const aliveRef = useRef(true)
  useEffect(() => () => { aliveRef.current = false }, [])

  const loadTasks = useCallback(async (fresh = false): Promise<TaskSummary[] | null> => {
    const c = tasksRef.current
    if (!fresh && c && Date.now() - c.at < TASKS_TTL_MS) return c.tasks
    try {
      const r = await getTasks()
      tasksRef.current = { tasks: r.tasks, at: Date.now() }
      return r.tasks
    } catch {
      return null
    }
  }, [])

  const go = useCallback((to: number) => {
    // Announce the switch BEFORE navigating: the unmounting provider checks it.
    requestCarry(taskNumber, to)
    voiceTrace('nav_go', { from: taskNumber, to })
    voiceRec.snapshot('nav_go', true)
    navigate(`/tasks/${to}`, { state: { voiceFrom: taskNumber } })
  }, [navigate, taskNumber])

  // A navigation card counting down to its auto-click (lib/navCard). The ref
  // is what the voice path reads; the state is what the card renders.
  const [autoNav, setAutoNavState] = useState<PendingAutoNav | null>(null)
  const autoNavRef = useRef<(PendingAutoNav & { at: number }) | null>(null)
  // The last thread a card or a question named, kept after the card is
  // dropped: "go to the task" a moment later still means that one.
  const lastNamedRef = useRef<{ target: number; at: number } | null>(null)
  const setAutoNav = useCallback((v: PendingAutoNav | null) => {
    const prev = autoNavRef.current
    if (v) lastNamedRef.current = { target: v.target, at: Date.now() }
    // `at` restarts on every phase change: a hold opens its own answer window.
    autoNavRef.current = v
      ? { ...v, at: prev && prev.key === v.key && prev.phase === v.phase ? prev.at : Date.now() }
      : null
    setAutoNavState(v)
  }, [])
  const cancelAutoNav = useCallback(() => setAutoNav(null), [setAutoNav])

  /** Is `n` a thread this person can open? The cached list first; a task
   *  made a moment ago (or an archived one) is not in it, so refetch, then
   *  ask the thread card endpoint, which re-runs the access check. */
  const knownTask = useCallback(async (n: number, tasks: TaskSummary[] | null) => {
    if (!tasks || tasks.some(t => t.task_number === n)) return tasks
    const again = await loadTasks(true)
    if (again?.some(t => t.task_number === n)) return again
    try {
      const card = await getThreadCard(n)
      const row = { task_number: n, title: card?.title ?? '' } as TaskSummary
      return [...(again ?? tasks), row]
    } catch {
      return again ?? tasks
    }
  }, [loadTasks])

  // The jump hands-free is asking about ("Task N, …. Jump there?"), shown as
  // a thread card in this thread until it is answered or dropped.
  const [jumpCard, setJumpCard] = useState<FastJumpCard | null>(null)

  /** Confirm-then-jump: show the card, say one short
   *  line, and wait for yes / cancel. Nothing moves on a timer. */
  const ask = useCallback((target: number, title: string | null | undefined, say: (t: string) => void, showCard = true) => {
    const key = `ask:${taskNumber}:${target}:${Date.now()}`
    setAutoNav({ key, target, phase: 'ask' })
    // A card already in the thread (Neo's navigate card) shows the question
    // itself; only a jump with no card gets the local one.
    setJumpCard(showCard ? { key, task: target, title: (title || '').trim() } : null)
    voiceTrace('nav_ask', { to: target })
    say(askSpeech(target, title))
  }, [taskNumber, setAutoNav])

  // Titles the fast lane named, so "number 2" off its list can say the title
  // even for a thread the cached task list does not carry.
  const laneTitlesRef = useRef<Map<number, string>>(new Map())
  const titleOf = useCallback(
    (n: number) => tasksRef.current?.tasks.find(t => t.task_number === n)?.title || laneTitlesRef.current.get(n) || null,
    [],
  )

  /** The answer to "Jump there?" — checked BEFORE everything else the
   *  provider does with an utterance, so a "yes" can't be taken by another
   *  pending question. Only the 'ask' phase; the other phases keep their
   *  own order in onVoiceCommand. */
  const onNavAnswer = useCallback(
    (text: string, ctx: { say: (t: string) => void; buffer: string }): boolean => {
      const pend = autoNavRef.current
      if (!pend || pend.phase !== 'ask' || Date.now() - pend.at >= AUTO_NAV_REPLY_MS) return false
      const ans = classifyNavReply(text) ?? (isDeicticGo(text) ? 'go' : null)
      voiceTrace('nav_ask_reply', { to: pend.target, ans: ans ?? null })
      if (ans === 'cancel') {
        setAutoNav(null)
        setJumpCard(null)
        ctx.say('Okay, staying.')
        return true
      }
      if (ans === 'go') {
        setAutoNav(null)
        setJumpCard(null)
        if (ctx.buffer.trim()) {
          ctx.say('You have an unsent message here. Say send, or scratch that, first.')
          return true
        }
        go(pend.target)
        return true
      }
      return false
    },
    [setAutoNav, go],
  )

  const onVoiceCommand = useCallback(
    (text: string, ctx: { say: (t: string) => void; buffer: string }): boolean => {
      // A navigation card arrived and is waiting to be offered ('armed') or
      // was held: it has not ASKED yet, so a "yes" here cannot be a yes to
      // it. "go" / "yes" asks the confirm right away; "stay" / "cancel"
      // stands it down. Never a jump without the question.
      // ('ask' answers are taken earlier, in onNavAnswer.)
      const pend = autoNavRef.current
      // "Go to the task" / "take me there" while a card names a thread (or
      // just did): that is the command, not an answer — go now. The arrival
      // line ("Now in task N, <title>") is the spoken confirm (Avery:
      // voice go-to must navigate without a tap).
      const named = pend ?? lastNamedRef.current
      if (named && named.target !== taskNumber && Date.now() - named.at < AUTO_NAV_FRESH_MS && isDeicticGo(text)) {
        voiceTrace('nav_deictic_go', { to: named.target, phase: pend?.phase ?? null })
        setAutoNav(null)
        setJumpCard(null)
        if (ctx.buffer.trim()) {
          ctx.say('You have an unsent message here. Say send, or scratch that, first.')
          return true
        }
        go(named.target)
        return true
      }
      if (pend && pend.phase !== 'ask' && Date.now() - pend.at < AUTO_NAV_REPLY_MS) {
        const ans = classifyNavReply(text)
        voiceTrace('nav_card_reply', { to: pend.target, phase: pend.phase, ans: ans ?? null })
        if (ans === 'cancel') {
          setAutoNav(null)
          ctx.say('Okay, staying.')
          return true
        }
        if (ans === 'go') {
          ask(pend.target, titleOf(pend.target), ctx.say, false)
          return true
        }
      }
      // Not an answer (or too late for one): the jump is over. A "yes" meant
      // for something else later must never follow a stale card.
      if (pend) {
        voiceTrace('nav_card_dropped', { to: pend.target, why: 'utterance was not an answer' })
        setAutoNav(null)
        setJumpCard(null)
      }
      if (isEverywhereList(text)) {
        void (async () => {
          try {
            const r = await getVoiceOpenCards()
            if (!aliveRef.current) return
            const groups = r.tasks.map(t => ({
              task_number: t.task_number, title: t.title, cards: openCards(t.cards as Msg[]),
            }))
            const { speech, choices } = speakListEverywhere(groups)
            choicesRef.current = choices.length ? { list: choices, at: Date.now() } : null
            ctx.say(speech)
          } catch (e) {
            voiceTrace('nav_everywhere_failed', { error: String((e as Error)?.message ?? e).slice(0, 300) })
            if (aliveRef.current) ctx.say("I couldn't load your other threads just now.")
          }
        })()
        return true
      }
      const cmd = parseNavCommand(text)
      if (!cmd) return false
      voiceTrace('nav_attempt', { text: text.slice(0, 200), cmd, current: taskNumber })
      void (async () => {
        // 'pick' only for the title in the confirm line (decideNav ignores it).
        const needsTasks = cmd.kind === 'goto' || cmd.kind === 'topic' || cmd.kind === 'pick'
        let tasks = needsTasks ? await loadTasks() : null
        if (needsTasks && !tasks) voiceTrace('nav_tasks_unavailable', { cmd })
        if (cmd.kind === 'goto' && aliveRef.current) tasks = await knownTask(cmd.task, tasks)
        if (!aliveRef.current) {
          voiceTrace('nav_abandoned', { cmd, why: 'thread unmounted before the task list loaded' })
          return
        }
        const ch = choicesRef.current
        const decision = decideNav(cmd, {
          current: taskNumber,
          from,
          tasks,
          choices: ch && Date.now() - ch.at < CHOICES_MS ? ch.list : null,
        })
        voiceTrace('nav_decision', { cmd, go: decision.go ?? null, say: decision.say ?? null, choices: decision.choices ?? null })
        if (decision.choices !== undefined) {
          choicesRef.current = decision.choices ? { list: decision.choices, at: Date.now() } : null
        }
        if (decision.go != null) {
          // Leaving would drop words you haven't sent. Never lose them silently.
          if (ctx.buffer.trim()) {
            voiceTrace('nav_blocked', { to: decision.go, why: 'unsent buffer', bufferChars: ctx.buffer.length })
            ctx.say('You have an unsent message here. Say send, or scratch that, first.')
            return
          }
          // An ADDRESS goes now (Avery: "go to task N" must navigate
          // with no tap; the arrival line is the spoken confirm): "go back",
          // and "go to task 3940" said plainly. A guess ("…or whatever"), a
          // fuzzy topic, or a pick off a list is still confirmed first.
          if (cmd.kind === 'back' || (cmd.kind === 'goto' && !cmd.hedged)) go(decision.go)
          else ask(decision.go, tasks?.find(t => t.task_number === decision.go)?.title || titleOf(decision.go), ctx.say)
          return
        }
        if (decision.say) ctx.say(decision.say)
      })()
      return true
    },
    [taskNumber, from, loadTasks, go, setAutoNav, knownTask, ask, titleOf],
  )

  /**
   * The FAST LANE (Avery: "a separate, very fast brain that's
   * just listening for commands, like jumping, in front of the other
   * response"). For an utterance the local parser did not take but that has
   * a move word in it, ask /api/handsfree/intent — one small model call —
   * while the provider holds the words back from the brain (≤ FAST_INTENT_MS).
   * A confident jump never reaches the brain: the card shows here and Neo
   * asks "Jump there?". Anything else (none, slow, failed) → `handled: false`
   * and the words go on exactly as before.
   */
  const onVoiceIntent = useCallback(
    async (text: string, ctx: { say: (t: string) => void; buffer: string }): Promise<FastIntentOutcome> => {
      const t0 = Date.now()
      if (!hasNavCue(text)) return { handled: false, ms: 0, result: 'skipped' }
      const ctl = new AbortController()
      let timer: ReturnType<typeof setTimeout> | undefined
      let r: HandsFreeIntent | 'timeout' | 'error'
      try {
        r = await Promise.race([
          postHandsFreeIntent(text, taskNumber, ctl.signal).catch(() => 'error' as const),
          new Promise<'timeout'>(res => { timer = setTimeout(() => res('timeout'), FAST_INTENT_MS) }),
        ])
      } finally {
        if (timer) clearTimeout(timer)
      }
      if (r === 'timeout') ctl.abort()
      const ms = Date.now() - t0
      if (r === 'timeout' || r === 'error' || !r || typeof r !== 'object') {
        return { handled: false, ms, result: typeof r === 'string' ? r : 'error' }
      }
      if (!aliveRef.current) return { handled: false, ms, result: r.intent }
      if (r.intent === 'back') {
        if (from == null || from === taskNumber) return { handled: false, ms, result: 'back' }
        if (ctx.buffer.trim()) {
          ctx.say('You have an unsent message here. Say send, or scratch that, first.')
          return { handled: true, ms, result: 'back' }
        }
        go(from)
        return { handled: true, ms, result: 'back' }
      }
      const cands = (r.candidates ?? []).filter(c => Number.isInteger(c.task) && c.task > 0 && c.task !== taskNumber)
      if (r.intent !== 'goto' || !cands.length) return { handled: false, ms, result: r.intent }
      for (const c of cands) if (c.title) laneTitlesRef.current.set(c.task, c.title)
      const out = { handled: true, ms, result: r.intent, candidates: cands.map(c => c.task) }
      if (cands.length === 1) {
        ask(cands[0].task, cands[0].title || r.title, ctx.say)
        return { ...out, task: cands[0].task }
      }
      const list = cands.slice(0, 3)
      choicesRef.current = { list: list.map(c => c.task), at: Date.now() }
      ctx.say(speakChoices(list.map(c => ({ task_number: c.task, title: c.title }))))
      return out
    },
    [taskNumber, from, go, ask],
  )

  const addItems = useCallback((items: Speakable[]) => {
    if (!items.length) return
    setExtraItems(prev => {
      const seen = new Set(prev.map(i => i.id))
      const fresh = items.filter(i => !seen.has(i.id))
      return fresh.length ? [...prev, ...fresh] : prev
    })
  }, [])

  // The local card goes when its question does (answered, dropped, timed out).
  const shownCard = jumpCard && autoNav?.key === jumpCard.key ? jumpCard : null

  return {
    from, onVoiceCommand, onNavAnswer, onVoiceIntent, jumpCard: shownCard,
    extraItems, addItems, go, loadTasks, autoNav, setAutoNav, cancelAutoNav,
  }
}
