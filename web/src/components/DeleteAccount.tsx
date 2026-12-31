import { useEffect, useRef, useState } from 'react'
import {
  ApiError, deleteMyAccount, getAccountDeletion, handOverMainOwner, type AccountDeletion,
} from '../lib/api'

/** Settings > General > Delete my account.
 *
 *  Closed until asked for. Opening it reads what would go and what is handed
 *  over (nothing changes), then takes the typed word plus the password, or a
 *  recent sign-in for people who have none. The server checks all of it
 *  again; this only explains and collects. */

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`

function deletedLines(c: AccountDeletion['counts']): string[] {
  return [
    c.threads ? `${plural(c.threads, 'thread')}, with their files` : '',
    c.saved_logins
      ? `${plural(c.saved_logins, 'saved login')} and cards in your Vault, including any you shared` : '',
    c.connections ? `${plural(c.connections, 'connection')} to your other accounts` : '',
    c.disconnected ? `${plural(c.disconnected, 'connection')} you disconnected earlier` : '',
    c.devices ? `${plural(c.devices, 'paired device')}` : '',
    c.reminders ? `${plural(c.reminders, 'reminder')} still to come` : '',
    c.apps ? `${plural(c.apps, 'app')} only you use` : '',
    'Your settings, skills, phone numbers and anything Neo is still running for you',
  ].filter(Boolean)
}

function keptLines(d: AccountDeletion): string[] {
  const { counts: c, handed_to } = d
  const to = handed_to.join(', ')
  const one = c.threads_handed_over + c.apps_handed_over === 1
  const handed = [
    c.threads_handed_over ? plural(c.threads_handed_over, 'shared thread') : '',
    c.apps_handed_over ? plural(c.apps_handed_over, 'app') : '',
  ].filter(Boolean).join(' and ')
  return [
    handed ? `${handed} other people use, with the files in ${one ? 'it. It goes' : 'them. They go'} to ${to}.` : '',
    'Messages you wrote in other people’s threads, shown as “Former member”.',
    'A note that an account was deleted and when, with a scrambled form of your address.',
    'Copies in backups this Neo already made, until those are removed.',
  ].filter(Boolean)
}

const BLOCKED: Record<string, string> = {
  handing_over: 'The main owner is changing right now. Wait half a minute, then come back.',
  last_owner: 'You are the only super admin here. Make someone else a super admin under Settings, Members, and have them sign in once. Then come back.',
}

const ERRORS: Record<string, string> = {
  password_wrong: 'That password is not right.',
  rate_limited: 'Too many tries. Wait a few minutes, then try again.',
  confirm_wrong: 'Type the word exactly as shown.',
}

const field = 'mt-1 w-full rounded-lg border border-line bg-paper px-3 py-2 text-[16px] text-ink sm:text-[13px]'
const quiet = 'rounded-pill border border-line px-3 py-1.5 text-[13px] font-medium text-ink-soft transition-colors hover:border-ink hover:text-ink'

function Lines({ items }: { items: string[] }) {
  return (
    <ul className="mt-1 list-disc space-y-1 pl-5">
      {items.map(t => <li key={t}>{t}</li>)}
    </ul>
  )
}

const HAND_OVER_ERRORS: Record<string, string> = {
  ...ERRORS,
  server_fixed: 'The main owner is fixed in this server’s settings file. Whoever runs the server has to change it there.',
  not_main_owner: 'You are not the main owner any more. Close this and open it again.',
  cannot_take: 'That person cannot take over. They have to be a super admin who has signed in at least once.',
  under_way: 'The main owner is changing right now. Wait half a minute, then try again.',
  still_running: 'Neo is still working in one of your threads. Wait until it is done, or stop it, then try again.',
}

function SignInAgain({ onCancel }: { onCancel: () => void }) {
  return (
    <div>
      <p>To be sure it is you, sign in again first. Then come back here within 15 minutes.</p>
      <div className="mt-3 flex flex-wrap gap-2">
        <button type="button" onClick={onCancel} className={quiet}>Cancel</button>
        <a href={`/logout?next=${encodeURIComponent('/app/settings/general?find=Delete my account')}`}
           className={quiet}>Sign in again</a>
      </div>
    </div>
  )
}

/** The main owner cannot delete their account until somebody else is. */
function HandOver({ plan, onClose, onProof }: {
  plan: AccountDeletion; onClose: () => void; onProof: () => void
}) {
  const h = plan.hand_over
  const people = h?.people ?? []
  const [to, setTo] = useState(people.length === 1 ? people[0].email : '')
  const [word, setWord] = useState('')
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [done, setDone] = useState('')
  const top = useRef<HTMLParagraphElement>(null)
  useEffect(() => { top.current?.focus() }, [done])

  const ready = !!h && !!to && word === h.confirm_word && (plan.proof !== 'password' || !!password)
  const send = async () => {
    if (!ready || busy) return
    setBusy(true); setError('')
    try { setDone((await handOverMainOwner(to, word, password)).main_owner) }
    catch (e) {
      const err = e instanceof ApiError ? e : null
      const reason = (err?.payload as { reason?: string } | undefined)?.reason
      if (err?.code === 'sign_in_again') onProof()
      else setError(HAND_OVER_ERRORS[reason ?? err?.code ?? ''] ?? 'That did not go through. You are still the main owner. Try again.')
    } finally { setBusy(false) }
  }

  if (done) {
    return (
      <div className="mt-4 text-[13px] text-ink">
        <p ref={top} tabIndex={-1} role="status" className="outline-none">
          <strong className="break-all font-medium">{done}</strong> is the main owner now. You are still a super admin.
          To delete your account, wait half a minute, then open this again.
        </p>
        <button type="button" onClick={onClose} className={`mt-3 ${quiet}`}>Close</button>
      </div>
    )
  }
  const intro = 'You are the main owner of this Neo. Somebody else has to take that over before you can delete your account.'
  if (!h?.possible) {
    return (
      <div className="mt-4 text-[13px] text-ink">
        <p ref={top} tabIndex={-1} role="alert" className="outline-none">
          {intro}{' '}
          {h?.why === 'nobody'
            ? 'Nobody can yet: make someone else a super admin under Settings, Members, and have them sign in once. Then come back.'
            : HAND_OVER_ERRORS.server_fixed}
        </p>
        <button type="button" onClick={onClose} className={`mt-3 ${quiet}`}>Close</button>
      </div>
    )
  }
  return (
    <form className="mt-4 space-y-4 border-t border-line pt-4 text-[13px] text-ink"
          onSubmit={e => { e.preventDefault(); void send() }}>
      <p ref={top} tabIndex={-1} className="outline-none">{intro}</p>
      <div>
        <h3 className="font-medium">What changes</h3>
        <Lines items={[
          'The person you choose becomes the main owner. Only they can hand it on again.',
          'Your threads, saved logins and your own sign-ins stay yours.',
          'Keys the whole organization uses stay with it. Colleagues who worked through your own sign-in have to connect theirs.',
          'Neo’s alerts and calls to the main owner stop until the new one sets where they go.',
        ]} />
      </div>
      {plan.proof === 'sign_in_again' ? <SignInAgain onCancel={onClose} /> : (
        <>
          <label className="block">
            New main owner
            <select value={to} onChange={e => { setTo(e.target.value); setError('') }} className={field}>
              <option value="">Choose a super admin</option>
              {people.map(p => (
                <option key={p.email} value={p.email}>{p.name ? `${p.name} (${p.email})` : p.email}</option>
              ))}
            </select>
          </label>
          <label className="block">
            Type <strong className="font-medium">{h.confirm_word}</strong> to confirm
            <input value={word} onChange={e => setWord(e.target.value)} className={field}
                   autoComplete="off" autoCapitalize="characters" autoCorrect="off" spellCheck={false} />
          </label>
          {plan.proof === 'password' && (
            <label className="block">
              Your Neo password
              <input type="password" value={password} onChange={e => { setPassword(e.target.value); setError('') }}
                     className={field} autoComplete="current-password" />
            </label>
          )}
          {error && <p role="alert" className="text-red">{error}</p>}
          <div className="flex flex-wrap gap-2">
            <button type="button" onClick={onClose} disabled={busy} className={quiet}>Cancel</button>
            <button type="submit" disabled={!ready || busy}
                    className="rounded-pill border border-ink bg-ink px-3 py-1.5 text-[13px] font-medium text-paper disabled:opacity-40">
              {busy ? 'Handing over…' : 'Make them the main owner'}
            </button>
          </div>
        </>
      )}
    </form>
  )
}

export function DeleteAccount({ onDone }: { onDone?: () => void }) {
  const [plan, setPlan] = useState<AccountDeletion | null>(null)
  const [word, setWord] = useState('')
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  // The button that opens this goes away when it opens, and the other way
  // round: hand the keyboard on, or it starts again at the top of the page.
  const opener = useRef<HTMLButtonElement>(null)
  const panel = useRef<HTMLParagraphElement>(null)
  const isOpen = !!plan
  const passwordBox = useRef<HTMLInputElement>(null)
  const wasOpen = useRef(false)
  useEffect(() => {
    if (isOpen !== wasOpen.current) (isOpen ? panel : opener).current?.focus()
    wasOpen.current = isOpen
  }, [isOpen])

  // The button that was pressed is switched off while it waits, which drops
  // the keyboard: after a refusal, go to the box to correct.
  useEffect(() => { if (error && !busy) passwordBox.current?.focus() }, [error, busy])

  const close = () => { setPlan(null); setWord(''); setPassword(''); setError('') }

  const open = async () => {
    setBusy(true); setError('')
    try { setPlan(await getAccountDeletion()) }
    catch { setError('Could not load this just now. Try again.') }
    finally { setBusy(false) }
  }

  const ready = !!plan && word === plan.confirm_word && (plan.proof !== 'password' || !!password)

  const confirm = async () => {
    if (!ready || busy) return
    setBusy(true); setError('')
    try {
      await deleteMyAccount(word, password)
      if (onDone) onDone()
      else window.location.replace('/login?manual=1&deleted=1')
    } catch (e) {
      const err = e instanceof ApiError ? e : null
      const reason = (err?.payload as { reason?: AccountDeletion['blocked'] } | undefined)?.reason
      if (err?.code === 'ownership_first') setPlan({ ...plan!, blocked: reason ?? 'last_owner' })
      else if (err?.code === 'sign_in_again') setPlan({ ...plan!, proof: 'sign_in_again' })
      else setError(ERRORS[err?.code ?? ''] ?? 'That did not go through. Your account is still here. Try again.')
      setBusy(false)
    }
  }

  return (
    <section className="mt-6 rounded-card border border-line bg-paper p-5" aria-busy={busy}>
      <h2 className="text-[15px] font-medium text-ink">Delete my account</h2>
      <p className="mt-1 text-[13px] text-ink-soft">
        Removes your account and what is yours in Neo, and signs you out everywhere. This cannot be undone.
      </p>
      {!plan && (
        <button ref={opener} type="button" onClick={() => void open()} disabled={busy} className={`mt-3 ${quiet}`}>
          Delete my account…
        </button>
      )}

      {plan?.blocked === 'main_owner' && (
        <HandOver plan={plan} onClose={close} onProof={() => setPlan({ ...plan, proof: 'sign_in_again' })} />
      )}

      {plan?.blocked && plan.blocked !== 'main_owner' && (
        <div className="mt-4 text-[13px] text-ink">
          <p ref={panel} tabIndex={-1} role="alert" className="outline-none">{BLOCKED[plan.blocked]}</p>
          <button type="button" onClick={close} className={`mt-3 ${quiet}`}>Close</button>
        </div>
      )}

      {plan && !plan.blocked && (
        <form
          className="mt-4 space-y-4 border-t border-line pt-4 text-[13px] text-ink"
          onSubmit={e => { e.preventDefault(); void confirm() }}
        >
          <p ref={panel} tabIndex={-1} className="outline-none">You are deleting <strong className="break-all font-medium">{plan.email}</strong>.</p>
          <div>
            <h3 className="font-medium">What is deleted</h3>
            <Lines items={deletedLines(plan.counts)} />
          </div>
          <div>
            <h3 className="font-medium">What stays</h3>
            <Lines items={keptLines(plan)} />
          </div>
          <p className="text-ink-soft">
            Neo forgets its access to your Google, Microsoft and other accounts. To also remove Neo from
            the list those services keep, do that in their own security settings.
          </p>

          {plan.proof === 'sign_in_again' ? (
            <SignInAgain onCancel={close} />
          ) : (
            <>
              <label className="block">
                Type <strong className="font-medium">{plan.confirm_word}</strong> to confirm
                <input value={word} onChange={e => setWord(e.target.value)} className={field}
                       autoComplete="off" autoCapitalize="characters" autoCorrect="off" spellCheck={false} />
              </label>
              {plan.proof === 'password' && (
                <label className="block">
                  Your Neo password
                  <input ref={passwordBox} type="password" value={password} onChange={e => { setPassword(e.target.value); setError('') }}
                         className={field} autoComplete="current-password" />
                </label>
              )}
              {error && <p role="alert" className="text-red">{error}</p>}
              <div className="flex flex-wrap gap-2">
                <button type="button" onClick={close} disabled={busy} className={quiet}>Cancel</button>
                <button type="submit" disabled={!ready || busy}
                        className="rounded-pill border border-red bg-red px-3 py-1.5 text-[13px] font-medium text-on-red disabled:opacity-40">
                  {busy ? 'Deleting…' : 'Delete my account'}
                </button>
              </div>
            </>
          )}
        </form>
      )}
      {!plan && error && <p role="alert" className="mt-3 text-[13px] text-red">{error}</p>}
    </section>
  )
}
