import { useEffect, useState } from 'react'
import { getBotTaskIndex, type BotTaskRef } from './api'
import { labsBotsEnabled } from './labs'

/* task number -> the bot it belongs to, for the task list's "part of a bot"
 * chips. One request per list mount, and only for people
 * with Bots on; any failure means no chips, never an error on the list. */
export function useBotTaskIndex(refreshKey?: unknown): Record<string, BotTaskRef> {
  const [idx, setIdx] = useState<Record<string, BotTaskRef>>({})
  useEffect(() => {
    const ac = new AbortController()
    labsBotsEnabled().then(on => {
      if (!on || ac.signal.aborted) return
      getBotTaskIndex(ac.signal)
        .then(r => { if (!ac.signal.aborted) setIdx(r?.tasks ?? {}) })
        .catch(() => { /* no chips */ })
    })
    return () => ac.abort()
  }, [refreshKey])
  return idx
}
