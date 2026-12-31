import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import clsx from 'clsx'
import { answerAiCompanies, getAiCompanies, type AiCompanies, type AiCompany } from '../lib/api'

/** Permission before anything goes to an outside AI company.
 *
 *  AiPermissionPage covers the app the first time somebody opens it, and
 *  once more when a company they were never shown is connected. AiCompaniesSettings
 *  is where they change their mind. The names and what each one gets come from
 *  the server; the server also refuses to send without a yes, so a page that
 *  fails to load never lets anything through. */

export const AI_COMPANIES_CHANGED = 'neo:ai-companies'
const SECTION = 'AI companies'

function useAiCompanies() {
  const [data, setData] = useState<AiCompanies | null>(null)
  const [failed, setFailed] = useState(false)
  const load = useCallback(() => getAiCompanies().then(
    (d) => { setData(d); setFailed(false) },
    () => setFailed(true)), [])
  useEffect(() => {
    void load()
    // Coming back to the window, or an answer given elsewhere on the page.
    window.addEventListener('focus', load)
    window.addEventListener(AI_COMPANIES_CHANGED, load)
    return () => {
      window.removeEventListener('focus', load)
      window.removeEventListener(AI_COMPANIES_CHANGED, load)
    }
  }, [load])
  return { data, setData, failed, load }
}

function Company({ c, children }: { c: AiCompany; children?: React.ReactNode }) {
  return (
    <li className="flex items-start gap-3 py-3">
      <span className="min-w-0 flex-1">
        <span className="block font-medium text-ink">{c.name}</span>
        <span className="mt-0.5 block text-ink-soft">{c.sends}</span>
      </span>
      {children}
    </li>
  )
}

export function AiPermissionPage() {
  const { data, setData } = useAiCompanies()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const box = useRef<HTMLDivElement>(null)
  const open = !!data?.ask

  // While it is up the rest of the app is out of reach for the keyboard and
  // for screen readers, not only behind it.
  useEffect(() => {
    if (!open) return
    const root = document.getElementById('root')
    const before = document.activeElement as HTMLElement | null
    root?.setAttribute('inert', '')
    box.current?.focus()
    return () => { root?.removeAttribute('inert'); before?.focus?.() }
  }, [open])

  if (!data || !open) return null
  const asked = data.companies.filter(c => c.new)
  const added = data.answered

  const answer = async (yes: boolean) => {
    if (busy) return
    setBusy(true); setError('')
    const shown = asked.map(c => c.service)
    try {
      setData(await answerAiCompanies(shown, yes ? shown : []))
      window.dispatchEvent(new Event(AI_COMPANIES_CHANGED))
    } catch { setError('That was not saved, so nothing is shared. Try again.') }
    finally { setBusy(false) }
  }

  return createPortal(
    <div ref={box} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="ai-permission-title"
         className="fixed inset-0 z-[210] overflow-y-auto bg-paper outline-none"
         style={{ paddingTop: 'env(safe-area-inset-top)', paddingBottom: 'env(safe-area-inset-bottom)' }}>
      <div className="mx-auto flex min-h-full max-w-[560px] flex-col justify-center px-6 py-10 text-[15px] leading-relaxed text-ink">
        <h1 id="ai-permission-title" className="text-[24px] font-semibold leading-tight">
          {added ? 'Neo can use another AI company' : 'Neo uses outside AI companies'}
        </h1>
        <p className="mt-3 text-ink-soft">
          {added
            ? 'It was connected after you last chose. Nothing of yours has been sent to it.'
            : 'To answer you, Neo has to send some of your data to the companies below. Nothing of yours is sent to them unless you agree.'}
        </p>
        <ul className="mt-5 divide-y divide-line border-y border-line text-[14px]">
          {asked.map(c => <Company key={c.service} c={c} />)}
        </ul>
        <p className="mt-4 text-[14px] text-ink-soft">
          {added
            ? 'If you choose Not now, everything you use today keeps working.'
            : 'If you choose Not now, you can still open your threads, files and settings, but Neo will not answer.'}
          {' '}You can change this at any time in Settings, General, {SECTION}.
        </p>
        {error && <p role="alert" className="mt-3 text-[14px] text-red">{error}</p>}
        <div className="mt-6 flex flex-col gap-3 sm:flex-row">
          <button type="button" disabled={busy} onClick={() => void answer(true)}
                  className="min-h-[44px] rounded-pill border border-ink bg-ink px-5 text-[15px] font-medium text-paper disabled:opacity-50">
            Agree and continue
          </button>
          <button type="button" disabled={busy} onClick={() => void answer(false)}
                  className="min-h-[44px] rounded-pill border border-ink bg-paper px-5 text-[15px] font-medium text-ink disabled:opacity-50">
            Not now
          </button>
        </div>
        <a href="/privacy" target="_blank" rel="noopener"
           className="mt-3 inline-flex min-h-[44px] items-center self-start text-[14px] text-ink underline underline-offset-2">
          Read the privacy policy
        </a>
      </div>
    </div>,
    document.body,
  )
}

export function AiCompaniesSettings() {
  const { data, setData, failed, load } = useAiCompanies()
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')

  const flip = async (c: AiCompany) => {
    setBusy(c.service); setError('')
    try {
      setData(await answerAiCompanies([c.service], c.agreed ? [] : [c.service]))
      window.dispatchEvent(new Event(AI_COMPANIES_CHANGED))
    } catch { setError(`${c.name} was not changed. Try again.`) }
    finally { setBusy('') }
  }

  return (
    <section className="mt-6 rounded-card border border-line bg-paper p-5 text-[13px]">
      <h2 className="text-[15px] font-medium text-ink">{SECTION}</h2>
      <p className="mt-1 text-ink-soft">
        The outside companies Neo may send your data to so it can answer you. Turn one off and Neo stops
        sending it anything from then on. It does not take back what was already sent.
      </p>
      {data && data.companies.length === 0 && (
        <p className="mt-3 text-ink">No AI company is connected, so nothing is sent.</p>
      )}
      {data && data.companies.length > 0 && (
        <ul className="mt-3 divide-y divide-line border-y border-line">
          {data.companies.map(c => (
            <Company key={c.service} c={c}>
              <button type="button" role="switch" aria-checked={c.agreed} aria-label={`Share with ${c.name}`}
                      disabled={!!busy} onClick={() => void flip(c)}
                      className="-my-2 inline-flex h-11 w-12 shrink-0 items-center justify-center disabled:opacity-60">
                <span className={clsx('relative inline-flex h-6 w-11 items-center rounded-full transition-colors',
                  c.agreed ? 'bg-echo' : 'bg-line')}>
                  <span className={clsx('inline-block h-4 w-4 rounded-full bg-white shadow transition-transform',
                    c.agreed ? 'translate-x-6' : 'translate-x-1')} />
                </span>
              </button>
            </Company>
          ))}
        </ul>
      )}
      {!data && failed && (
        <p role="alert" className="mt-3 text-ink">
          Could not load this just now.{' '}
          <button type="button" onClick={() => void load()} className="underline underline-offset-2">Try again</button>
        </p>
      )}
      {error && <p role="alert" className="mt-3 text-red">{error}</p>}
      <a href="/privacy" target="_blank" rel="noopener"
         className="mt-2 inline-flex min-h-[44px] items-center text-ink underline underline-offset-2">Privacy policy</a>
    </section>
  )
}
