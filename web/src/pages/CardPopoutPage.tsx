import { useCallback, useEffect, useState } from 'react'
import { ArrowSquareIn } from '@phosphor-icons/react'
import type { Msg } from '../lib/api'
import { addPin, getCard } from '../lib/api'
import { announcePopIn } from '../lib/cardDock'
import { LiveActionCard } from '../components/live/PinDock'

/**
 * A card popped out into its own window. It renders
 * the REAL card bound to its home task — the same LiveActionCard the tray
 * uses — so acting here settles the one card in the thread. "Pop back in"
 * re-pins it (server order: top of the tray), tells the thread window to open
 * its tray, and closes this window.
 */
const POLL_MS = 5000

export function CardPopoutPage({ task, cardId }: { task: number; cardId: string }) {
  const [msg, setMsg] = useState<Msg | null>(null)
  const [title, setTitle] = useState(`Task ${task}`)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(
    async (signal?: AbortSignal) => {
      try {
        const r = await getCard(task, cardId, signal)
        setMsg(r.message)
        setTitle(r.title)
        setError(null)
      } catch (e) {
        if ((e as { name?: string })?.name === 'AbortError') return
        // Keep the last good card on a transient failure; say so only when
        // there is nothing to show.
        setError('This card isn’t readable right now.')
      }
    },
    [task, cardId],
  )

  useEffect(() => {
    const ac = new AbortController()
    void load(ac.signal)
    // Cards settle and get re-emitted; the browser card polls its own frames,
    // this keeps every other state (connected, sent) current too.
    const t = window.setInterval(() => void load(), POLL_MS)
    return () => {
      ac.abort()
      window.clearInterval(t)
    }
  }, [load])

  useEffect(() => {
    document.title = `${title} · Neo`
  }, [title])

  async function popBackIn() {
    if (busy) return
    setBusy(true)
    try {
      await addPin(task, cardId)
      announcePopIn(task, cardId)
      try {
        window.opener?.focus()
      } catch {
        /* focus can be refused; the tray still opened */
      }
      window.close()
      // window.close() is refused for a window the user opened by hand
      // (pasted URL); fall back to the thread itself.
      window.setTimeout(() => {
        window.location.href = `${import.meta.env.BASE_URL.replace(/\/$/, '')}/tasks/${task}`
      }, 300)
    } catch {
      setError('Couldn’t pop it back in. Try again.')
      setBusy(false)
    }
  }

  return (
    <div className="flex min-h-dvh flex-col bg-paper">
      <header className="flex items-center gap-2 border-b border-line px-3 py-2">
        <a
          href={`${import.meta.env.BASE_URL.replace(/\/$/, '')}/tasks/${task}`}
          target="_blank"
          rel="noreferrer"
          className="min-w-0 flex-1 truncate text-xs font-medium text-ink-soft hover:text-ink hover:underline"
        >
          {title} <span className="text-ink-muted">#{task}</span>
        </a>
        <button
          type="button"
          onClick={() => void popBackIn()}
          disabled={busy}
          className="inline-flex shrink-0 items-center gap-1.5 rounded-pill border border-line px-3 py-1 text-xs font-medium text-ink hover:bg-bubble focus:outline-none focus-visible:ring-2 focus-visible:ring-blue disabled:opacity-50"
        >
          <ArrowSquareIn size={14} />
          Pop back in
        </button>
      </header>
      <main className="flex-1 overflow-y-auto p-3 [&_.px-4.sm\\:px-8]:px-0 [&_article]:ml-0 [&_article]:max-w-none">
        {msg ? (
          <LiveActionCard task={task} message={msg} reload={() => void load()} />
        ) : (
          <p className="py-10 text-center text-2xs text-ink-muted">
            {error ?? 'Loading the card…'}
          </p>
        )}
      </main>
    </div>
  )
}
