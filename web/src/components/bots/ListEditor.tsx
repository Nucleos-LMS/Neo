import { useState } from 'react'
import { Plus, Trash } from '@phosphor-icons/react'
import { EditableText, type Saver } from './EditableText'

/* An editable list of short strings (charter rules, skills). Every change
 * saves the WHOLE list through onSave, optimistically; a refusal shows the
 * server's sentence under the list (the caller rolls the list back). */
export function ListEditor({
  items, onSave, noun, empty, testId,
}: {
  items: string[]
  onSave: Saver<string[]>
  /** Singular noun for labels: "rule", "skill". */
  noun: string
  empty?: string
  testId?: string
}) {
  const [adding, setAdding] = useState(false)
  const [draft, setDraft] = useState('')
  const [error, setError] = useState<string | null>(null)

  async function saveList(next: string[]): Promise<string | null> {
    setError(null)
    const err = await onSave(next)
    if (err) setError(err)
    return err
  }

  async function add() {
    const v = draft.trim()
    if (!v) { setAdding(false); return }
    setAdding(false)
    setDraft('')
    const err = await saveList([...items, v])
    if (err) { setDraft(v); setAdding(true) }
  }

  return (
    <div data-testid={testId}>
      {items.length === 0 && !adding && empty && <p className="text-[13px] text-ink-muted">{empty}</p>}
      <ul className="space-y-1">
        {items.map((it, i) => (
          <li key={`${i}:${it}`} className="flex items-start gap-2 rounded-card border border-line px-2.5 py-1.5">
            <span className="mt-[0.45em] size-1.5 shrink-0 rounded-full bg-ink-muted" aria-hidden />
            <EditableText
              className="min-w-0 flex-1 text-[13px] text-ink"
              label={`${noun} ${i + 1}`}
              value={it}
              multiline
              onSave={v => saveList(items.map((x, j) => (j === i ? v : x)))}
            />
            <button
              type="button"
              aria-label={`Delete ${noun} ${i + 1}`}
              onClick={() => void saveList(items.filter((_, j) => j !== i))}
              className="grid size-8 shrink-0 place-items-center rounded-full text-ink-muted hover:bg-bubble hover:text-red-deep"
            >
              <Trash size={14} />
            </button>
          </li>
        ))}
      </ul>
      {adding ? (
        <div className="mt-2">
          <input
            autoFocus
            aria-label={`New ${noun}`}
            value={draft}
            onChange={e => setDraft(e.target.value)}
            onKeyDown={e => {
              if (e.key === 'Enter') { e.preventDefault(); void add() }
              if (e.key === 'Escape') { setAdding(false); setDraft('') }
            }}
            placeholder={`Type a ${noun}`}
            className="w-full rounded-card border border-line bg-paper px-3 py-2 text-[15px] text-ink focus:border-blue focus:outline-none"
          />
          <div className="mt-2 flex gap-2">
            <button type="button" onClick={() => void add()} className="h-9 rounded-pill bg-ink px-4 text-[13px] font-medium text-canvas">Add</button>
            <button type="button" onClick={() => { setAdding(false); setDraft('') }} className="h-9 rounded-pill px-3 text-[13px] font-medium text-ink-soft hover:bg-bubble">Cancel</button>
          </div>
        </div>
      ) : (
        <button
          type="button"
          onClick={() => setAdding(true)}
          className="mt-2 inline-flex h-9 items-center gap-1.5 rounded-pill px-2 text-[13px] font-medium text-blue-deep hover:bg-bubble"
        >
          <Plus size={13} weight="bold" /> Add {noun}
        </button>
      )}
      {error && <p role="alert" className="mt-1 text-[12px] text-red-deep">{error}</p>}
    </div>
  )
}
