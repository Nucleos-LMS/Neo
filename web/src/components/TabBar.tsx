import { useEffect, useState } from 'react'
import { X, Plus } from '@phosphor-icons/react'
import clsx from 'clsx'
import { useTabs } from '../lib/tabs'
import { getTasks } from '../lib/api'
import { prefetchTaskDetail } from '../lib/prefetch'
import { StatusCycler } from './StatusCycler'

import { assistantName } from '../lib/brand'
/** Live per-tab task state, refreshed by one shared poll of the tasks list
 *  (a single request no matter how many tabs are open). Drives the status
 *  dot on each task tab: working → pulsing, unread → blue, error → red,
 *  done → green. */
type TabTaskState = { status: string; unread?: boolean }

/** Task number from a tab's path, or null for non-task tabs (home, list…). */
function taskNumberOf(path: string): string | null {
  const m = /^\/tasks\/(\d+)/.exec(path)
  return m ? m[1] : null
}

function StatusDot({ st, active }: { st: TabTaskState | undefined; active: boolean }) {
  if (!st) return null
  const s = (st.status || '').toLowerCase()
  // The tasks list reports an actively-running task as 'pending' (the same
  // vocabulary StatusCycler speaks) — an earlier version looked for
  // 'working' and never matched, so live tabs showed a dead gray dot.
  const working = s === 'pending' || s === 'working' || s === 'running' || s === 'thinking'
  const error = s === 'error' || s === 'failed'
  if (working) {
    // Neo's signature synced thinking-cycler (brain → rocket → gear →
    // lightning), same clock as the task header — not a static dot.
    return (
      <span role="status" aria-label="working" title="working" className="shrink-0">
        <StatusCycler status="pending" size={12} />
      </span>
    )
  }
  // Unread = HOLLOW blue ring (white center) — distinct from the filled
  // green done dot at a glance. Everything else stays a filled dot.
  if (st.unread && !active && !error) {
    return (
      <span
        role="status"
        aria-label="unread"
        title="unread"
        className="h-2 w-2 shrink-0 rounded-pill border-2 border-blue bg-paper"
      />
    )
  }
  const cls = error ? 'bg-red' : s === 'done' ? 'bg-green' : 'bg-line2'
  const label = error ? 'error' : s
  return (
    <span
      role="status"
      aria-label={label}
      title={label}
      className={clsx('h-1.5 w-1.5 shrink-0 rounded-pill', cls)}
    />
  )
}

/**
 * The in-app tab strip. Rendered once at the top of the app shell. Keyboard
 * shortcuts stay live even when the strip is hidden (single tab) — so ⌘T spawns
 * the second tab and the strip appears. Hidden at one tab to keep the default
 * (esp. mobile) uncluttered.
 */
export function TabBar() {
  const { tabs, activeId, switchTo, closeTab, newTab } = useTabs()

  // One poll feeds every tab's status dot. Only runs while the strip is
  // visible (≥2 tabs) and at least one tab is a task.
  const [taskState, setTaskState] = useState<Record<string, TabTaskState>>({})
  const anyTaskTab = tabs.some(t => taskNumberOf(t.path))
  const show = tabs.length >= 2
  useEffect(() => {
    if (!show || !anyTaskTab) return
    const ctrl = new AbortController()
    const tick = () => {
      getTasks(ctrl.signal)
        .then(r => {
          const m: Record<string, TabTaskState> = {}
          for (const t of r.tasks) {
            m[String(t.task_number)] = { status: String(t.status ?? ''), unread: t.unread }
          }
          setTaskState(m)
          // Warm every OPEN background tab's thread cache so switching to it
          // is instant (the page seeds from cache, then revalidates under the
          // rainbow rule). Re-warms when the poll sees status/unread move.
          const activeTask = taskNumberOf(tabs.find(t => t.id === activeId)?.path ?? '')
          for (const tab of tabs) {
            const n = taskNumberOf(tab.path)
            if (!n || n === activeTask) continue
            const poll = m[n]
            if (poll) prefetchTaskDetail(n, poll)
          }
        })
        .catch(() => {})
    }
    tick()
    const iv = window.setInterval(tick, 7000)
    return () => {
      window.clearInterval(iv)
      ctrl.abort()
    }
    // activeId: re-tick immediately on a tab SWITCH, so the dot you just
    // navigated to reflects reality now instead of up to 7s later.
    // tabs: a newly opened tab joins the prefetch sweep right away.
  }, [show, anyTaskTab, activeId, tabs])

  if (!show) return null

  return (
    <div
      role="tablist"
      className="glass-bar edge-solid sticky top-0 z-40 flex h-11 items-center gap-1 overflow-x-auto border-b border-line px-2"
    >
      {tabs.map(t => {
        const active = t.id === activeId
        const tn = taskNumberOf(t.path)
        return (
          <div
            key={t.id}
            role="tab"
            aria-selected={active}
            onClick={() => switchTo(t.id)}
            className={clsx(
              'group flex min-w-[6rem] max-w-[13rem] shrink-0 cursor-pointer items-center gap-1.5 rounded-card px-3 py-1.5 text-[13px] transition-colors',
              active
                ? 'bg-paper text-ink shadow-soft'
                : 'text-ink-muted hover:bg-bubble hover:text-ink',
            )}
          >
            {tn && <StatusDot st={taskState[tn]} active={active} />}
            <span className="flex-1 truncate">{t.title || assistantName()}</span>
            <button
              type="button"
              aria-label="Close tab"
              onClick={e => {
                e.stopPropagation()
                closeTab(t.id)
              }}
              className={clsx(
                'shrink-0 rounded-full p-0.5 transition-colors hover:bg-line hover:text-red',
                active ? 'text-ink-muted' : 'text-ink-muted opacity-0 group-hover:opacity-100',
              )}
            >
              <X size={12} weight="bold" />
            </button>
          </div>
        )
      })}
      <button
        type="button"
        aria-label="New tab"
        onClick={newTab}
        className="ml-0.5 shrink-0 self-center rounded-card p-1.5 text-ink-muted transition-colors hover:bg-bubble hover:text-ink"
      >
        <Plus size={15} weight="bold" />
      </button>
    </div>
  )
}
