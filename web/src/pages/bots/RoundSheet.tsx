import { useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { CheckCircle, X, XCircle } from '@phosphor-icons/react'
import { Markdown } from '../../components/Markdown'
import { getRound } from './api'
import type { Check, Round } from './types'
import { absTime, isLive, kindLabel, usd } from './format'
import { GradeChip } from './parts'
import { stripBotFences } from '../../components/bots/planText'

export const POLL_MS = 5000

/* The round detail sheet: a bottom sheet on a phone, a centred panel on
 * wider screens. Shows the round's output markdown and its L1/L2 checks,
 * and keeps polling while the round is still queued, running or grading. */

export function RoundSheet({ slug, roundId, onClose }: { slug: string; roundId: number; onClose: () => void }) {
  const [round, setRound] = useState<Round | null>(null)
  const [error, setError] = useState<string | null>(null)
  const closeRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    let alive = true
    let timer: ReturnType<typeof setTimeout> | undefined
    const ac = new AbortController()
    const tick = async () => {
      try {
        const r = await getRound(slug, roundId, ac.signal)
        if (!alive) return
        setRound(r.round)
        setError(null)
        if (isLive(r.round)) timer = setTimeout(tick, POLL_MS)
      } catch (e) {
        if (!alive || (e as { name?: string }).name === 'AbortError') return
        setError(e instanceof Error ? e.message : 'Could not load this round.')
      }
    }
    tick()
    return () => { alive = false; ac.abort(); if (timer) clearTimeout(timer) }
  }, [slug, roundId])

  useEffect(() => {
    closeRef.current?.focus()
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  return (
    <div className="va-fixed fixed inset-0 z-40 flex items-end justify-center sm:items-center sm:p-6">
      <div aria-hidden className="absolute inset-0 bg-ink/40" onClick={onClose} />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="round-sheet-title"
        className="va-cap relative flex max-h-[90dvh] w-full flex-col rounded-t-2xl border border-line bg-surface shadow-lift sm:max-w-2xl sm:rounded-2xl"
      >
        <div className="flex items-start gap-3 border-b border-line px-4 py-3">
          <div className="min-w-0 flex-1">
            <h2 id="round-sheet-title" className="text-[16px] font-semibold text-ink">
              Round #{roundId}{round ? `: ${kindLabel(round.kind)}` : ''}
            </h2>
            {round && (
              <p className="mt-0.5 text-2xs text-ink-muted tnum">
                {[round.model, absTime(round.started_at), round.cost_usd != null ? usd(round.cost_usd) : null]
                  .filter(Boolean)
                  .join(' · ')}
              </p>
            )}
          </div>
          {round && <GradeChip round={{ ...round, grade: summary(round) }} />}
          <button
            ref={closeRef}
            type="button"
            onClick={onClose}
            aria-label="Close round"
            className="grid size-8 shrink-0 place-items-center rounded-full text-ink-muted hover:bg-bubble hover:text-ink"
          >
            <X size={16} weight="bold" />
          </button>
        </div>

        <div className="overflow-y-auto px-4 pb-[max(1rem,env(safe-area-inset-bottom))] pt-3">
          {error ? (
            <p role="alert" className="text-[13px] text-red-deep">{error}</p>
          ) : !round ? (
            <p className="text-[13px] text-ink-muted">Loading round…</p>
          ) : (
            <>
              {isLive(round) && (
                <p className="mb-3 rounded-card bg-blue-soft px-3 py-2 text-[13px] text-blue-deep" aria-live="polite">
                  {round.state === 'grading' ? 'Grading the plan…' : round.state === 'queued' ? 'Queued. Starting soon…' : 'Working on it…'}
                </p>
              )}
              {round.grade && (
                <div className="mb-4 space-y-3">
                  <Checklist title="L1 checks" checks={round.grade.l1} />
                  {round.grade.l2 && <Checklist title="L2 checks" checks={round.grade.l2} />}
                </div>
              )}
              {round.output_md ? (
                <div className="text-[14px] text-ink" data-testid="round-output">
                  <Markdown text={stripBotFences(round.output_md)} />
                </div>
              ) : !isLive(round) ? (
                <p className="text-[13px] text-ink-muted">This round produced no output.</p>
              ) : null}
            </>
          )}
        </div>
      </div>
    </div>
  )
}

function summary(r: Round) {
  if (!r.grade) return null
  const l1 = r.grade.l1 ?? []
  return { passed: r.grade.passed, l1_passed: l1.filter(c => c.ok).length, l1_total: l1.length }
}

export function Checklist({ title, checks }: { title: string; checks: Check[] }) {
  const passed = checks.filter(c => c.ok).length
  return (
    <div>
      <h3 className="flex items-baseline justify-between text-[13px] font-semibold text-ink">
        {title}
        <span className="text-2xs font-medium text-ink-muted tnum">{passed}/{checks.length} passed</span>
      </h3>
      <ul className="mt-1.5 divide-y divide-line rounded-card border border-line">
        {checks.map(c => (
          <li key={c.name} className="flex items-start gap-2 px-3 py-2" data-testid="check" data-ok={c.ok ? 'true' : 'false'}>
            {c.ok ? (
              <CheckCircle size={16} weight="fill" className="mt-0.5 shrink-0 text-green" aria-label="Pass" />
            ) : (
              <XCircle size={16} weight="fill" className="mt-0.5 shrink-0 text-red" aria-label="Fail" />
            )}
            <div className="min-w-0">
              <p className={clsx('text-[13px] font-medium', c.ok ? 'text-ink' : 'text-red-deep')}>{c.name}</p>
              {c.detail && <p className="text-2xs text-ink-muted">{c.detail}</p>}
            </div>
          </li>
        ))}
      </ul>
    </div>
  )
}
