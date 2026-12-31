import { useEffect, useState } from 'react'
import { getIntegrations, getSettings, updateSettings } from '../lib/api'
import type { IntegrationRow } from '../lib/api'

/** Settings → Email → "Email footers".
 *
 *  One footer per CONNECTED email account: "m365" for the Microsoft 365
 *  mailbox (ms_graph) and the connection slug for each Google account. The
 *  server sanitizes on save and merges per key, so saving one account never
 *  touches another. The preview renders inside a fully sandboxed iframe
 *  (no scripts, no same-origin) — never dangerouslySetInnerHTML. */

type FooterRow = { key: string; label: string }

export function footerRowsFrom(rows: IntegrationRow[]): FooterRow[] {
  const out: FooterRow[] = []
  for (const r of rows) {
    if (r.status !== 'connected') continue
    if (r.slug === 'ms_graph') {
      out.push({ key: 'm365', label: `Microsoft 365${r.identity ? ` · ${r.identity}` : ''}` })
    } else if (/^google_[a-z0-9_]+$/.test(r.slug) && !r.browser_platform) {
      out.push({ key: r.slug, label: `Google${r.identity ? ` · ${r.identity}` : ` · ${r.display_name}`}` })
    }
  }
  return out
}

function previewDoc(html: string): string {
  // A plain-text footer previews the way the server will store it.
  const looksHtml = /<\s*\/?\s*[a-zA-Z][^>]*>/.test(html)
  const body = looksHtml
    ? html
    : html.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\n/g, '<br>')
  return (
    '<!doctype html><html><head><meta http-equiv="Content-Security-Policy" ' +
    `content="default-src 'none'; img-src https: data:; style-src 'unsafe-inline'">` +
    '<style>body{margin:8px;font:13px -apple-system,Arial,sans-serif;color:#222;background:#fff}</style>' +
    `</head><body>${body}</body></html>`
  )
}

export function EmailFootersSettings() {
  const [rows, setRows] = useState<FooterRow[] | null>(null)
  const [saved, setSaved] = useState<Record<string, string>>({})
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState<string | null>(null)
  const [status, setStatus] = useState<Record<string, string>>({})
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const ctrl = new AbortController()
    Promise.all([getSettings(ctrl.signal), getIntegrations(ctrl.signal)])
      .then(([s, p]) => {
        const f = s.settings.email_footers ?? {}
        setSaved(f)
        setDrafts(f)
        setRows(footerRowsFrom(p.rows ?? []))
      })
      .catch(e => {
        if (!ctrl.signal.aborted) {
          setRows([])
          setError(e instanceof Error ? e.message : 'Failed to load email accounts')
        }
      })
    return () => ctrl.abort()
  }, [])

  async function save(key: string, value: string) {
    setBusy(key)
    setError(null)
    try {
      const r = await updateSettings({ email_footers: { [key]: value } })
      const f = r.settings.email_footers ?? {}
      setSaved(f)
      setDrafts(d => ({ ...d, [key]: f[key] ?? '' }))
      const wanted = value.trim()
      setStatus(st => ({
        ...st,
        [key]: !wanted ? 'Cleared' : f[key] ? 'Saved' : 'Not saved (too large or empty after cleaning)',
      }))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setBusy(null)
    }
  }

  return (
    <section className="mt-6 rounded-card border border-line bg-paper p-5">
      <h2 className="text-[15px] font-medium text-ink">Email footers</h2>
      <p className="mt-1 text-[13px] text-ink-muted">
        Added to the end of emails Neo drafts and sends from this account. Not
        added to emails sent as Neo. Paste HTML (for a logo or links) or plain text.
      </p>
      {error && <p className="mt-3 text-[12px] text-red-600">{error}</p>}
      {rows == null ? (
        <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
      ) : rows.length === 0 ? (
        <p className="mt-4 text-[13px] text-ink-muted">
          No email account is connected yet. Connect Microsoft 365 or a Google
          account under Integrations to set its footer.
        </p>
      ) : (
        <ul className="mt-4 space-y-5">
          {rows.map(row => {
            const value = drafts[row.key] ?? ''
            const dirty = value !== (saved[row.key] ?? '')
            return (
              <li key={row.key}>
                <label className="text-[14px] font-medium text-ink" htmlFor={`footer-${row.key}`}>
                  {row.label}
                </label>
                <textarea
                  id={`footer-${row.key}`}
                  className="mt-2 block h-28 w-full rounded-md border border-line bg-paper p-2 font-mono text-[12px] text-ink"
                  value={value}
                  placeholder="e.g. Your Name&#10;Title, Company"
                  onChange={e => {
                    const v = e.target.value
                    setDrafts(d => ({ ...d, [row.key]: v }))
                    setStatus(st => ({ ...st, [row.key]: '' }))
                  }}
                />
                {value.trim() && (
                  <div className="mt-2">
                    <span className="text-[12px] text-ink-muted">Preview</span>
                    <iframe
                      title={`Footer preview for ${row.label}`}
                      sandbox=""
                      srcDoc={previewDoc(value)}
                      className="mt-1 block h-36 w-full rounded-md border border-line bg-white"
                    />
                  </div>
                )}
                <div className="mt-2 flex items-center gap-3">
                  <button
                    type="button"
                    disabled={busy === row.key || !dirty}
                    onClick={() => save(row.key, value)}
                    className="rounded-md bg-echo px-3 py-1 text-[13px] text-on-echo disabled:opacity-50"
                  >
                    Save
                  </button>
                  <button
                    type="button"
                    disabled={busy === row.key || !(saved[row.key] || value)}
                    onClick={() => save(row.key, '')}
                    className="rounded-md border border-line px-3 py-1 text-[13px] text-ink disabled:opacity-50"
                  >
                    Clear
                  </button>
                  <span className="text-[12px] text-sage-deep">{status[row.key] ?? ''}</span>
                </div>
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}
