import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Check, LinkSimple, WarningCircle } from '@phosphor-icons/react'

/** Absolute link to a task page on this Neo host. */
export function taskLink(taskNumber: number | string): string {
  return `${window.location.origin}${import.meta.env.BASE_URL}tasks/${encodeURIComponent(String(taskNumber))}`
}

type Toast = { ok: boolean; text: string }

/**
 * Hyperlink button to the RIGHT of the participants "+" (Avery:
 * "to right of the sharing plus button is a hyperlink button that copies the
 * thread url to clipboard and shows a toast if successful or otherwise").
 * The link only opens for people already on the thread, so copying it grants
 * nothing; sharing stays the "+" control.
 */
export function CopyTaskLinkButton({ taskNumber }: { taskNumber: number | string }) {
  const [toast, setToast] = useState<Toast | null>(null)
  const timer = useRef<number | undefined>(undefined)
  useEffect(() => () => window.clearTimeout(timer.current), [])
  const show = (t: Toast) => {
    setToast(t)
    window.clearTimeout(timer.current)
    timer.current = window.setTimeout(() => setToast(null), t.ok ? 1800 : 4000)
  }
  const copy = async () => {
    const link = taskLink(taskNumber)
    try {
      if (!navigator.clipboard?.writeText) throw new Error('no clipboard')
      await navigator.clipboard.writeText(link)
      show({ ok: true, text: 'Link copied' })
    } catch {
      show({ ok: false, text: "Couldn't copy the link" })
    }
  }
  return (
    <>
      <button
        type="button"
        onClick={copy}
        aria-label="Copy link to this thread"
        title="Copy link"
        data-copy-task-link=""
        className="shrink-0 rounded-pill border border-line p-1 text-ink-muted transition-colors hover:text-ink"
      >
        {toast?.ok ? <Check size={10} weight="bold" className="text-ok" /> : <LinkSimple size={10} weight="bold" />}
      </button>
      {toast && createPortal(
        <div
          role="status"
          aria-live="polite"
          data-copy-task-link-toast={toast.ok ? 'ok' : 'error'}
          className="pointer-events-none fixed inset-x-0 bottom-[calc(6rem_+_env(safe-area-inset-bottom))] z-[1000] flex justify-center px-4"
        >
          <span className="flex items-center gap-1.5 rounded-pill bg-ink px-3 py-1.5 text-xs font-medium text-paper shadow-lg">
            {toast.ok
              ? <Check size={13} weight="bold" />
              : <WarningCircle size={13} weight="bold" />}
            {toast.text}
          </span>
        </div>,
        document.body,
      )}
    </>
  )
}
