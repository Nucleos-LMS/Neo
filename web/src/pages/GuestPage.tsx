import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { Markdown } from '../components/Markdown'

/**
 * Guest view — /app/guest#t=<signed link> (guest links step 1).
 *
 * Someone a task was shared with opens that ONE conversation, read-only, with
 * no account. Rendered WITHOUT the app chrome and WITHOUT lib/api (whose 401
 * handler bounces to /login): a guest has nobody to sign in as.
 *
 * Flow: the token (from the URL fragment, never sent in a request line) is
 * exchanged once at POST /api/guest/open for a guest session; a new browser
 * then confirms a six-digit code mailed to the INVITED address; then GET
 * /api/guest/task returns the conversation. The server is the gate — every
 * call re-validates the link, the share and the setting.
 */

interface GuestMessage {
  id: number
  role: 'person' | 'assistant'
  name: string
  body: string
  created_at: number
  attachments: { name: string; url: string }[]
}

interface GuestTask {
  task_number: number
  title: string
  shared_by: string
  viewer: string
  assistant_name: string
  read_only: true
  messages: GuestMessage[]
}

type Stage = 'loading' | 'code' | 'ready' | 'error'

const ERROR_COPY: Record<string, string> = {
  not_found: 'This link is not valid, or it is no longer active.',
  revoked: 'This link has been turned off by the person who shared it.',
  expired: 'This link has expired. Ask the person who shared it for a new one.',
  no_guest_session: 'Open the link from your invitation email to continue.',
  wrong_code: 'That code is not right. Check the email and try again.',
  expired_code: 'That code has expired. Send a new one.',
  no_code: 'Send yourself a code first.',
  too_many_attempts: 'Too many tries with that code. Send a new one.',
  rate_limited: 'A code was just sent. Wait a minute before asking for another.',
  send_failed: 'We could not send the code right now. Try again shortly.',
}

function copyFor(err: string): string {
  return ERROR_COPY[err] ?? 'Something went wrong. Try opening the link again.'
}

async function call(method: string, path: string, body?: unknown): Promise<{ status: number; json: Record<string, unknown> }> {
  const r = await fetch(path, {
    method,
    credentials: 'same-origin',
    headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  let json: Record<string, unknown> = {}
  try { json = await r.json() } catch { /* empty body */ }
  return { status: r.status, json }
}

function fmtTime(ts: number): string {
  try { return new Date(ts * 1000).toLocaleString() } catch { return '' }
}

export function GuestPage() {
  const [stage, setStage] = useState<Stage>('loading')
  const [error, setError] = useState('')
  const [hint, setHint] = useState('')
  const [sentTo, setSentTo] = useState('')
  const [code, setCode] = useState('')
  const [busy, setBusy] = useState(false)
  const [task, setTask] = useState<GuestTask | null>(null)

  const loadTask = useCallback(async () => {
    const r = await call('GET', '/api/guest/task')
    if (r.status === 200) {
      setTask(r.json as unknown as GuestTask)
      setStage('ready')
      return
    }
    const err = String(r.json.error || '')
    if (err === 'code_required') { setStage('code'); return }
    setError(copyFor(err)); setStage('error')
  }, [])

  useEffect(() => {
    const m = /(?:^#|&)t=([^&]+)/.exec(window.location.hash)
    const token = m ? decodeURIComponent(m[1]) : ''
    // Drop the token from the address bar (and history) once read.
    if (token) window.history.replaceState(null, '', window.location.pathname)
    void (async () => {
      if (token) {
        const r = await call('POST', '/api/guest/open', { token })
        if (r.status !== 200) { setError(copyFor(String(r.json.error || ''))); setStage('error'); return }
        setHint(String(r.json.email_hint || ''))
        if (!r.json.verified) { setStage('code'); return }
      }
      await loadTask()
    })()
  }, [loadTask])

  const sendCode = async () => {
    setBusy(true); setError('')
    const r = await call('POST', '/api/guest/code/send')
    setBusy(false)
    if (r.status === 200) setSentTo(String(r.json.sent_to || hint))
    else setError(copyFor(String(r.json.error || '')))
  }

  const verify = async () => {
    setBusy(true); setError('')
    const r = await call('POST', '/api/guest/code/verify', { code: code.trim() })
    setBusy(false)
    if (r.status === 200) { setCode(''); await loadTask(); return }
    setError(copyFor(String(r.json.error || '')))
  }

  const leave = async () => {
    await call('POST', '/api/guest/leave')
    setTask(null); setStage('error'); setError('You have left this conversation. Open the link again to come back.')
  }

  const shell = (inner: ReactNode, wide = false) => (
    <main className="min-h-screen bg-neutral-50 px-4 py-10 text-neutral-900 dark:bg-neutral-950 dark:text-neutral-100">
      <div className={`mx-auto ${wide ? 'max-w-3xl' : 'max-w-md'} rounded-xl border border-neutral-200 bg-white p-6 shadow-sm dark:border-neutral-800 dark:bg-neutral-900`}>
        {inner}
      </div>
    </main>
  )

  if (stage === 'loading') return shell(<p className="text-sm text-neutral-500">Opening the shared conversation…</p>)

  if (stage === 'error') return shell(
    <>
      <h1 className="text-lg font-semibold">Shared conversation</h1>
      <p className="mt-2 text-sm text-neutral-600 dark:text-neutral-400">{error}</p>
    </>,
  )

  if (stage === 'code') return shell(
    <>
      <h1 className="text-lg font-semibold">Confirm it's you</h1>
      <p className="mt-2 text-sm text-neutral-600 dark:text-neutral-400">
        This conversation was shared with {hint || 'your email address'}. We'll email a six-digit code there to confirm it's you on this device.
      </p>
      {!sentTo ? (
        <button
          type="button"
          disabled={busy}
          onClick={() => void sendCode()}
          className="mt-4 rounded-lg bg-blue px-4 py-2 text-sm font-medium text-on-blue disabled:opacity-50"
        >
          {busy ? 'Sending…' : 'Email me a code'}
        </button>
      ) : (
        <form className="mt-4" onSubmit={e => { e.preventDefault(); void verify() }}>
          <p className="text-sm text-neutral-600 dark:text-neutral-400">Code sent to {sentTo}. It expires in 10 minutes.</p>
          <input
            inputMode="numeric"
            autoComplete="one-time-code"
            maxLength={6}
            value={code}
            onChange={e => setCode(e.target.value.replace(/\D/g, ''))}
            aria-label="Six-digit code"
            className="mt-3 w-40 rounded-lg border border-neutral-300 px-3 py-2 text-lg tracking-widest dark:border-neutral-700 dark:bg-neutral-950"
          />
          <div className="mt-3 flex gap-3">
            <button
              type="submit"
              disabled={busy || code.length !== 6}
              className="rounded-lg bg-blue px-4 py-2 text-sm font-medium text-on-blue disabled:opacity-50"
            >
              {busy ? 'Checking…' : 'Continue'}
            </button>
            <button type="button" disabled={busy} onClick={() => void sendCode()} className="text-sm underline disabled:opacity-50">
              Send a new code
            </button>
          </div>
        </form>
      )}
      {error && <p role="alert" className="mt-3 text-sm text-red-600">{error}</p>}
    </>,
  )

  if (!task) return null
  return shell(
    <>
      <header className="border-b border-neutral-200 pb-3 dark:border-neutral-800">
        <h1 className="text-lg font-semibold">{task.title}</h1>
        <p className="mt-1 text-xs text-neutral-500">
          Shared with you{task.shared_by ? ` by ${task.shared_by}` : ''} · read-only
          <button type="button" onClick={() => void leave()} className="ml-3 underline">Leave</button>
        </p>
      </header>
      <ol className="mt-4 space-y-4">
        {task.messages.map(m => (
          <li key={m.id} className={m.role === 'person' ? 'rounded-lg bg-neutral-100 p-3 dark:bg-neutral-800' : 'p-1'}>
            <div className="mb-1 text-xs text-neutral-500">
              {m.role === 'person' ? (m.name || 'Participant') : (task.assistant_name || 'Assistant')} · {fmtTime(m.created_at)}
            </div>
            <div className="prose prose-sm max-w-none dark:prose-invert">
              <Markdown text={m.body} />
            </div>
            {m.attachments.length > 0 && (
              <ul className="mt-2 flex flex-wrap gap-2">
                {m.attachments.map(a => (
                  <li key={a.url}>
                    <a href={a.url} target="_blank" rel="noreferrer" className="text-xs underline">{a.name || 'attachment'}</a>
                  </li>
                ))}
              </ul>
            )}
          </li>
        ))}
        {task.messages.length === 0 && <li className="text-sm text-neutral-500">No messages yet.</li>}
      </ol>
    </>,
    true,
  )
}
