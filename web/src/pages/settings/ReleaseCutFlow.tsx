import { useState, type ReactNode } from 'react'
import clsx from 'clsx'
import { AccentButton } from '../../components/ui'
import type { NeoReleaseJob, NeoReleases } from '../../lib/api'
import { clock, jobLook, jobVersion, relative, stateWord, when } from './releaseStatus'
import { shownVersion } from './updateStatus'

/**
 * Settings > Releases: the cut flow. The page shows the live commit, the beta
 * commit and the recent builds, so nobody has to type a sha by hand.
 *
 *   ReadyToRelease  what is LIVE, what landed since the beta, one Cut button
 *   ChannelTable    Live / Beta / Stable with version, commit and time
 *   RecentBuilds    cut-beta jobs: version, commit, result, time, who
 *
 * The typed-sha box survives under "Advanced: build a specific commit".
 */

export const SHA7 = (sha: string | null | undefined) => (sha ? sha.slice(0, 7) : '')

export function sameSha(a: string | null | undefined, b: string | null | undefined): boolean {
  if (!a || !b) return false
  const n = Math.min(a.length, b.length)
  return n >= 7 && a.slice(0, n).toLowerCase() === b.slice(0, n).toLowerCase()
}

/** Who started a job, said honestly: a Neo thread is not the person. */
export function initiator(j: Pick<NeoReleaseJob, 'by' | 'via'>): string {
  const by = j.by || ''
  if (!j.via) return by
  if (j.via === 'browser') return by ? `${by} (browser)` : 'browser'
  return by ? `${j.via} for ${by}` : j.via
}

/** Can beta be published? Only when it differs from stable. */
export function publishBlockedReason(rel: Pick<NeoReleases, 'channels'>): string | null {
  const b = rel.channels.beta?.version
  if (!b) return 'Nothing on beta yet. Cut a beta first.'
  if (b === rel.channels.stable?.version) return 'Beta is already on stable. Cut a new beta to publish.'
  return null
}

export function ShortSha({ sha, base }: { sha: string | null | undefined; base?: string | null }) {
  const [copied, setCopied] = useState(false)
  if (!sha) return <span className="text-ink-muted">—</span>
  const copy = () => {
    void navigator.clipboard?.writeText(sha).then(() => {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1200)
    }, () => {})
  }
  return (
    <span className="inline-flex items-baseline gap-1 font-mono">
      {base ? (
        <a href={`${base}${sha}`} target="_blank" rel="noreferrer" title={sha}
          className="text-echo-deep underline decoration-dotted">{SHA7(sha)}</a>
      ) : (
        <span title={sha}>{SHA7(sha)}</span>
      )}
      <button type="button" onClick={copy} title={`Copy ${sha}`} aria-label={`Copy commit ${sha}`}
        className="text-[11px] text-ink-muted underline">{copied ? 'copied' : 'copy'}</button>
    </span>
  )
}

const CARD = 'rounded-card border border-line bg-paper p-5'

export function ReadyToRelease({ rel, canAct, onCut, now, children }: {
  rel: NeoReleases; canAct: boolean; onCut: (sha: string) => void; now?: Date
  /** The Advanced (typed sha) block, rendered at the bottom of the card. */
  children?: ReactNode
}) {
  const live = rel.live
  const since = rel.since_beta
  const base = rel.commit_url_base
  const beta = rel.channels.beta
  const upToDate = !!rel.beta_up_to_date
  return (
    <section className={CARD} aria-label="Ready to release" data-testid="ready-to-release">
      <h3 className="text-[15px] font-medium text-ink">Ready to release</h3>
      {live ? (
        <div className="mt-2 text-[13px] text-ink">
          <div className="flex flex-wrap items-baseline gap-x-2">
            <span className="text-ink-muted">Live now:</span>
            <ShortSha sha={live.sha} base={base} />
            <span className="min-w-0 break-words">{live.subject}</span>
          </div>
          <div className="text-[12px] text-ink-muted">
            {live.committed_at ? when(live.committed_at, now) : ''}
            {live.branch ? ` · ${live.branch}` : ''}
            {live.in_channels.length > 0
              ? ` · on ${live.in_channels.join(' and ')}`
              : live.in_artifacts.length > 0
                ? ` · built as ${live.in_artifacts.join(', ')}, not on a channel`
                : ' · not in any release yet'}
          </div>
        </div>
      ) : (
        <p className="mt-2 text-[13px] text-ink-muted">
          Could not read the live commit. Use Advanced below to build a specific commit.
        </p>
      )}
      {live && upToDate && (
        <p className="mt-3 text-[13px] font-medium text-green-700 dark:text-green-400" data-testid="beta-up-to-date">
          Beta is up to date with live.
        </p>
      )}
      {live && !upToDate && (
        <>
          <p className="mt-3 text-[13px] text-ink">
            {since?.count === null || since?.count === undefined
              ? (beta?.version ? `Changes since beta ${shownVersion(beta.version, beta.release_name)} could not be listed.` : 'No beta yet.')
              : `${since.count} change${since.count === 1 ? '' : 's'} since beta ${shownVersion(beta?.version, beta?.release_name)}`.trim()}
          </p>
          {since && since.items.length > 0 && (
            <ol className="mt-1.5 flex flex-col gap-1.5" data-testid="changes-since-beta">
              {since.items.map(c => (
                <li key={c.sha} className="min-w-0 text-[13px]">
                  <span className="break-words text-ink">{c.title}</span>
                  <div className="text-[12px] text-ink-muted">
                    <ShortSha sha={c.sha} base={base} />
                    {c.at ? ` · ${when(c.at, now)}` : ''}
                    {c.commits > 1 ? ` · ${c.commits} commits` : ''}
                    {c.approver ? ` · approved by ${c.approver}` : ''}
                  </div>
                </li>
              ))}
              {since.truncated && (
                <li className="text-[12px] text-ink-muted">and {(since.count ?? 0) - since.items.length} older</li>
              )}
            </ol>
          )}
          <div className="mt-3">
            <AccentButton accent="echo-deep" size="xs" className="px-2 py-0.5" disabled={!canAct}
              onClick={() => onCut(live.sha)}>
              Cut beta from live ({SHA7(live.sha)})
            </AccentButton>
          </div>
        </>
      )}
      {children}
    </section>
  )
}

export function ChannelTable({ rel, canAct, onPublish, now }: {
  rel: NeoReleases; canAct: boolean; onPublish: (version: string) => void; now?: Date
}) {
  const base = rel.commit_url_base
  const blocked = publishBlockedReason(rel)
  const rows: { key: string; label: string; version: string | null; name?: string | null; sha: string | null; at: string | number | null }[] = [
    ...(rel.live ? [{ key: 'live', label: 'Live', version: null, sha: rel.live.sha, at: rel.live.committed_at }] : []),
    ...(['beta', 'stable'] as const).map(ch => ({
      key: ch, label: ch, version: rel.channels[ch]?.version ?? null, name: rel.channels[ch]?.release_name,
      sha: rel.channels[ch]?.source_sha ?? null, at: rel.channels[ch]?.published_at ?? null,
    })),
  ]
  return (
    <section className={CARD}>
      <h3 className="text-[15px] font-medium text-ink">Channels</h3>
      <table className="mt-2 w-full text-left text-[13px]">
        <thead className="text-2xs uppercase tracking-wide text-ink-muted">
          <tr><th className="py-1">Channel</th><th>Version</th><th>Commit</th><th>When</th><th /></tr>
        </thead>
        <tbody>
          {rows.map(r => (
            <tr key={r.key} className="border-t border-line" data-channel={r.key}>
              <td className="py-1.5">{r.label}</td>
              <td className="font-mono">{r.key === 'live' ? <span className="font-sans text-ink-muted">running now</span> : (shownVersion(r.version, r.name) || '—')}</td>
              <td><ShortSha sha={r.sha} base={base} /></td>
              <td>{r.at ? when(r.at, now) : '—'}</td>
              <td className="text-right">
                {r.key === 'beta' && !blocked && r.version && (
                  <AccentButton accent="echo-deep" size="xs" className="px-2 py-0.5" disabled={!canAct}
                    onClick={() => onPublish(r.version as string)}>
                    Publish to stable
                  </AccentButton>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {blocked && rel.channels.beta?.version && (
        <p className="mt-2 text-[12.5px] text-ink-muted" data-testid="publish-hidden-reason">{blocked}</p>
      )}
    </section>
  )
}

export function RecentBuilds({ rel, canAct, onPublish, now, limit = 6 }: {
  rel: NeoReleases; canAct: boolean; onPublish: (version: string) => void; now?: Date; limit?: number
}) {
  const builds = rel.jobs.filter(j => j.action === 'cut-beta').slice(0, limit)
  const base = rel.commit_url_base
  const beta = rel.channels.beta?.version
  const stable = rel.channels.stable?.version
  return (
    <section className={CARD}>
      <h3 className="text-[15px] font-medium text-ink">Recent builds</h3>
      {builds.length === 0 ? (
        <p className="mt-2 text-[13px] text-ink-muted">No builds yet.</p>
      ) : (
        <ul className="mt-2 flex flex-col divide-y divide-line" data-testid="recent-builds">
          {builds.map(j => {
            const look = jobLook(j)
            const v = jobVersion(j)
            const d = j.finished_at || j.started_at || j.created_at
            const dt = d ? new Date(typeof d === 'number' ? d * 1000 : d) : null
            const canPublish = look === 'done' && !!v && v === beta && v !== stable
            return (
              <li key={j.id} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-1.5 text-[13px]" title={j.id}>
                <span className="font-mono">{shownVersion(v, rel.artifacts.find(a => a.version === v)?.release_name) || '—'}</span>
                <ShortSha sha={j.sha} base={base} />
                <span className={clsx(
                  look === 'failed' && 'text-red-700 dark:text-red-300',
                  look === 'done' && 'text-green-700 dark:text-green-400',
                  (look === 'resolved' || look === 'retried') && 'text-ink-muted',
                )}>
                  {look === 'resolved' ? 'Failed · Resolved' : look === 'retried' ? 'Failed · retried' : stateWord(j)}
                </span>
                <span className="text-[12px] text-ink-muted">
                  {dt && !Number.isNaN(dt.getTime()) ? `${clock(dt)} · ${relative(dt, now)}` : 'time unknown'}
                  {initiator(j) ? ` · ${initiator(j)}` : ''}
                </span>
                {v && v === beta && v === stable && look === 'done' && (
                  <span className="text-[12px] text-ink-muted">on beta and stable</span>
                )}
                {canPublish && (
                  <AccentButton accent="echo-deep" size="xs" className="ml-auto px-2 py-0.5" disabled={!canAct}
                    onClick={() => onPublish(v as string)}>
                    Publish this to stable
                  </AccentButton>
                )}
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}
