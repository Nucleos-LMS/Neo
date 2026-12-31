import { ArrowSquareOut, CheckCircle, LockKey } from '@phosphor-icons/react'
import type { DraftMeta } from '../../lib/api'
import { getBrowserPane, openBrowserPane } from '../../lib/browserPane'

/**
 * A SIGN-IN WALL, AS ONE TAP TO THE LIVE BROWSER.
 *
 * A background Pane Pilot stopped on Google's "Verify it's you"
 * page and the thread got prose — no button, no link to the pane. The server
 * now posts this card itself (type "pane", see neo/core/cards/pane.md) and
 * WATCHES the pane: once the page leaves the wall, Neo carries on by itself.
 * So the card only has to open that exact live tab — the task's pane,
 * re-adopted on the browser it streams from, with the human at the wheel.
 *
 * `state` is the server's word (waiting_on_you → resumed → done | expired).
 */
export function paneRuntime(meta: DraftMeta | undefined): string {
  const rt = String(meta?.runtime ?? '')
  const device = String(meta?.device ?? '').trim()
  if (rt === 'desktop' && device) return device
  if (rt === 'server') return 'vps'
  return 'auto'
}

const STATE_TEXT: Record<string, string> = {
  waiting_on_you: 'Waiting on you',
  resumed: 'Signed in — Neo is continuing',
  done: 'Done',
  expired: 'Neo stopped watching',
}

export function PaneWallCard({ meta, taskNumber }: { meta: DraftMeta | undefined; taskNumber: number | string }) {
  const task = Number(meta?.task ?? taskNumber)
  const url = String(meta?.url ?? '')
  const site = String(meta?.site ?? '') || 'the site'
  const ask = String(meta?.ask ?? '') || `Sign in to ${site} in the live browser.`
  const state = String(meta?.state ?? 'waiting_on_you')
  const waiting = state === 'waiting_on_you' || state === 'expired'
  const hint = typeof meta?.vault_hint === 'string' ? meta.vault_hint : ''

  if (!task) return null
  // A home-VM wall (`neo vm handoff`): the pane opens on that VM's tab; the
  // thread's web tab keeps whatever page it already had.
  const vmDevice = String(meta?.runtime ?? '') === 'home_vm' ? String(meta?.device_id ?? '').trim() : ''
  const open = () =>
    vmDevice
      ? openBrowserPane(task, getBrowserPane()?.task === task ? getBrowserPane()!.url : url, { vm: vmDevice })
      : openBrowserPane(task, url, { runtime: paneRuntime(meta), takeover: true })

  return (
    <div className="px-4 sm:px-8">
      <article
        data-testid="pane-wall-card"
        className="ml-12 max-w-[40rem] overflow-hidden rounded-card border border-line bg-paper p-3 shadow-soft"
      >
        <div className="flex items-start gap-2.5">
          {waiting
            ? <LockKey size={20} weight="duotone" className="mt-0.5 shrink-0 text-ink-muted" />
            : <CheckCircle size={20} weight="duotone" className="mt-0.5 shrink-0 text-green" />}
          <div className="min-w-0 flex-1">
            <div className="text-sm font-semibold text-ink">
              {String(meta?.title ?? '') || `Sign in to ${site}`}
            </div>
            <div className="mt-0.5 text-xs text-ink-muted">{ask}</div>
            {hint && <div className="mt-1 text-xs text-ink-muted">{hint}</div>}
            <div className="mt-1 text-2xs text-ink-muted" data-testid="pane-wall-state">
              {STATE_TEXT[state] ?? state}
              {state === 'waiting_on_you' && ' · Neo continues by itself once you are past it.'}
            </div>
          </div>
          {state !== 'done' && (
            <button
              type="button"
              onClick={open}
              className="inline-flex shrink-0 items-center gap-1 rounded-pill bg-blue px-3 py-1.5 text-2xs font-semibold text-on-blue hover:opacity-90 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
            >
              <ArrowSquareOut size={14} weight="bold" />
              {vmDevice ? 'Open the home VM' : 'Open the live browser'}
            </button>
          )}
        </div>
      </article>
    </div>
  )
}
