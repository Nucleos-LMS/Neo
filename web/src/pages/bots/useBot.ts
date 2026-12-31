import { useCallback, useEffect, useRef, useState } from 'react'
import { useRefreshHandler } from '../../lib/refresh'
import {
  addRhythm, deleteMemory, deleteRhythm, getBot, patchBot, patchMemory, patchRhythm,
} from './api'
import type { BotDetail, BotPatch, Charter, Memory, Rhythm, RhythmInput } from './types'
import { isLive } from './format'
import { POLL_MS } from './RoundSheet'

/* The bot page's data + every edit it can make. Each edit is OPTIMISTIC:
 * the change shows at once, the request goes out, and a failure rolls the
 * exact previous value back and returns the server's human sentence (the
 * 422 {"error"} body) for the caller to show inline. null = saved. */

export type SaveResult = Promise<string | null>

function errText(e: unknown, fallback: string): string {
  return e instanceof Error && e.message ? e.message : fallback
}

/** Apply a patch to the bot summary + charter the way the server will. */
export function applyPatch(d: BotDetail, patch: BotPatch): BotDetail {
  const bot = { ...d.bot }
  const charter: Charter = { ...d.charter }
  if (patch.name !== undefined) bot.name = patch.name
  if (patch.job !== undefined) { bot.job = patch.job; charter.job = patch.job }
  if (patch.persona !== undefined) charter.persona = patch.persona
  if (patch.rules !== undefined) charter.rules = patch.rules
  if (patch.skills !== undefined) charter.skills = patch.skills
  if (patch.weekly_cap_usd !== undefined) bot.weekly_cap_usd = patch.weekly_cap_usd
  if (patch.autonomy !== undefined) bot.autonomy = patch.autonomy
  return { ...d, bot, charter }
}

export function useBot(slug: string) {
  const [data, setData] = useState<BotDetail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const alive = useRef(true)
  // The latest data, readable from async callbacks without a stale closure.
  const ref = useRef<BotDetail | null>(null)
  ref.current = data

  const put = useCallback((fn: (d: BotDetail) => BotDetail) => {
    setData(d => (d ? fn(d) : d))
  }, [])

  const onData = useCallback((d: BotDetail) => {
    if (!alive.current) return
    setData(d)
    setError(null)
  }, [])
  const onError = useCallback((e: unknown) => {
    if ((e as { name?: string }).name === 'AbortError' || !alive.current) return
    setError(e instanceof Error ? e.message : 'Could not load this bot.')
  }, [])
  const load = useCallback(
    (signal?: AbortSignal) => getBot(slug, signal).then(onData, onError),
    [slug, onData, onError],
  )

  useEffect(() => {
    alive.current = true
    const ac = new AbortController()
    getBot(slug, ac.signal).then(onData, onError)
    return () => { alive.current = false; ac.abort() }
  }, [slug, onData, onError])
  useRefreshHandler(() => load())

  // Live polling: every 5s while any round is queued, running or grading.
  const anyLive = !!data?.rounds.some(isLive)
  useEffect(() => {
    if (!anyLive) return
    const t = setInterval(() => { load() }, POLL_MS)
    return () => clearInterval(t)
  }, [anyLive, load])

  const save = useCallback(async (patch: BotPatch): SaveResult => {
    const prev = ref.current
    if (!prev) return 'Not loaded yet.'
    put(d => applyPatch(d, patch))
    try {
      const r = await patchBot(slug, patch)
      put(d => ({ ...d, bot: { ...d.bot, ...r.bot }, charter: r.charter ?? d.charter }))
      return null
    } catch (e) {
      // Roll back only the fields this patch touched, so a concurrent edit
      // to another field is not lost.
      put(d => restoreFields(d, prev, patch))
      return errText(e, 'Could not save that change.')
    }
  }, [slug, put])

  const saveRhythm = useCallback(async (id: Rhythm['id'], patch: Partial<RhythmInput>): SaveResult => {
    const prev = ref.current?.rhythms.find(r => r.id === id)
    if (!prev) return 'That rhythm is gone.'
    put(d => ({ ...d, rhythms: d.rhythms.map(r => (r.id === id ? { ...r, ...patch } : r)) }))
    try {
      const r = await patchRhythm(slug, id, patch)
      put(d => ({ ...d, rhythms: d.rhythms.map(x => (x.id === id ? { ...x, ...r.rhythm } : x)) }))
      return null
    } catch (e) {
      put(d => ({ ...d, rhythms: d.rhythms.map(r => (r.id === id ? prev : r)) }))
      return errText(e, 'Could not save the rhythm.')
    }
  }, [slug, put])

  const createRhythm = useCallback(async (input: RhythmInput): SaveResult => {
    const tempId = `new-${Date.now()}`
    put(d => ({ ...d, rhythms: [...d.rhythms, { ...input, id: tempId, next_fire_at: null }] }))
    try {
      const r = await addRhythm(slug, input)
      put(d => ({ ...d, rhythms: d.rhythms.map(x => (x.id === tempId ? r.rhythm : x)) }))
      return null
    } catch (e) {
      put(d => ({ ...d, rhythms: d.rhythms.filter(x => x.id !== tempId) }))
      return errText(e, 'Could not add the rhythm.')
    }
  }, [slug, put])

  const removeRhythm = useCallback(async (id: Rhythm['id']): SaveResult => {
    const list = ref.current?.rhythms ?? []
    const idx = list.findIndex(r => r.id === id)
    if (idx < 0) return null
    const prev = list[idx]
    put(d => ({ ...d, rhythms: d.rhythms.filter(r => r.id !== id) }))
    try {
      await deleteRhythm(slug, id)
      return null
    } catch (e) {
      put(d => {
        const rs = d.rhythms.slice()
        rs.splice(Math.min(idx, rs.length), 0, prev)
        return { ...d, rhythms: rs }
      })
      return errText(e, 'Could not delete the rhythm.')
    }
  }, [slug, put])

  const saveMemory = useCallback(async (id: Memory['id'], fact: string): SaveResult => {
    const prev = ref.current?.memory.find(m => m.id === id)
    if (!prev) return 'That fact is gone.'
    put(d => ({ ...d, memory: d.memory.map(m => (m.id === id ? { ...m, fact } : m)) }))
    try {
      const r = await patchMemory(slug, id, fact)
      if (r.memory) put(d => ({ ...d, memory: d.memory.map(m => (m.id === id ? { ...m, ...r.memory } : m)) }))
      return null
    } catch (e) {
      put(d => ({ ...d, memory: d.memory.map(m => (m.id === id ? prev : m)) }))
      return errText(e, 'Could not save that fact.')
    }
  }, [slug, put])

  const removeMemory = useCallback(async (id: Memory['id']): SaveResult => {
    const list = ref.current?.memory ?? []
    const idx = list.findIndex(m => m.id === id)
    if (idx < 0) return null
    const prev = list[idx]
    put(d => ({ ...d, memory: d.memory.filter(m => m.id !== id) }))
    try {
      await deleteMemory(slug, id)
      return null
    } catch (e) {
      put(d => {
        const ms = d.memory.slice()
        ms.splice(Math.min(idx, ms.length), 0, prev)
        return { ...d, memory: ms }
      })
      return errText(e, 'Could not delete that fact.')
    }
  }, [slug, put])

  return {
    data, error, setData, load, anyLive,
    save, saveRhythm, createRhythm, removeRhythm, saveMemory, removeMemory,
  }
}

export type BotController = ReturnType<typeof useBot>

const CHARTER_KEYS = ['job', 'persona', 'rules', 'skills'] as const
const BOT_KEYS = ['name', 'job', 'weekly_cap_usd', 'autonomy'] as const

/** Put every field `patch` touched back to its value in `prev` (including
 *  "absent"), leaving fields the patch did not touch alone. */
export function restoreFields(d: BotDetail, prev: BotDetail, patch: BotPatch): BotDetail {
  const bot = { ...d.bot } as Record<string, unknown>
  const charter = { ...d.charter } as Record<string, unknown>
  const pb = prev.bot as unknown as Record<string, unknown>
  const pc = prev.charter as Record<string, unknown>
  for (const k of BOT_KEYS) if (k in patch) bot[k] = pb[k]
  for (const k of CHARTER_KEYS) {
    if (!(k in patch)) continue
    if (k in pc) charter[k] = pc[k]
    else delete charter[k]
  }
  return { ...d, bot: bot as unknown as BotDetail['bot'], charter }
}
