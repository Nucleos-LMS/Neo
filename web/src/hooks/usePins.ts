import { useCallback, useEffect, useState } from 'react'
import type { Pin } from '../lib/api'
import { PANE_PIN_ID, addPin, getPins, removePin } from '../lib/api'

/**
 * One shared pins store for the whole app: the dock and every pin button on
 * every card read the same list, so a tap anywhere updates everywhere without
 * prop drilling. Module-level cache + subscriber set — deliberately tiny, the
 * same shape the server owns (the settings row is the source of truth; this
 * is only the in-flight copy).
 */
let cache: Pin[] | null = null
let inflight: Promise<void> | null = null
const subs = new Set<() => void>()

function notify() {
  for (const fn of subs) fn()
}

async function refresh(): Promise<void> {
  if (!inflight) {
    inflight = getPins()
      .then(r => {
        cache = r.pins || []
      })
      .catch(() => {
        // Keep the last known list on a transient failure; a dock that
        // flashes empty on one bad poll reads as "my pins are gone".
        if (cache === null) cache = []
      })
      .finally(() => {
        inflight = null
        notify()
      })
  }
  return inflight
}

export function usePins() {
  const [pins, setPins] = useState<Pin[]>(cache ?? [])

  useEffect(() => {
    const sub = () => setPins(cache ?? [])
    subs.add(sub)
    if (cache === null) void refresh()
    else sub()
    return () => {
      subs.delete(sub)
    }
  }, [])

  const pin = useCallback(async (task: number | string, cardId: string) => {
    await addPin(task, cardId)
    await refresh()
  }, [])

  const unpin = useCallback(async (task: number | string, cardId: string) => {
    // Optimistic: the pointer is the viewer's own layout, removal can't fail
    // an access check — update the dock instantly, reconcile on the refresh.
    cache = (cache ?? []).filter(
      p => !(p.task === Number(task) && p.card_id === cardId),
    )
    notify()
    await removePin(task, cardId)
    await refresh()
  }, [])

  const isPinned = useCallback(
    (task: number | string, cardId: string) =>
      (cache ?? pins).some(p => p.task === Number(task) && p.card_id === cardId),
    [pins],
  )

  return { pins, pin, unpin, isPinned, refresh }
}

/** Pin the thread's right-pane browser (Avery: "when you
 *  open it, it pins itself automatically ... so you can click it to open that
 *  browser again"). One pane pin per thread: re-opening moves it to the top
 *  with the newest URL. Fire-and-forget — a failed pin never blocks the pane. */
export async function pinBrowserPane(
  task: number,
  url: string,
  opts: { platform?: string; runtime?: string } = {},
): Promise<void> {
  try {
    await addPin(task, PANE_PIN_ID, {
      url,
      ...(opts.platform ? { platform: opts.platform } : {}),
      ...(opts.runtime ? { runtime: opts.runtime } : {}),
    })
    await refresh()
  } catch {
    /* a lost nicety, not a broken pane */
  }
}
