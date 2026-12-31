import { useState } from 'react'
import { CardFooter } from './CardChrome'
import { CheckCircle, Warning, XCircle } from '@phosphor-icons/react'
import clsx from 'clsx'
import { StatePill } from '../ui'
import { dismissAction } from '../../lib/api'

/**
 * An action that needs the user's explicit confirmation before Neo runs it
 * (e.g. a sensitive write or a thread share). Rendered in the artifact card
 * treatment with Confirm wired to the API, plus Dismiss (
 * the share card offered no way to say no) — dismissing stamps the card so
 * the action never runs and the card stays visibly declined.
 */
export function ActionConfirmCard({
  taskNumber,
  actionId,
  body,
  confirmed: confirmedProp,
  dismissed: dismissedProp,
  onConfirm,
  onDismiss,
}: {
  taskNumber: number | string
  actionId: string
  body: string | undefined
  confirmed?: boolean
  dismissed?: boolean
  onConfirm: () => Promise<void>
  /** Parent-owned dismiss (patches the message row so the state survives
   *  navigation); falls back to calling the API directly when absent. */
  onDismiss?: () => Promise<void>
}) {
  const [confirming, setConfirming] = useState(false)
  // The props are the source of truth (they come from the server row, which
  // persists the answer); local state only covers the optimistic beat between
  // the click succeeding and the parent/poll refreshing the message. Copying
  // the prop into state at mount froze the card on whatever the (possibly
  // stale cached) first render said — a confirmed/declined card re-rendered
  // with live buttons after navigating away and back.
  const [confirmedLocal, setConfirmedLocal] = useState(false)
  const [dismissing, setDismissing] = useState(false)
  const [dismissedLocal, setDismissedLocal] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const confirmed = !!confirmedProp || confirmedLocal
  const dismissed = !!dismissedProp || dismissedLocal

  async function handle() {
    setConfirming(true)
    setError(null)
    try {
      await onConfirm()
      setConfirmedLocal(true)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Confirm failed')
    } finally {
      setConfirming(false)
    }
  }

  async function handleDismiss() {
    setDismissing(true)
    setError(null)
    try {
      if (onDismiss) await onDismiss()
      else await dismissAction(taskNumber, actionId)
      setDismissedLocal(true)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Dismiss failed')
    } finally {
      setDismissing(false)
    }
  }

  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label="Action needs confirmation"
        className="ml-12 max-w-[40rem] overflow-hidden rounded-card border border-line2 bg-paper shadow-soft"
      >
        <header className="flex items-center gap-2 border-b border-line bg-sand-soft/40 px-4 py-2.5 text-2xs uppercase tracking-wide text-ink-soft">
          <Warning size={14} weight="duotone" className="text-orange" />
          Confirm to continue
        </header>
        <div className="px-4 py-3">
          <p
            className={clsx(
              'whitespace-pre-wrap text-[15px] leading-relaxed',
              dismissed ? 'text-ink-muted' : 'text-ink',
            )}
          >
            {body ?? 'Neo needs your confirmation before proceeding.'}
          </p>
        </div>
        <CardFooter>
          {confirmed ? (
            <StatePill tone="green" size="md" className="shrink-0 whitespace-nowrap">
              <CheckCircle size={14} weight="fill" />
              Confirmed
            </StatePill>
          ) : dismissed ? (
            <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill bg-bubble px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink-muted">
              <XCircle size={14} weight="fill" />
              Dismissed
            </span>
          ) : (
            <>
              <button
                type="button"
                onClick={handleDismiss}
                disabled={dismissing || confirming}
                className={clsx(
                  'inline-flex items-center gap-1.5 rounded-pill border border-line px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink-soft',
                  'transition-colors duration-[var(--duration-base)] ease-humanist',
                  'focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
                  dismissing ? 'opacity-60 cursor-wait' : 'hover:text-ink',
                )}
              >
                {dismissing ? 'Dismissing…' : 'No thanks'}
              </button>
              <button
                type="button"
                onClick={handle}
                disabled={confirming || dismissing}
                className={clsx(
                  'inline-flex items-center gap-1.5 rounded-pill bg-ink px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-canvas',
                  'transition-colors duration-[var(--duration-base)] ease-humanist',
                  'focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
                  confirming ? 'opacity-60 cursor-wait' : 'hover:brightness-110',
                )}
              >
                {confirming ? 'Confirming…' : 'Confirm'}
              </button>
            </>
          )}
        </CardFooter>
        {error && <p className="px-4 pb-2 text-2xs text-red">{error}</p>}
      </article>
    </div>
  )
}
