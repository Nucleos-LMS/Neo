import { useState } from 'react'
import clsx from 'clsx'
import { ArrowClockwise, CheckCircle, XCircle } from '@phosphor-icons/react'
import type { NeoReleaseJob, NeoReleases } from '../../lib/api'
import {
  actionName, clock, currentProblem, duration, errorSummary, groupByDay, jobLook, jobSubject,
  jobWhen, relative, resolvedLine, stateWord, when, workingLine, type JobLook,
} from './releaseStatus'
import { shownVersion } from './updateStatus'

/**
 * Settings > Releases status view (Avery, iPad screenshot: "It's
 * confusing to see when these errors happen, if they're still current, if
 * they've been resolved, because there's no time stamps"): a summary card
 * per channel, one health line, and a day-grouped timeline where only a
 * CURRENT failure is red.
 */

const RED_BOX = 'rounded-lg border border-red-300 bg-red-50 p-3 text-[13px] text-red-900 dark:border-red-800 dark:bg-red-950/40 dark:text-red-100'
const GREEN_TEXT = 'text-green-700 dark:text-green-400'

export function ReleaseSummary({ rel, now, onFix, fixing, canFix, fixError }: {
  rel: NeoReleases; now?: Date; onFix?: (j: NeoReleaseJob) => void; fixing?: boolean; canFix?: boolean
  fixError?: string | null
}) {
  const problem = currentProblem(rel.jobs)
  const [open, setOpen] = useState(false)
  return (
    <section className="flex flex-col gap-2" aria-label="Release status">
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
        {(['stable', 'beta'] as const).map(ch => {
          const c = rel.channels[ch]
          return (
            <div key={ch} className="min-w-0 rounded-lg border border-line bg-paper p-3">
              <div className="text-2xs uppercase tracking-wide text-ink-muted">{ch === 'stable' ? 'Stable' : 'Beta'}</div>
              <div className="mt-0.5 break-all font-mono text-[15px] text-ink">{shownVersion(c?.version, c?.release_name) || 'Not published'}</div>
              <div className="text-[12px] text-ink-muted">
                {c?.published_at ? `published ${when(c.published_at, now)}` : '—'}
              </div>
            </div>
          )
        })}
      </div>
      {problem ? (
        <div role="alert" className={RED_BOX} data-testid="release-health">
          <div className="flex flex-wrap items-start gap-x-2 gap-y-1">
            <XCircle size={18} weight="fill" className="mt-px shrink-0 text-red-600 dark:text-red-400" />
            <p className="min-w-0 flex-1">
              <b>Last {actionName(problem)} failed {when(problem.finished_at || problem.created_at, now)}:</b>{' '}
              {errorSummary(problem)}
            </p>
            <button type="button" className="text-[12px] underline" onClick={() => setOpen(o => !o)}>
              {open ? 'Hide details' : 'Details'}
            </button>
          </div>
          {open && <JobDetails j={problem} />}
          {canFix && onFix && (
            <div className="mt-2">
              <button type="button" disabled={fixing}
                className="rounded-md border border-red-400 px-2 py-0.5 text-[12px] font-medium hover:bg-red-100 disabled:opacity-60 dark:hover:bg-red-900/40"
                onClick={() => onFix(problem)}>
                {fixing ? 'Opening…' : 'Fix with Neo'}
              </button>
              {fixError && <span className="ml-2 text-[12px]">Couldn't open the chat: {fixError}</span>}
            </div>
          )}
        </div>
      ) : (
        <p className={clsx('flex items-center gap-1.5 text-[13px]', GREEN_TEXT)} data-testid="release-health">
          <CheckCircle size={16} weight="fill" className="shrink-0" /> All good - no current problems
        </p>
      )}
    </section>
  )
}

export function ActiveJobBanner({ j }: { j: NeoReleaseJob }) {
  return (
    <section role="status" className="flex flex-wrap items-center gap-2 rounded-lg border border-line bg-paper p-3 text-[13px] text-ink">
      <ArrowClockwise size={16} weight="bold" className="shrink-0 animate-spin text-echo-deep" />
      <b>{workingLine(j)}</b>
      <span className="text-ink-muted">{stateWord(j)}</span>
    </section>
  )
}

function JobDetails({ j }: { j: NeoReleaseJob }) {
  return (
    <div className="mt-2 min-w-0 rounded-md border border-current/20 bg-paper/60 p-2 text-[12px] text-ink">
      {j.summary && <p className="break-words">{j.summary}</p>}
      {j.blocked_files && j.blocked_files.length > 0 && (
        <ul className="mt-1 flex flex-col gap-0.5">
          {j.blocked_files.map(f => (
            <li key={f.file} className="break-all"><span className="font-mono">{f.file}</span> · {f.hits} hit{f.hits === 1 ? '' : 's'}</li>
          ))}
        </ul>
      )}
      {j.error && <pre className="mt-1 whitespace-pre-wrap break-all font-mono text-[11.5px] opacity-80">{j.error}</pre>}
      <p className="mt-1 break-all opacity-70">
        Job <span className="font-mono">{j.id}</span>
        {j.report ? <> · report <span className="font-mono">{j.report}</span></> : null}
        {j.sha ? <> · commit <span className="font-mono">{j.sha.slice(0, 10)}</span></> : null}
      </p>
    </div>
  )
}

const DOT: Record<JobLook, string> = {
  done: 'text-green-600 dark:text-green-400',
  working: 'text-echo-deep',
  failed: 'text-red-600 dark:text-red-400',
  resolved: 'text-ink-muted',
  retried: 'text-ink-muted',
}

function Dot({ look }: { look: JobLook }) {
  const cls = clsx('shrink-0 rounded-full bg-paper', DOT[look])
  if (look === 'working') return <ArrowClockwise size={18} weight="bold" className={clsx(cls, 'animate-spin')} aria-label="working" />
  if (look === 'done') return <CheckCircle size={18} weight="fill" className={cls} aria-label="done" />
  return <XCircle size={18} weight="fill" className={cls} aria-label={look === 'failed' ? 'failed' : 'failed, resolved'} />
}

export function TimelineRow({ j, now }: { j: NeoReleaseJob; now?: Date }) {
  const [open, setOpen] = useState(false)
  const look = jobLook(j)
  const d = jobWhen(j)
  const subject = jobSubject(j)
  const failedLook = look === 'failed' || look === 'resolved' || look === 'retried'
  return (
    <li className="relative flex gap-3 pb-3 last:pb-0" data-look={look} title={j.id}>
      <span className="z-10 mt-0.5"><Dot look={look} /></span>
      <div className="min-w-0 flex-1 text-[13px]">
        <div className="flex flex-wrap items-baseline gap-x-2">
          <span className={clsx('font-medium', look === 'failed' ? 'text-red-700 dark:text-red-300' : 'text-ink')}>
            {actionName(j)}
          </span>
          {subject && <span className="break-all font-mono text-[12.5px] text-ink">{subject}</span>}
          {look === 'working' && <span className="text-ink-muted">{stateWord(j)}</span>}
        </div>
        <div className="text-[12px] text-ink-muted">
          {d ? `${clock(d)} · ${relative(d, now)}` : 'time unknown'}
          {look !== 'working' && duration(j.duration_s) ? ` · ${duration(j.duration_s)}` : ''}
          {j.by ? ` · ${j.by}` : ''}
        </div>
        {failedLook && (
          <div className={clsx('mt-0.5 flex flex-wrap items-baseline gap-x-2 text-[12.5px]',
            look === 'failed' ? 'text-red-700 dark:text-red-300' : 'text-ink-muted')}>
            <span className="min-w-0 break-words">{errorSummary(j)}</span>
            {look !== 'failed' && <span className={clsx(look === 'resolved' && GREEN_TEXT)}>{resolvedLine(j)}</span>}
            <button type="button" className="text-[12px] underline" onClick={() => setOpen(o => !o)}>
              {open ? 'Hide details' : 'Details'}
            </button>
          </div>
        )}
        {open && <JobDetails j={j} />}
      </div>
    </li>
  )
}

export function ReleaseTimeline({ jobs, now, initial = 10 }: { jobs: NeoReleaseJob[]; now?: Date; initial?: number }) {
  const [all, setAll] = useState(false)
  if (jobs.length === 0) return <p className="mt-2 text-[13px] text-ink-muted">No release jobs yet.</p>
  const shown = all ? jobs : jobs.slice(0, initial)
  return (
    <div className="mt-2">
      {groupByDay(shown, now).map(g => (
        <div key={g.day} className="mb-3 last:mb-0">
          <h4 className="mb-1.5 text-2xs font-medium uppercase tracking-wide text-ink-muted">{g.day}</h4>
          <ol className="relative before:absolute before:bottom-2 before:left-[8.5px] before:top-2 before:w-px before:bg-line">
            {g.jobs.map(j => <TimelineRow key={j.id} j={j} now={now} />)}
          </ol>
        </div>
      ))}
      {jobs.length > initial && (
        <button type="button" className="mt-1 text-[12.5px] text-ink-muted underline" onClick={() => setAll(a => !a)}>
          {all ? 'Show fewer' : `Show older (${jobs.length - initial})`}
        </button>
      )}
    </div>
  )
}
