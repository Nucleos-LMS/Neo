import { createContext, useCallback, useContext, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { askNeoAboutApp, createTask, postMessage } from '../../lib/api'
import { prefillComposer } from '../../lib/askNeo'

/* Pieces of Home that more than one panel needs.
 *
 * HomePage.tsx is 3,900 lines and every panel in it is a local function, so
 * "which panels use this helper?" could only be answered by reading the
 * whole file. Splitting a panel out therefore starts here: the shared thing
 * has to have a name and a home before the panel can leave.
 *
 * OpenTaskPanelCtx in particular MUST live in exactly one module. Two copies
 * of a React context are two different contexts, and the provider in
 * HomePage would silently stop reaching the consumers that imported the
 * other one — the panel would navigate away instead of opening inline, with
 * nothing to show for it in a type check.
 */

/** Open a task as an INLINE slide-over on Home (instead of navigating away).
 *  Provided by HomePage; consumed by the inbox + triage widgets so "Reply
 *  with Neo" / opening a triage item expands a chat right on the dashboard.
 *  Default (outside Home, defensive) falls back to nothing — callers that
 *  need a guaranteed surface should navigate. */
export const OpenTaskPanelCtx = createContext<
  ((p: { task: number; title?: string }) => void) | null
>(null)

/** Start a fresh Neo task from any dashboard row and open it INLINE in the
 *  slide-over panel — the "AI on everything, without leaving Home" affordance.
 *  Falls back to navigating when no panel host exists. */
export function useStartNeoTask() {
  const navigate = useNavigate()
  const openTaskPanel = useContext(OpenTaskPanelCtx)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const start = useCallback(
    async (key: string, prompt: string, title: string) => {
      if (busy) return
      setBusy(key)
      setError(null)
      try {
        const { task_number } = await createTask()
        // forceNew: this thread was started ON PURPOSE from a button. Without
        // it the opening message hits the topic router, which can decide it
        // "belongs" in an older thread and answer with a which-thread picker
        // instead of storing it. This hook ignored that reply (and swallowed
        // errors), so the new chat opened EMPTY (Fix
        // with Neo was routed to 3787 at 0.92 confidence).
        const res = await postMessage(task_number, prompt, { forceNew: true })
        if (res?.needs_disambiguation) {
          throw new Error('the message was not stored')
        }
        if (openTaskPanel) openTaskPanel({ task: task_number, title })
        else navigate(`/tasks/${task_number}`)
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e))
      } finally {
        setBusy(null)
      }
    },
    [busy, navigate, openTaskPanel],
  )
  return { start, busy, error }
}

export function fmtTime(ms: number): string {
  return new Date(ms).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
}

/** Compact relative age: "3h", "2d", "5w". */
export function ago(epochSecs: number | null | undefined): string {
  if (!epochSecs) return ''
  const s = Math.max(0, Math.floor(Date.now() / 1000) - epochSecs)
  if (s < 3600) return `${Math.max(1, Math.floor(s / 60))}m`
  if (s < 86400) return `${Math.floor(s / 3600)}h`
  if (s < 7 * 86400) return `${Math.floor(s / 86400)}d`
  return `${Math.floor(s / (7 * 86400))}w`
}

/** Open the viewer's ONE app-bound "Ask Neo" thread for an app card — the same
 *  binding the docked panel on the app page uses (POST /api/org/apps/{slug}/ask
 *  mints it on first use, reuses it after). Opens inline when a panel host
 *  exists, otherwise navigates. ``text`` is put in the composer, never sent. */
export function useAskNeoAboutApp() {
  const navigate = useNavigate()
  const openTaskPanel = useContext(OpenTaskPanelCtx)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const ask = useCallback(
    async (slug: string, name: string, text = '') => {
      if (busy) return
      setBusy(true)
      setError(null)
      try {
        const r = await askNeoAboutApp(slug)
        prefillComposer(r.task_number, text)
        const title = `Ask Neo · ${name}`
        if (openTaskPanel) openTaskPanel({ task: r.task_number, title })
        else navigate(`/tasks/${r.task_number}`)
      } catch (e) {
        setError(e instanceof Error ? e.message : 'Could not open Ask Neo')
      } finally {
        setBusy(false)
      }
    },
    [busy, navigate, openTaskPanel],
  )
  return { ask, busy, error }
}
