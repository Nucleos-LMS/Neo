import { useState } from 'react'

/** Disconnect, in two taps: the first says what it will do. It cannot be taken
 *  back, because the service is asked to end the access as well. */
export function DisconnectButton({ note, busy, onConfirm, className }: {
  note?: string | null
  busy?: boolean
  onConfirm: () => void
  className: string
}) {
  const [asking, setAsking] = useState(false)
  if (!asking) {
    return (
      <button type="button" disabled={busy} onClick={() => setAsking(true)} className={className}>
        Disconnect
      </button>
    )
  }
  return (
    <span className="flex basis-full flex-wrap items-center gap-2 rounded-lg bg-bubble px-3 py-2">
      {note && <span className="basis-full text-2xs text-ink-soft">{note}</span>}
      <button
        type="button"
        disabled={busy}
        onClick={() => { setAsking(false); onConfirm() }}
        className="rounded-full bg-red px-3 py-1 text-2xs font-medium text-on-red transition hover:brightness-110 disabled:opacity-50"
      >
        Confirm disconnect
      </button>
      <button
        type="button"
        onClick={() => setAsking(false)}
        className="rounded-full px-3 py-1 text-2xs font-medium text-ink-soft transition hover:text-ink"
      >
        Cancel
      </button>
    </span>
  )
}
