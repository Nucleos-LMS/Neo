import { useEffect, useRef } from 'react'
import { X } from '@phosphor-icons/react'

/* A bottom sheet on a phone, a centred panel on wider screens. Escape and
 * the scrim close it; focus lands on the close button. */
export function Sheet({
  title, onClose, children, footer, labelId = 'bot-sheet-title',
}: {
  title: string
  onClose: () => void
  children: React.ReactNode
  footer?: React.ReactNode
  labelId?: string
}) {
  const closeRef = useRef<HTMLButtonElement>(null)
  // Callers pass an inline onClose, so it is a new function on every render.
  // Keying the effect on it re-ran closeRef.focus() on EVERY keystroke in a
  // field inside the sheet: focus jumped to the X and iOS dropped the
  // keyboard (Avery: "can't type ... keyboard keeps hiding").
  // Focus once, on open; read the latest onClose through a ref.
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose
  useEffect(() => {
    closeRef.current?.focus()
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onCloseRef.current() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])
  return (
    <div className="va-fixed fixed inset-0 z-50 flex items-end justify-center sm:items-center sm:p-6">
      <div aria-hidden className="absolute inset-0 bg-ink/40" onClick={() => onCloseRef.current()} />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={labelId}
        className="va-cap relative flex max-h-[92dvh] w-full flex-col rounded-t-2xl border border-line bg-surface shadow-lift sm:max-w-lg sm:rounded-2xl"
      >
        <div className="flex items-center gap-3 border-b border-line px-4 py-3">
          <h2 id={labelId} className="min-w-0 flex-1 text-[16px] font-semibold text-ink">{title}</h2>
          <button
            ref={closeRef}
            type="button"
            onClick={() => onCloseRef.current()}
            aria-label="Close"
            className="grid size-9 shrink-0 place-items-center rounded-full text-ink-muted hover:bg-bubble hover:text-ink"
          >
            <X size={16} weight="bold" />
          </button>
        </div>
        <div className="overflow-y-auto px-4 py-3">{children}</div>
        {footer && (
          <div className="border-t border-line px-4 pb-[max(0.75rem,env(safe-area-inset-bottom))] pt-3">{footer}</div>
        )}
      </div>
    </div>
  )
}
