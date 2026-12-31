import clsx from 'clsx'
import { useEffect, useRef, useState } from 'react'
import { PencilSimple as PencilIcon } from '@phosphor-icons/react'
import { fmtMsgTime } from '../lib/live'

/** One prior version of an edited message (server: message_edits). */
export type MessageVersion = { body: string; edited_at: number }

/** EDIT A SENT MESSAGE. The pencil sits in the meta row next to
 *  the reaction trigger — same "meta-row trigger on every surface" rule as
 *  reacting, so it is a plain tap on a phone (no long-press, which selects
 *  text). Only rendered for the viewer's OWN messages; the server enforces
 *  the same (PATCH /api/tasks/{n}/messages/{id} is author-only). */
export function EditTrigger({ onClick }: { onClick: () => void }) {
  return (
    <button
      type="button"
      aria-label="Edit message"
      title="Edit"
      onClick={onClick}
      className="inline-flex items-center justify-center rounded-full p-1 text-ink-muted transition-colors hover:bg-sage-soft hover:text-ink-soft focus:outline-none focus-visible:ring-2 focus-visible:ring-sage"
    >
      <PencilIcon size={14} weight="duotone" />
    </button>
  )
}

/** The inline editor that replaces the bubble's text while editing.
 *  ⌘/Ctrl+Enter saves, Escape cancels. A save that fails keeps the editor
 *  open with the error so nothing typed is lost. */
export function MessageEditor({
  initial,
  onSave,
  onCancel,
}: {
  initial: string
  onSave: (text: string) => Promise<void>
  onCancel: () => void
}) {
  const [text, setText] = useState(initial)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const ref = useRef<HTMLTextAreaElement>(null)

  useEffect(() => {
    const el = ref.current
    if (!el) return
    el.focus()
    el.setSelectionRange(el.value.length, el.value.length)
  }, [])
  // Grow with the text (no inner scrollbar for a normal message).
  useEffect(() => {
    const el = ref.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 320)}px`
  }, [text])

  const unchanged = text.trim() === initial.trim()
  const save = async () => {
    if (saving || !text.trim()) return
    if (unchanged) return onCancel()
    setSaving(true)
    setError(null)
    try {
      await onSave(text)
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : "Couldn't save the edit")
      setSaving(false)
    }
  }

  return (
    <div className="w-full min-w-[min(18rem,80vw)]" data-testid="message-editor">
      <textarea
        ref={ref}
        value={text}
        aria-label="Edit your message"
        onChange={e => setText(e.target.value)}
        onKeyDown={e => {
          if (e.key === 'Escape') {
            e.preventDefault()
            onCancel()
          } else if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
            e.preventDefault()
            void save()
          }
        }}
        rows={2}
        className="block w-full resize-none rounded-md border border-line bg-paper px-2.5 py-1.5 text-[15px] leading-[1.55] text-ink focus:border-sage focus:outline-none focus:ring-2 focus:ring-sage/40"
      />
      {error && (
        <p role="alert" className="mt-1 text-2xs text-red">
          {error}
        </p>
      )}
      <div className="mt-1.5 flex items-center justify-end gap-2">
        <button
          type="button"
          onClick={onCancel}
          disabled={saving}
          className="rounded-full px-3 py-1 text-xs font-medium text-ink-soft hover:bg-sage-soft"
        >
          Cancel
        </button>
        <button
          type="button"
          onClick={() => void save()}
          disabled={saving || !text.trim()}
          className={clsx(
            'rounded-full bg-ink px-3 py-1 text-xs font-medium text-paper',
            (saving || !text.trim()) && 'opacity-50',
          )}
        >
          {saving ? 'Saving…' : 'Save'}
        </button>
      </div>
    </div>
  )
}

/** The small "edited" marker in the meta row. Tapping it reveals the
 *  previous version(s) under the bubble, newest first. */
export function EditedMarker({
  editedAt,
  open,
  onToggle,
}: {
  editedAt?: number
  open: boolean
  onToggle: () => void
}) {
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-expanded={open}
      title={editedAt ? `Edited ${fmtMsgTime(editedAt)}` : 'Edited'}
      className="text-2xs italic text-ink-muted underline-offset-2 hover:text-ink-soft hover:underline"
    >
      edited
    </button>
  )
}

export function EditHistory({ versions }: { versions: MessageVersion[] }) {
  const newestFirst = [...versions].reverse()
  return (
    <div
      className="mt-1.5 w-full max-w-full rounded-md border border-dashed border-line bg-paper/60 px-3 py-2 text-left"
      data-testid="edit-history"
    >
      <div className="mb-1 text-2xs font-medium uppercase tracking-wide text-ink-muted">
        {versions.length === 1 ? 'Previous version' : `Previous versions (${versions.length})`}
      </div>
      <ol className="space-y-1.5">
        {newestFirst.map((v, i) => (
          <li key={`${v.edited_at}-${i}`} className="text-[13.5px] leading-[1.5] text-ink-soft">
            <span className="mr-1.5 text-2xs text-ink-muted tnum">
              until {fmtMsgTime(v.edited_at)}
            </span>
            <span className="whitespace-pre-wrap break-words line-through decoration-ink-muted/40">
              {v.body}
            </span>
          </li>
        ))}
      </ol>
    </div>
  )
}
