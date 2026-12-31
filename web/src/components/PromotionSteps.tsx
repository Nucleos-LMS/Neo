/**
 * The promotion's steps, as a timestamped vertical list — the engine's ledger
 * made readable. Until now a running promotion was a spinner and a prayer:
 * the phases (merging, gate waiting, gate red and WHY, promoting, restarting,
 * rolled back) were in the journal, which means SSH. The ledger already
 * records every one of them; this renders it.
 *
 * Shared between the promotion page (/settings/build/<branch>) and each
 * branch card in NeoUpdates, so a card shows live progress without opening
 * the page. `LivePromotionSteps` fetches + polls on its own (every 5 s while
 * the engine is running); `PromotionSteps` renders a list the caller already
 * has — the page polls once for everything and passes events down.
 */
import { useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { ArrowClockwise } from '@phosphor-icons/react'
import { getSelfmodBranch, type SelfmodBranchDetail, type SelfmodLedgerEvent } from '../lib/api'

const LIVE_POLL_MS = 5000

type Tone = 'ok' | 'bad' | 'plain'

/** One event → the sentence a human reads, plus its tone. The reason/detail
 *  text is NEVER truncated here — a refusal's full test list is exactly what
 *  this surface exists to show. */
export function stepLine(e: SelfmodLedgerEvent): { text: string; tone: Tone } {
  const list = (v: unknown) => (Array.isArray(v) ? v.join(', ') : '')
  switch (e.event) {
    case 'approval_card': return { text: 'Approval card posted', tone: 'plain' }
    case 'approval_requested': return { text: 'Approval requested', tone: 'plain' }
    case 'approved':
      return { text: `Approved${e.approver ? ` by ${e.approver}` : ''}${e.sha ? ` — ${String(e.sha).slice(0, 7)}` : ''}`, tone: 'plain' }
    case 'launched': return { text: `Engine launched${e.pid ? ` (pid ${e.pid})` : ''}`, tone: 'plain' }
    case 'queued': return { text: `Queued behind ${e.behind ?? 'another promotion'}`, tone: 'plain' }
    case 'caught_up':
      return { text: `Merged the deploy branch in (${String(e.from ?? '').slice(0, 7)} → ${String(e.to ?? '').slice(0, 7)})`, tone: 'plain' }
    case 'approval_carried': return { text: 'Approval carried to the caught-up commit', tone: 'plain' }
    case 'catch_up_absorbed':
      return { text: `Catch-up absorbed — the files were already on the deploy branch${e.detail ? `: ${e.detail}` : ''}`, tone: 'plain' }
    case 'tests_queued': return { text: 'Gate waiting for the test slot', tone: 'plain' }
    case 'tests_still_queued': return { text: 'Still waiting for the test slot', tone: 'plain' }
    case 'gate_tiered': return { text: `Gate plan: ${list(e.legs) || 'full suite'}`, tone: 'plain' }
    case 'github_gate_wait':
      return { text: `Candidate pushed — waiting on GitHub${e.contexts?.length ? ` (${list(e.contexts)})` : ''}`, tone: 'plain' }
    case 'suite_running': return { text: `Running ${e.suite ?? 'the suite'}`, tone: 'plain' }
    case 'github_gate_green': return { text: 'Gate green on GitHub', tone: 'ok' }
    case 'github_gate_red': return { text: `Gate red on GitHub${e.failed?.length ? `: ${list(e.failed)}` : ''}`, tone: 'bad' }
    case 'confirming_new_failures': return { text: `Confirming ${e.count ?? ''} new failure(s) — re-running`, tone: 'plain' }
    case 'new_test_failures': return { text: `${e.count ?? 'New'} test(s) fail that pass on the deploy branch`, tone: 'bad' }
    case 'gates_passed': return { text: 'Tests green', tone: 'ok' }
    case 'checks_passed': return { text: 'Checks green (preview)', tone: 'ok' }
    case 'promoting': return { text: 'Promoting — merging to the deploy branch, then restarting', tone: 'plain' }
    case 'promoted': return { text: 'Promoted — live and healthy', tone: 'ok' }
    case 'unhealthy_rolling_back': return { text: 'Neo came back unhealthy — rolling back', tone: 'bad' }
    case 'rolled_back': return { text: 'Rolled back to the previous version', tone: 'bad' }
    case 'refused': return { text: `Refused${e.reason ? `: ${e.reason}` : ''}`, tone: 'bad' }
    case 'content_refusal':
      return { text: `Refused — about the branch itself, not retried${e.reason ? `: ${e.reason}` : ''}`, tone: 'bad' }
    case 'stopped': return { text: `Stopped${e.by ? ` by ${e.by}` : ''}${e.stage ? ` (${e.stage})` : ''}`, tone: 'bad' }
    case 'killed': return { text: 'Engine killed mid-run', tone: 'bad' }
    case 'retired': return { text: `Retired${e.approver ? ` by ${e.approver}` : ''}`, tone: 'plain' }
    case 'superseded': return { text: 'Already shipped — superseded', tone: 'plain' }
    default:
      return { text: `${e.event}${e.reason ? `: ${e.reason}` : e.detail ? `: ${e.detail}` : ''}`, tone: 'plain' }
  }
}

function stamp(ts?: number): string {
  if (!ts) return ''
  return new Date(ts * 1000).toLocaleString(undefined, {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit',
  })
}

export function PromotionSteps({ events, running }: {
  events: SelfmodLedgerEvent[]
  running?: boolean
}) {
  if (events.length === 0 && !running) {
    return <p className="text-2xs text-ink-muted">No engine activity recorded for this branch yet.</p>
  }
  return (
    <ol className="flex flex-col gap-1" data-testid="promotion-steps">
      {events.map((e, i) => {
        const { text, tone } = stepLine(e)
        return (
          <li key={`${e.ts}-${e.event}-${i}`} className="flex items-start gap-2 text-[12.5px]">
            <time className="shrink-0 tabular-nums text-2xs text-ink-muted"
                  dateTime={e.ts ? new Date(e.ts * 1000).toISOString() : undefined}>
              {stamp(e.ts)}
            </time>
            <span className={clsx('min-w-0 whitespace-pre-wrap',
              tone === 'ok' && 'text-sage-deep',
              tone === 'bad' && 'text-red',
              tone === 'plain' && 'text-ink-soft')}>
              {text}
            </span>
          </li>
        )
      })}
      {running && (
        <li className="flex items-center gap-2 text-[12.5px] text-ink-muted">
          <ArrowClockwise size={13} weight="bold" className="shrink-0 animate-spin" />
          working…
        </li>
      )}
    </ol>
  )
}

/** Self-fetching variant for the branch cards: polls /api/selfmod/branch/<b>
 *  every 5 s while the engine is running. Errors are swallowed — a promotion
 *  RESTARTS the server this page talks to, so a failed poll means "restarting",
 *  not "broken" (the same rule NeoUpdates lives by). */
export function LivePromotionSteps({ branch }: { branch: string }) {
  const [data, setData] = useState<SelfmodBranchDetail | null>(null)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    let timer: number | undefined
    const tick = async () => {
      try {
        const d = await getSelfmodBranch(branch)
        if (!alive.current) return
        setData(d)
      } catch { /* restart blip or 403 — keep what we have */ }
      if (alive.current) timer = window.setTimeout(() => void tick(), LIVE_POLL_MS)
    }
    void tick()
    return () => { alive.current = false; if (timer) window.clearTimeout(timer) }
  }, [branch])
  if (!data) return null
  return <PromotionSteps events={data.events} running={data.running} />
}
