import { useEffect, useState, type FormEvent } from 'react'
import { AccentButton } from '../../components/ui'
import { getOrgAiKey, setOrgAiKey, type OrgAiKey } from '../../lib/api'

/** Add or replace the organization's AI API key after setup. Super admins
 *  only (the server enforces it); the key goes in and is never shown back. */
export function OrgAiKeySection({ superAdmin }: { superAdmin: boolean }) {
  const [state, setState] = useState<OrgAiKey | null>(null)
  const [key, setKey] = useState('')
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null)

  useEffect(() => {
    if (!superAdmin) return
    const ac = new AbortController()
    getOrgAiKey(ac.signal).then(setState).catch(() => {
      if (!ac.signal.aborted) setNote({ ok: false, text: 'Could not check the current key.' })
    })
    return () => ac.abort()
  }, [superAdmin])

  if (!superAdmin) return null

  const onServer = state?.source === 'server'
  const save = async (e: FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setNote(null)
    try {
      setState(await setOrgAiKey(key.trim()))
      setKey('')
      setNote({ ok: true, text: 'Key saved. New work uses it from now on.' })
    } catch (err) {
      setNote({ ok: false, text: err instanceof Error ? err.message : 'Could not save the key.' })
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="rounded-card border border-line bg-paper p-5">
      <h3 className="text-[15px] font-medium text-ink">Organization AI API key</h3>
      <p className="mt-1 text-[13px] text-ink-muted">
        The Anthropic key Neo uses when a person's own Claude seat does not
        cover the work. Your billing setting still decides when it is used.
      </p>
      {state && (
        <p className="mt-3 text-[13px] text-ink" data-testid="org-ai-key-state">
          {onServer
            ? "A key is set in this server's environment file. Change it there."
            : state.configured ? 'A key is saved. It is never shown again.' : 'No key is saved.'}
        </p>
      )}
      {state && !onServer && (
        <form onSubmit={save} className="mt-3 flex flex-wrap items-center gap-2">
          <input
            type="password"
            autoComplete="off"
            aria-label="Organization AI API key"
            placeholder="sk-ant-api…"
            value={key}
            onChange={e => setKey(e.target.value)}
            className="min-w-0 flex-1 rounded-lg border border-line bg-bubble/40 px-3 py-2 text-[14px] text-ink"
          />
          <AccentButton type="submit" disabled={busy || !key.trim()}>
            {state.configured ? 'Replace key' : 'Save key'}
          </AccentButton>
        </form>
      )}
      {note && (
        <p role="status" className={`mt-2 text-[13px] ${note.ok ? 'text-ink-muted' : 'text-red'}`}>{note.text}</p>
      )}
    </section>
  )
}
