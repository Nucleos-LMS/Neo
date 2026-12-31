// Every browser surface Neo is driving for the viewer: browser, VM
// or device. An app run can be working in a popup on another device while the
// pane shows only its own tab. The server's index
// (GET /api/browser-surfaces) lists thread tabs from every task, the tabs and
// popups app runs opened on their devices, their home VMs and sandboxed server
// runs — only ever their own. This file is the data side; AllBrowsersMenu draws it.
import { useEffect, useRef, useState } from 'react'
import { startPoll } from './poll'

export type SurfaceRun = {
  id: string
  slug: string
  task: number | null
  kind: 'device' | 'vm' | 'server'
  state: string
}

export type Surface = {
  key: string
  type: 'tab' | 'vm' | 'run'
  id?: string
  task?: number | null
  /** desktop | server | home_vm | sandbox */
  runtime: string
  device_id?: string | null
  /** The device's label (what the pane's device picker calls it). */
  device?: string
  url: string
  title: string
  /** Who is driving it: "app example, task 12", "task 13", "in use by…". */
  driver: string
  app?: string | null
  popup?: boolean
  live: boolean
  viewable: boolean
  /** Already one of this thread's tabs. */
  here?: boolean
  note?: string
  run?: SurfaceRun
}

export const SURFACES_POLL_MS = 10_000

export function useBrowserSurfaces(task: number, enabled = true): {
  surfaces: Surface[]
  refresh: () => void
} {
  const [surfaces, setSurfaces] = useState<Surface[]>([])
  const kick = useRef<() => void>(() => {})
  useEffect(() => {
    if (!enabled) return
    let stopped = false
    const qs = task > 0 ? `?task=${task}` : ''
    const h = startPoll(
      async signal => {
        const r = await fetch(`/api/browser-surfaces${qs}`, { credentials: 'include', signal })
        if (!r.ok) throw new Error(String(r.status))
        const d = (await r.json()) as { ok?: boolean; surfaces?: Surface[] }
        if (!stopped && d?.ok) setSurfaces(Array.isArray(d.surfaces) ? d.surfaces : [])
      },
      { intervalMs: SURFACES_POLL_MS, hiddenIntervalMs: 60_000 },
    )
    kick.current = h.kick
    return () => {
      stopped = true
      h.stop()
    }
  }, [task, enabled])
  return { surfaces, refresh: () => kick.current() }
}

function hostOf(url: string): string {
  try {
    return new URL(url).host.replace(/^www\./, '')
  } catch {
    return ''
  }
}

/** The row's headline: the page title, else its host, else what it is. */
export function surfaceTitle(s: Surface): string {
  if (s.type === 'vm') return 'Home VM'
  const t = (s.title || '').trim()
  if (t && t !== 'about:blank') return t
  return hostOf(s.url) || (s.type === 'run' ? `App ${s.app || ''}`.trim() : 'New tab')
}

/** Where it runs, in the words of the device picker. */
export function surfaceWhere(s: Surface): string {
  const dev = (s.device || '').split(' · ')[0]
  switch (s.runtime) {
    case 'desktop':
      return dev || 'your computer'
    case 'home_vm':
      return dev ? `Home VM on ${dev}` : 'Home VM'
    case 'sandbox':
      return 'Neo cloud (sandbox)'
    default:
      return 'Neo cloud'
  }
}

/** Surfaces that are not just this thread's own tabs: what makes the menu
 *  worth showing at all. */
export function elsewhereCount(list: Surface[]): number {
  return list.filter(s => !s.here).length
}

/** Driven by an app run (not a person, not a thread's pane): open it
 *  read-only so a look never steers the run. Take over still works. */
export function watchOnly(s: Surface): boolean {
  return Boolean(s.app && s.run && s.run.state === 'running')
}

/** The pane's device key for a tab surface (pane_tabs.dev_key). */
export function surfaceDev(s: Surface): string {
  return s.runtime === 'desktop' ? `desktop:${s.device_id || ''}` : 'server'
}

/** The pane's `runtime` (its device picker value) that shows this tab. */
export function surfaceRuntime(s: Surface): string {
  return s.runtime === 'desktop' ? s.device || s.device_id || 'auto' : 'vps'
}

/** Bind the tab into this pane's thread without starting a session there:
 *  the pane then shows it (same device: switch; other device: reconnect
 *  with ?tab=). */
export async function attachSurface(
  task: number,
  s: Surface,
): Promise<{ ok: boolean; error?: string; driven_by?: string }> {
  const r = await fetch(`/api/browser-pane/${task}/act`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'attach', tab_id: s.id, bind_only: true }),
  })
  let d: { ok?: boolean; error?: string; message?: string; driven_by?: string } = {}
  try {
    d = await r.json()
  } catch {
    /* empty body */
  }
  return { ok: r.ok && d.ok !== false, error: d.error || d.message, driven_by: d.driven_by }
}
