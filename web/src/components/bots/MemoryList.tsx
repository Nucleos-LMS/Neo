import { useState } from 'react'
import { Trash } from '@phosphor-icons/react'
import type { Memory } from '../../pages/bots/types'
import { relTime } from '../../pages/bots/format'
import { EditableText } from './EditableText'

/* What the bot has learned: tap a fact to rewrite it, the bin to forget it
 * (a second tap confirms). */
export function MemoryList({
  memory, onSave, onDelete,
}: {
  memory: Memory[]
  onSave: (id: Memory['id'], fact: string) => Promise<string | null>
  onDelete: (id: Memory['id']) => Promise<string | null>
}) {
  const [confirm, setConfirm] = useState<Memory['id'] | null>(null)
  const [error, setError] = useState<string | null>(null)
  if (memory.length === 0) {
    return <p className="text-[13px] text-ink-muted">Nothing learned yet. Memory fills in as rounds are graded.</p>
  }
  return (
    <>
      <ul className="divide-y divide-line text-[13px]">
        {memory.map(m => (
          <li key={m.id} className="flex items-start gap-2 py-2" data-testid={`memory-${m.id}`}>
            <div className="min-w-0 flex-1">
              <EditableText label="Fact" value={m.fact} multiline className="text-ink"
                onSave={v => onSave(m.id, v)} validate={v => (v ? null : 'A fact cannot be empty. Use delete to forget it.')} />
              <p className="mt-0.5 text-[11px] text-ink-muted">
                {[m.source_round != null ? `from round #${m.source_round}` : null,
                  Number.isFinite(m.confidence) ? `${Math.round(m.confidence * 100)}% sure` : null,
                  relTime(m.created_at)].filter(Boolean).join(' · ')}
              </p>
            </div>
            {confirm === m.id ? (
              <span className="flex shrink-0 items-center gap-1">
                <button type="button" onClick={() => setConfirm(null)} className="h-8 rounded-pill px-2 text-[12px] text-ink-soft hover:bg-bubble">Keep</button>
                <button
                  type="button"
                  onClick={async () => { setConfirm(null); setError(null); const e = await onDelete(m.id); if (e) setError(e) }}
                  className="h-8 rounded-pill bg-red px-3 text-[12px] font-semibold text-on-red"
                >
                  Forget
                </button>
              </span>
            ) : (
              <button type="button" aria-label="Delete fact" onClick={() => setConfirm(m.id)}
                className="grid size-8 shrink-0 place-items-center rounded-full text-ink-muted hover:bg-bubble hover:text-red-deep">
                <Trash size={14} />
              </button>
            )}
          </li>
        ))}
      </ul>
      {error && <p role="alert" className="mt-1 text-[12px] text-red-deep">{error}</p>}
    </>
  )
}
