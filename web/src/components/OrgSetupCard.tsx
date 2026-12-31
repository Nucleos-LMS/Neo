import { useEffect, useState } from 'react'
import { describeConnect, type OrgSetup } from '../lib/api'

/** On an app's own page, the part an admin sets up for the whole org. Nothing
 *  for an app without one, and nothing for anybody who cannot change it. */
export function OrgSetupCard({ appId, nonce = 0, onOpen }: {
  appId: string
  /** Bump to read again. */
  nonce?: number
  onOpen: () => void
}) {
  const [found, setFound] = useState<{ org: OrgSetup; name: string } | null>(null)
  useEffect(() => {
    const ac = new AbortController()
    describeConnect(appId, ac.signal)
      .then(d => { if (!ac.signal.aborted) setFound(d.org_setup ? { org: d.org_setup, name: d.app.name } : null) })
      .catch(() => { /* the page works without it */ })
    return () => ac.abort()
  }, [appId, nonce])
  if (!found?.org.can_manage) return null
  const { org, name } = found
  const say = {
    ready: [`${name} is set up for everyone here.`, 'Replace key'],
    needs_setup: [`Not set up yet: ${org.missing.join(', ')}.`, 'Set up for everyone'],
    removed: [`${name} was removed from this Neo.`, 'Add back'],
  }[org.state]
  return (
    <section className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-line bg-surface p-4 shadow-soft">
      <span className="min-w-0">
        <span className="block text-[14px] font-medium text-ink">For everyone</span>
        <span className="block text-[12px] leading-snug text-ink-muted">{say[0]}</span>
      </span>
      <button
        type="button" onClick={onOpen}
        className="rounded-pill border border-line px-4 py-2 text-[13px] font-medium text-ink-soft transition hover:bg-bubble hover:text-ink"
      >
        {say[1]}
      </button>
    </section>
  )
}
