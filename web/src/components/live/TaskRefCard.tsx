import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { ChatCircleText, CaretRight } from '@phosphor-icons/react'
import { ApiError, getTaskCard, getTasks, type TaskCard } from '../../lib/api'
import { couldBeTask, maxKnownTask } from '../../lib/knownTasks'
import { useNearViewport } from '../../lib/nearViewport'

/**
 * ONE FETCH PER NUMBER PER PAGE LOAD. Opening one
 * long task fired 85 /card lookups, 64 of them 404s for run ids like #6105, and
 * every re-render asked again. Now:
 *  - a number past the highest task this viewer has been shown is never
 *    fetched (knownTasks.couldBeTask);
 *  - every answer — the card, or "not a task you can open" (404/403) — is
 *    kept here for the life of the page, and concurrent asks share one
 *    request;
 *  - a transient failure (network, 5xx) is NOT remembered, so a later render
 *    can try again.
 */
const cardCache = new Map<number, Promise<TaskCard | null>>()

/** Test seam. */
export function resetTaskRefCache(): void {
  cardCache.clear()
  listLoad = null
}

let listLoad: Promise<void> | null = null

/** With no task list seen yet, load it once (it is the same /api/tasks the
 *  sidebar polls; ETag'd and single-flight on the server) so the bound
 *  applies. Never waits more than 3 s. */
function ensureTaskList(): Promise<void> {
  if (maxKnownTask() > 0) return Promise.resolve()
  if (!listLoad) {
    listLoad = getTasks()
      .then(() => undefined)
      .catch(() => undefined)
  }
  return Promise.race([listLoad, new Promise<void>(r => setTimeout(r, 3000))])
}

export function loadTaskCard(n: number): Promise<TaskCard | null> {
  const hit = cardCache.get(n)
  if (hit) return hit
  const p = ensureTaskList().then(() => {
    if (!couldBeTask(n)) return null
    return getTaskCard(n).catch((e: unknown) => {
      const status = e instanceof ApiError ? e.status : 0
      if (status !== 404 && status !== 403) cardCache.delete(n)
      return null
    })
  })
  cardCache.set(n, p)
  return p
}

/**
 * A jump card for a task referenced from inside another thread.
 * When a message mentions "#2040", this renders that task's
 * already-generated icon, title, subtitle, and message count as a tappable
 * card linking straight to it. Fetches the light /card endpoint (once per
 * number per page, only when the mention scrolls near the viewport); renders
 * nothing while loading or if the task isn't accessible (so a stray "#1"
 * just stays inline text with no broken card).
 */
export function TaskRefCard({ taskNumber }: { taskNumber: number }) {
  const [card, setCard] = useState<TaskCard | null>(null)
  const [dead, setDead] = useState(false)
  const probe = useRef<HTMLSpanElement | null>(null)
  const near = useNearViewport(probe)

  useEffect(() => {
    if (!near) return
    let live = true
    loadTaskCard(taskNumber).then(c => {
      if (!live) return
      if (c) setCard(c)
      else setDead(true)
    })
    return () => {
      live = false
    }
  }, [taskNumber, near])

  if (!near) return <span ref={probe} aria-hidden className="block h-px" />
  if (dead || !card) return null

  return (
    <Link
      to={`/tasks/${taskNumber}`}
      className="mt-2 flex items-center gap-2.5 rounded-card border border-line bg-paper/70 px-3 py-2 no-underline transition-colors hover:bg-bubble"
    >
      {card.icon_url ? (
        <img src={card.icon_url} alt="" className="size-7 shrink-0 rounded-lg object-cover" />
      ) : (
        <span className="grid size-7 shrink-0 place-items-center rounded-lg bg-bubble text-ink-soft">
          <ChatCircleText size={15} weight="duotone" />
        </span>
      )}
      <span className="min-w-0 flex-1">
        <span className="flex items-center gap-1.5">
          <span className="text-2xs font-semibold tabular-nums text-ink-muted">#{taskNumber}</span>
          <span className="truncate text-[13px] font-medium text-ink">{card.title || `Task ${taskNumber}`}</span>
        </span>
        {card.subtitle && (
          <span className="mt-0.5 block truncate text-2xs text-ink-soft">{card.subtitle}</span>
        )}
      </span>
      {card.msg_count != null && (
        <span className="shrink-0 text-2xs tabular-nums text-ink-muted">{card.msg_count} msg{card.msg_count === 1 ? '' : 's'}</span>
      )}
      <CaretRight size={13} weight="bold" className="shrink-0 text-ink-muted" />
    </Link>
  )
}

/** Pull distinct task references (#NNNN, 3-5 digits) out of a message body.
 *  Excludes the current task so a thread never cards itself. */
export function taskRefsIn(text: string | undefined, selfTaskNumber?: number): number[] {
  if (!text) return []
  const out: number[] = []
  const seen = new Set<number>()
  const re = /#(\d{3,5})\b/g
  let m: RegExpExecArray | null
  while ((m = re.exec(text)) !== null) {
    const n = Number(m[1])
    if (n && n !== selfTaskNumber && !seen.has(n)) {
      seen.add(n)
      out.push(n)
    }
  }
  return out
}
