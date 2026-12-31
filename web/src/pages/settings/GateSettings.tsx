import { useCallback, useEffect, useState } from 'react'
import {
  getSelfmodSettings, setSelfmodSuitesOn,
  type SelfmodSuitesSettings,
} from '../../lib/api'

/**
 * Where the promotion gate runs its test suites (Lane 13).
 *
 * One switch — "Run tests on GitHub Actions" — backed by the org setting
 * `selfmod.suites_on`. The engine consults the setting first, then its env
 * variable, then runs locally; the status line says what is actually wired
 * up (GitHub App credentials, the commit-status contexts the gate waits on,
 * and the last run's verdict and duration from the engine's own ledger) so
 * the switch is never a guess about what flipping it will do.
 *
 * Renders nothing for anyone the API turns away — the whole /api/selfmod
 * surface is super-admin gated.
 */
export function GateSettings() {
  const [data, setData] = useState<SelfmodSuitesSettings | null>(null)
  const [denied, setDenied] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      setData(await getSelfmodSettings(signal))
    } catch {
      setDenied(true)
    }
  }, [])

  useEffect(() => {
    const ctl = new AbortController()
    void load(ctl.signal)
    return () => ctl.abort()
  }, [load])

  if (denied || !data) return null

  const onGithub = data.effective === 'github'

  const toggle = async (next: boolean) => {
    setSaving(true)
    setError(null)
    try {
      setData(await setSelfmodSuitesOn(next ? 'github' : 'local'))
    } catch {
      setError('Could not save — try again.')
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="mt-4 rounded-card border border-line bg-paper px-4 py-3">
      <label className="flex items-start justify-between gap-3">
        <span className="min-w-0">
          <span className="block text-[13.5px] font-medium text-ink">
            Run tests on GitHub Actions
          </span>
          <span className="mt-1 block text-2xs text-ink-muted">
            {statusLine(data)}
          </span>
          {error && (
            <span className="mt-1 block text-2xs text-danger">{error}</span>
          )}
        </span>
        <input
          type="checkbox"
          role="switch"
          aria-label="Run tests on GitHub Actions"
          className="mt-1 accent-echo-deep"
          checked={onGithub}
          disabled={saving}
          onChange={e => void toggle(e.target.checked)}
        />
      </label>
    </section>
  )
}

/** "GitHub App connected · waits on neo-gate/web, … · last run green in 6m 32s" */
export function statusLine(d: SelfmodSuitesSettings): string {
  const parts: string[] = []
  parts.push(d.github.connected ? 'GitHub App connected' : 'GitHub App not connected')
  if (d.github.contexts.length > 0) {
    parts.push(`waits on ${d.github.contexts.join(', ')}`)
  }
  const run = d.github.last_run
  if (run) {
    const dur = run.duration_secs != null ? ` in ${fmtDuration(run.duration_secs)}` : ''
    parts.push(`last run ${run.result}${dur}`)
  }
  if (!d.suites_on && d.env) {
    parts.push(`following ECHO_PROMOTE_SUITES_ON=${d.env}`)
  }
  return parts.join(' · ')
}

export function fmtDuration(secs: number): string {
  if (secs < 60) return `${secs}s`
  const m = Math.floor(secs / 60)
  const s = secs % 60
  return s > 0 ? `${m}m ${s}s` : `${m}m`
}
