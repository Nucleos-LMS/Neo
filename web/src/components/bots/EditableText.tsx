import { useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { PencilSimple } from '@phosphor-icons/react'
import { DictationTextarea } from '../DictationTextarea'

/* Tap-to-edit. Display mode is a button showing the value; tapping turns it
 * into a field with Save / Cancel. Saving is optimistic: the editor closes
 * at once and the caller's onSave applies the change; if onSave resolves to
 * an error sentence (a 422, a dead network) the editor REOPENS with what
 * was typed and the sentence under it, so nothing typed is lost. */

export type Saver<T> = (value: T) => Promise<string | null>

export function EditableText({
  value, onSave, label, multiline = false, placeholder, className, inputClassName,
  numeric = false, validate, display, testId,
}: {
  value: string
  onSave: Saver<string>
  /** Accessible name of the field, e.g. "Name". */
  label: string
  multiline?: boolean
  placeholder?: string
  className?: string
  inputClassName?: string
  numeric?: boolean
  /** A local check before the request; return a sentence to refuse. */
  validate?: (v: string) => string | null
  /** Custom display rendering (defaults to the value or the placeholder). */
  display?: React.ReactNode
  testId?: string
}) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(value)
  const [error, setError] = useState<string | null>(null)
  const fieldRef = useRef<HTMLInputElement & HTMLTextAreaElement>(null)

  useEffect(() => {
    if (editing) {
      fieldRef.current?.focus()
      fieldRef.current?.select?.()
    }
  }, [editing])

  function open() {
    setDraft(value)
    setError(null)
    setEditing(true)
  }

  async function commit() {
    const v = draft.trim()
    if (v === value.trim()) { setEditing(false); setError(null); return }
    const bad = validate?.(v) ?? null
    if (bad) { setError(bad); return }
    setEditing(false)
    setError(null)
    const err = await onSave(v)
    if (err) {
      setDraft(v)
      setError(err)
      setEditing(true)
    }
  }

  if (!editing) {
    return (
      <span className={clsx('block', className)}>
        <button
          type="button"
          onClick={open}
          data-testid={testId}
          title={`Edit ${label.toLowerCase()}`}
          className="group inline-flex max-w-full items-start gap-1.5 rounded-md text-left hover:bg-bubble/60 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
        >
          <span className={clsx('min-w-0 whitespace-pre-wrap break-words', !value && 'text-ink-muted')}>
            {display ?? (value || placeholder || `Add ${label.toLowerCase()}`)}
          </span>
          <PencilSimple aria-hidden size={13} className="mt-[0.3em] shrink-0 text-ink-muted opacity-60 group-hover:opacity-100" />
        </button>
        {error && <span role="alert" className="mt-1 block text-[12px] text-red-deep">{error}</span>}
      </span>
    )
  }

  const common = {
    'aria-label': label,
    value: draft,
    placeholder,
    onChange: (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => setDraft(e.target.value),
    onKeyDown: (e: React.KeyboardEvent) => {
      if (e.key === 'Escape') { e.preventDefault(); setEditing(false); setError(null) }
      if (e.key === 'Enter' && (!multiline || e.metaKey || e.ctrlKey)) { e.preventDefault(); void commit() }
    },
    className: clsx(
      'w-full rounded-card border border-line bg-paper px-3 py-2 text-[15px] text-ink focus:border-blue focus:outline-none',
      inputClassName,
    ),
  }
  return (
    <span className={clsx('block', className)}>
      {multiline ? (
        <DictationTextarea ref={fieldRef} rows={4} aria-label={label} value={draft} placeholder={placeholder}
          onChange={setDraft} onKeyDown={common.onKeyDown} micLabel={`Dictate ${label.toLowerCase()}`}
          boxClassName={inputClassName} />
      ) : (
        <input ref={fieldRef} type="text" inputMode={numeric ? 'decimal' : undefined} {...common} />
      )}
      {error && <span role="alert" className="mt-1 block text-[12px] text-red-deep">{error}</span>}
      <span className="mt-2 flex gap-2">
        <button type="button" onClick={() => void commit()}
          className="h-9 rounded-pill bg-ink px-4 text-[13px] font-medium text-canvas">Save</button>
        <button type="button" onClick={() => { setEditing(false); setError(null) }}
          className="h-9 rounded-pill px-3 text-[13px] font-medium text-ink-soft hover:bg-bubble">Cancel</button>
      </span>
    </span>
  )
}
