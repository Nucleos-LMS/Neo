import { useEffect, useState } from 'react'
import { AccentButton } from '../../components/ui'
import { useStartNeoTask } from '../home/shared'
import {
  getNeoLocalChanges, getNeoSuggestion, type NeoLocalChange, type NeoSuggestion,
} from '../../lib/api'

/**
 * Settings > Updates > "Changes made on this server", with "Suggest this to
 * Neo" on each. A server can never publish to other servers: suggesting opens
 * a pull request on Neo's open-source repository, from the person's OWN GitHub
 * account, and Neo's maintainers decide. Nothing leaves the server until the
 * second tap, and that tap is only offered when nothing private was found.
 */
function suggestPrompt(s: NeoSuggestion): string {
  return [
    `Suggest a change made on this server to Neo's open-source project: open a pull request on https://github.com/${s.upstream_repo}.`,
    '',
    `Change: ${s.title}`,
    `Files: ${s.files.join(', ')}`,
    '',
    `1. Get the patch from GET /api/neo/updates/mods/${s.sha}/suggestion on this server (loopback, with your X-Neo-Turn-Token header). Use \`patch\` exactly as returned. If \`findings\` is not empty, stop and tell me what it found.`,
    '2. Use MY own GitHub account (my saved GitHub connection). If I have none, show me the card to connect it and stop. Never use a shared or server account.',
    `3. Fork ${s.upstream_repo} to my account, make a branch from its default branch, and apply the patch with \`git apply --3way\`. If it does not apply cleanly, fix it and show me the new diff before going on.`,
    '4. Commit as me with my GitHub noreply address. In the commit and the pull request, say what changed and why in plain words. Leave out names, addresses, company details and anything else about this server.',
    '5. I approved opening this one pull request with exactly this patch. Open it and give me the link. Do not merge anything and do not push to the main repository.',
  ].join('\n')
}

const errText = (e: unknown) => (e instanceof Error ? e.message : String(e))

export function LocalChangesSection({ repo, busy, onSaveRepo }: {
  repo: string
  busy: boolean
  onSaveRepo: (repo: string) => void
}) {
  const [mods, setMods] = useState<NeoLocalChange[] | null>(null)
  const [review, setReview] = useState<NeoSuggestion | null>(null)
  const [loading, setLoading] = useState<string | null>(null)
  const [error, setError] = useState<{ sha: string; text: string } | null>(null)
  const [draft, setDraft] = useState(repo)
  const [savedRepo, setSavedRepo] = useState(repo)
  const { start, busy: starting, error: startError } = useStartNeoTask()

  if (savedRepo !== repo) {   // the saved name changed: show it in the box
    setSavedRepo(repo)
    setDraft(repo)
  }
  useEffect(() => {
    let gone = false
    getNeoLocalChanges()
      .then(r => { if (!gone) setMods(r.mods) })
      .catch(e => { if (!gone) { setMods([]); setError({ sha: '', text: errText(e) }) } })
    return () => { gone = true }
  }, [])

  const open = async (sha: string) => {
    setLoading(sha)
    setError(null)
    setReview(null)
    try {
      setReview(await getNeoSuggestion(sha))
    } catch (e) {
      setError({ sha, text: errText(e) })
    } finally {
      setLoading(null)
    }
  }

  return (
    <section className="rounded-card border border-line bg-paper p-5">
      <h3 className="text-[15px] font-medium text-ink">Changes made on this server</h3>
      <p className="mt-1 text-[13px] text-ink-muted">
        These stay on this server only. If one would help everyone, suggest it: Neo opens a
        pull request from your own GitHub account, and the people who maintain Neo decide.
      </p>
      {error?.sha === '' && <p className="mt-3 text-[13px] text-red-deep">{error.text}</p>}
      {mods?.length === 0 && !error && <p className="mt-3 text-[13px] text-ink-muted">None yet.</p>}
      <ul className="mt-3 divide-y divide-line">
        {(mods ?? []).map(m => (
          <li key={m.sha} className="py-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="min-w-0 flex-1 break-words text-[13px] text-ink">{m.name}</span>
              <AccentButton accent="echo-deep" size="xs" className="px-2 py-1"
                disabled={!repo || loading !== null} onClick={() => { void open(m.sha) }}>
                {loading === m.sha ? 'Checking…' : 'Suggest this to Neo'}
              </AccentButton>
            </div>
            {error?.sha === m.sha && <p className="mt-2 text-[13px] text-red-deep">{error.text}</p>}
            {review?.sha === m.sha && (
              <div className="mt-3 rounded-lg border border-line p-3 text-[13px]">
                {review.findings.length > 0 ? (
                  <>
                    <p className="text-red-deep">
                      Not ready to share. These look private and would become public:
                    </p>
                    <ul className="mt-2 space-y-1">
                      {review.findings.slice(0, 20).map((f, i) => (
                        <li key={i} className="break-words font-mono text-2xs text-ink">
                          {f.file}{f.line ? `:${f.line}` : ''} — {f.text}
                        </li>
                      ))}
                    </ul>
                    {review.findings.length > 20 && (
                      <p className="mt-1 text-2xs text-ink-muted">and {review.findings.length - 20} more</p>
                    )}
                  </>
                ) : (
                  <p className="text-ink">
                    This becomes public on github.com/{review.upstream_repo}. The check for names,
                    addresses and secrets found nothing, but it can miss things: read it first.
                  </p>
                )}
                <pre aria-label="What would be shared"
                  className="mt-2 max-h-72 overflow-auto rounded border border-line p-2 text-2xs text-ink">
                  {review.patch}
                </pre>
                <div className="mt-3 flex gap-2">
                  {review.findings.length === 0 && (
                    <AccentButton accent="blue" size="xs" className="px-2 py-1" disabled={starting !== null}
                      onClick={() => { void start(review.sha, suggestPrompt(review), `Suggest to Neo: ${review.title}`) }}>
                      Open pull request
                    </AccentButton>
                  )}
                  <button type="button" className="text-[13px] text-ink-muted underline"
                    onClick={() => setReview(null)}>
                    Close
                  </button>
                </div>
                {startError && <p className="mt-2 text-red-deep">{startError}</p>}
              </div>
            )}
          </li>
        ))}
      </ul>
      <label className="mt-3 flex flex-wrap items-center justify-between gap-3 text-[13px]">
        <span className="text-ink">Neo's GitHub repository</span>
        <span className="flex items-center gap-2">
          <input className="w-52 rounded-lg border border-line bg-paper px-3 py-1.5 font-mono text-ink"
            value={draft} placeholder="owner/name" disabled={busy} onChange={e => setDraft(e.target.value)} />
          <AccentButton accent="echo-deep" size="xs" className="px-2 py-1"
            disabled={busy || draft.trim() === repo} onClick={() => onSaveRepo(draft.trim())}>
            Save
          </AccentButton>
        </span>
      </label>
    </section>
  )
}
