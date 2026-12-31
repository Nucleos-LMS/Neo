import { useState } from 'react'
import clsx from 'clsx'
import { ArrowSquareOut, PushPin, SidebarSimple } from '@phosphor-icons/react'
import { openDock, popOut } from '../../lib/cardDock'
import { usePins } from '../../hooks/usePins'

/**
 * Wraps a card in the thread with a small pin toggle (the owner:
 * "pin cards I want to keep seeing and don't need to keep scrolling up for
 * them"). The button floats in the card's left gutter (cards indent ml-12)
 * and exists ONLY on hover / tap / keyboard focus — never at rest, pinned or
 * not. The pin itself is a POINTER stored
 * server-side, scoped per thread — see usePins / GET /api/pins.
 */
export function Pinnable({
  taskNumber,
  cardId,
  dockable = false,
  what = 'card',
  side = 'left',
  children,
}: {
  /** What the pin labels itself as ("Pin this message"). */
  what?: 'card' | 'message'
  /** Which gutter the button floats in. Neo's messages put their avatar in
   *  the left gutter, so their pin sits on the right. */
  side?: 'left' | 'right'

  taskNumber: number | string
  cardId?: string | null
  /** Browser-run and sign-in cards also get "open in
   *  tray" (pin to the TOP + open the tray) and "pop out" (own window). */
  dockable?: boolean
  children: React.ReactNode
}) {
  const { pin, unpin, isPinned } = usePins()
  const [busy, setBusy] = useState(false)
  const id = (cardId || '').trim()
  if (!id) return <>{children}</>
  const pinned = isPinned(taskNumber, id)

  async function toggle() {
    if (busy) return
    setBusy(true)
    try {
      if (pinned) await unpin(taskNumber, id)
      else await pin(taskNumber, id)
    } catch {
      // A failed pin is a nicety lost, not a broken thread — swallow it.
    } finally {
      setBusy(false)
    }
  }

  async function openInTray() {
    if (busy) return
    setBusy(true)
    try {
      // Re-pinning moves an existing pin to the top — the server's order.
      await pin(taskNumber, id)
      openDock()
    } catch {
      /* same as toggle: a lost nicety, not a broken thread */
    } finally {
      setBusy(false)
    }
  }

  const hoverBtn = clsx(
    'absolute left-2 z-10 rounded-pill border border-line bg-paper p-1.5 shadow-soft',
    'pointer-events-none opacity-0 transition-opacity',
    'group-hover/pin:pointer-events-auto group-hover/pin:opacity-100',
    'focus:outline-none focus-visible:pointer-events-auto focus-visible:opacity-100 focus-visible:ring-2 focus-visible:ring-blue',
    'text-ink-soft hover:text-ink',
  )

  return (
    <div className="group/pin relative">
      {children}
      <button
        type="button"
        aria-label={pinned ? `Unpin this ${what}` : `Pin this ${what}`}
        aria-pressed={pinned}
        title={pinned ? 'Unpin from the side dock' : 'Pin to the side dock'}
        disabled={busy}
        onClick={() => void toggle()}
        className={clsx(
          // The pin is NOT part of the card at rest (the owner:
          // "pin button should be there only on click or hover over it"):
          // invisible AND untappable until the card is hovered / tapped or
          // the button itself is keyboard-focused — pointer-events gating
          // keeps the hidden button from swallowing stray taps on phones.
          'absolute top-1.5 z-10 rounded-pill border border-line bg-paper p-1.5 shadow-soft',
          'pointer-events-none opacity-0 transition-opacity',
          'group-hover/pin:pointer-events-auto group-hover/pin:opacity-100',
          'focus:outline-none focus-visible:pointer-events-auto focus-visible:opacity-100 focus-visible:ring-2 focus-visible:ring-blue',
          side === 'right' ? 'right-2' : 'left-2',
          pinned ? 'text-blue' : 'text-ink-soft hover:text-ink',
        )}
      >
        <PushPin size={14} weight={pinned ? 'fill' : 'regular'} />
      </button>
      {dockable && (
        <>
          <button
            type="button"
            aria-label="Open this card in the tray"
            title="Open in tray"
            disabled={busy}
            onClick={() => void openInTray()}
            className={clsx(hoverBtn, 'top-10')}
          >
            <SidebarSimple size={14} mirrored />
          </button>
          <button
            type="button"
            aria-label="Pop this card out into its own window"
            title="Pop out"
            onClick={() => popOut(taskNumber, id)}
            className={clsx(hoverBtn, 'top-[4.625rem]')}
          >
            <ArrowSquareOut size={14} />
          </button>
        </>
      )}
    </div>
  )
}
