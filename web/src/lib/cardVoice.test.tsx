import { describe, expect, it, vi, afterEach } from 'vitest'
import { render, cleanup, act } from '@testing-library/react'
import { useState } from 'react'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { VoiceCardRoot } from '../components/live/MessageList'
import { scanCard, type CardControl } from './cardControls'
import {
  optionsSpeech, isRisky, confirmText, matchControl, parseFieldEdit, matchField, cleanValue,
  freeformPrefix, routeToCard, withCardTail, numberedChoices, createCardVoice, FOCUS_MS,
} from './cardVoice'

afterEach(cleanup)

const btn = (name: string, primary = false): CardControl =>
  ({ kind: 'button', name, aliases: [name.toLowerCase()], el: document.createElement('button'), primary })
const field = (name: string, aliases: string[] = [], multiline = false): CardControl =>
  ({ kind: 'text', name, aliases: [name.toLowerCase(), ...aliases], el: document.createElement('input'), multiline })

const EMAIL = [btn('Discard'), btn('Schedule'), btn('Send', true), field('To', ['add recipient']), field('Subject'), field('Email body', [], true)]

/* ------------------------------------------------------------------ */
/* Pure                                                                */
/* ------------------------------------------------------------------ */

describe('optionsSpeech', () => {
  it('reads buttons then fields, from the scan', () => {
    expect(optionsSpeech(EMAIL)).toBe('Options: Discard, Schedule, Send. Fields: To, Subject, Email body.')
  })
  it('says "and" for &', () => {
    expect(optionsSpeech([btn('Approve & ship')])).toBe('Options: Approve and ship.')
  })
  it('a lone picker reads its options numbered', () => {
    const el = document.createElement('div')
    const pick: CardControl = { kind: 'choice', name: 'Suggestions', aliases: [], el,
      options: [{ name: 'Robin Abel', el }, { name: 'Robin Adams', el }] }
    expect(optionsSpeech([pick])).toBe('Options: 1, Robin Abel. 2, Robin Adams.')
    expect(numberedChoices([pick]).map(c => c.name)).toEqual(['Robin Abel', 'Robin Adams'])
  })
  it('screen-required cards point at the task, never list controls', () => {
    expect(optionsSpeech(EMAIL, { screen: true, taskNumber: 3740 })).toBe('This one needs the screen. Open task 3740.')
    expect(optionsSpeech(EMAIL, { screen: true })).toBe('This one needs the screen.')
  })
  it('empty when there is nothing to operate', () => {
    expect(optionsSpeech([])).toBe('')
    expect(withCardTail('The email to Robin.', '')).toBe('The email to Robin.')
    expect(withCardTail('The email to Robin. ', 'Options: Send.')).toBe('The email to Robin. Options: Send.')
  })
})

describe('isRisky / confirmText', () => {
  it.each(['Send', 'Approve & ship', 'Publish', 'Post', 'Delete', 'Discard', 'Schedule', 'Book it', 'Buy now', 'Check out', 'Confirm'])(
    '%s is risky', n => { expect(isRisky(btn(n))).toBe(true) })
  it.each(['Cancel', 'Edit', 'Show more', 'No thanks', 'Attach'])('%s is not', n => { expect(isRisky(btn(n))).toBe(false) })
  it('any primary-styled button is risky, whatever it is called', () => {
    expect(isRisky(btn('Make it so', true))).toBe(true)
  })
  it('only buttons are risky', () => {
    expect(isRisky(field('Send to'))).toBe(false)
  })
  it('confirm text', () => {
    expect(confirmText('Approve & ship', 'the approval card')).toBe('Approve and ship the approval card? Say yes to confirm.')
    expect(confirmText('Schedule · Nov 20, 3:00 PM', 'the email to Robin')).toBe('Schedule the email to Robin? Say yes to confirm.')
  })
})

describe('matchControl', () => {
  const AP = [btn('Approve & ship', true)]
  it('"A proven ship." hits Approve & ship', () => {
    const p = matchControl('A proven ship.', AP)
    expect(p).toMatchObject({ kind: 'button', ctl: { name: 'Approve & ship' } })
  })
  it('sound-alike button names', () => {
    expect(matchControl('send', EMAIL)).toMatchObject({ ctl: { name: 'Send' } })
    expect(matchControl('okay discard it', EMAIL)).toMatchObject({ ctl: { name: 'Discard' } })
    expect(matchControl('schedule.', EMAIL)).toMatchObject({ ctl: { name: 'Schedule' } })
  })
  it('skip words', () => {
    expect(matchControl('skip', EMAIL)).toEqual({ kind: 'skip' })
    expect(matchControl('next.', EMAIL)).toEqual({ kind: 'skip' })
  })
  it('ordinals pick the n-th read option', () => {
    expect(matchControl('number 2', EMAIL)).toMatchObject({ ctl: { name: 'Schedule' } })
    expect(matchControl('the third one', EMAIL)).toMatchObject({ ctl: { name: 'Send' } })
    expect(matchControl('number 9', EMAIL)).toBeNull()
  })
  it('a sentence is a message, not a pick', () => {
    expect(matchControl('I think we should send this to Shiloh before Friday', EMAIL)).toBeNull()
    expect(matchControl('hello there', EMAIL)).toBeNull()
    // Eight words that strip (fillers) down to "send" are still a sentence.
    expect(matchControl('please um uh okay now press send it', EMAIL)).toBeNull()
  })
})

describe('field edits', () => {
  it('parses the spoken shapes', () => {
    expect(parseFieldEdit('Set the subject to Lunch Thursday.')).toEqual({ field: 'subject', value: 'Lunch Thursday.', mode: 'replace' })
    expect(parseFieldEdit('change to to robin')).toEqual({ field: 'to', value: 'robin', mode: 'replace' })
    expect(parseFieldEdit('Subject: Lunch plans')).toEqual({ field: 'Subject', value: 'Lunch plans', mode: 'replace' })
    expect(parseFieldEdit('add Shiloh to cc')).toEqual({ field: 'cc', value: 'Shiloh', mode: 'append' })
    expect(parseFieldEdit('send it')).toBeNull()
  })
  it('matches fields by name, alias, word or sound', () => {
    expect(matchField('subject', EMAIL)!.name).toBe('Subject')
    expect(matchField('the body', EMAIL)!.name).toBe('Email body')
    expect(matchField('recipient', EMAIL)!.name).toBe('To')
    expect(matchField('subjekt', EMAIL)!.name).toBe('Subject')
    expect(matchField('weather', EMAIL)).toBeNull()
  })
  it('cleanValue drops ASR periods on one-liners only', () => {
    expect(cleanValue('Lunch.')).toBe('Lunch')
    expect(cleanValue('See you then.', true)).toBe('See you then.')
  })
  it('freeformPrefix tags model edits with the card', () => {
    expect(freeformPrefix('make it shorter', { id: 'AAMk1', label: 'the email to Robin' }))
      .toBe('[About the card AAMk1 (the email to Robin) — update that draft:] ')
    expect(freeformPrefix('make', { id: 'x', label: 'y' })).toBeNull()
    expect(freeformPrefix('what time is it', { id: 'x', label: 'y' })).toBeNull()
  })
})

describe('routeToCard', () => {
  it('a pending confirm always gets the answer', () => {
    expect(routeToCard('yes', 'half a message', true)).toBe(true)
  })
  it('session commands spoken alone never reach a card ("end" ≠ Send)', () => {
    expect(routeToCard('end', '', false)).toBe(false)
    expect(routeToCard('stop', '', false)).toBe(false)
    expect(routeToCard('repeat that', '', false)).toBe(false)
  })
  it('while composing, nothing reaches a card', () => {
    expect(routeToCard('send', 'tell Shiloh I am in', false)).toBe(false)
  })
  it('otherwise it does', () => {
    expect(routeToCard('send', '', false)).toBe(true)
  })
})

/* ------------------------------------------------------------------ */
/* The controller over a NEW card — zero voice code knows it            */
/* ------------------------------------------------------------------ */

// A card type that did not exist when the voice code was written. Nothing in
// lib/ names it; it is operable purely because it renders real controls.
function RefundCard({ onRefund, onHold, onAmount }: { onRefund: () => void; onHold: () => void; onAmount: (v: string) => void }) {
  const [amount, setAmount] = useState('40.00')
  const [menu, setMenu] = useState(false)
  const [reason, setReason] = useState('damaged')
  return (
    <div>
      <p>Refund for order 1182</p>
      <label htmlFor="amt">Amount</label>
      <input id="amt" value={amount} onChange={e => { setAmount(e.target.value); onAmount(e.target.value) }} />
      <select aria-label="Reason" value={reason} onChange={e => setReason(e.target.value)}>
        <option value="damaged">Damaged</option><option value="late">Arrived late</option>
      </select>
      <span data-testid="reason">{reason}</span>
      <button onClick={onHold}>Hold for review</button>
      <button onClick={() => setMenu(m => !m)} aria-expanded={menu}>More</button>
      <button className="bg-ink text-white" onClick={onRefund}>Make it right</button>
      {menu && (
        <div role="menu" aria-label="More actions">
          <button role="menuitem" onClick={onHold}>Escalate</button>
          <button role="menuitem">Copy link</button>
        </div>
      )}
    </div>
  )
}

const flush = async () => { await act(async () => { for (let i = 0; i < 5; i++) await Promise.resolve() }) }

function setup() {
  const said: string[] = []
  let t = 1_000
  const fns = { onRefund: vi.fn(), onHold: vi.fn(), onAmount: vi.fn() }
  render(<VoiceCardRoot id="refund-1182" taskNumber={3740}><RefundCard {...fns} /></VoiceCardRoot>)
  const cv = createCardVoice({ say: s => said.push(s), now: () => t, wait: () => Promise.resolve() })
  const advance = (ms: number) => { t += ms }
  const handle = (s: string) => { let r!: ReturnType<typeof cv.handle>; act(() => { r = cv.handle(s) }); return r }
  return { said, cv, fns, advance, handle }
}

describe('createCardVoice over a card the voice code has never heard of', () => {
  it('reads its live options and fields', () => {
    const { cv } = setup()
    expect(cv.tail('refund-1182')).toBe('Options: Hold for review, More, Make it right. Fields: Amount, Reason.')
    expect(cv.tail('not-on-screen')).toBe('')
  })

  it('a safe button is pressed at once; the card\'s own onClick runs', async () => {
    const { cv, fns, said, handle } = setup()
    cv.focusCard('refund-1182', 'the refund card')
    expect(handle('hold for review')).toEqual({ consumed: true })
    expect(fns.onHold).toHaveBeenCalledTimes(1)
    await flush()
    expect(said.at(-1)).toBe('Hold for review: done.')
  })

  it('the primary-styled button waits for a spoken yes', async () => {
    const { cv, fns, said, handle } = setup()
    cv.focusCard('refund-1182', 'the refund card')
    handle('make it right')
    expect(fns.onRefund).not.toHaveBeenCalled()
    expect(said.at(-1)).toBe('Make it right the refund card? Say yes to confirm.')
    handle('yes')
    expect(fns.onRefund).toHaveBeenCalledTimes(1)
  })

  it('"no", anything else, or an expired confirm never presses', () => {
    const { cv, fns, said, handle, advance } = setup()
    cv.focusCard('refund-1182', 'the refund card')
    handle('make it right'); handle('no')
    expect(said.at(-1)).toBe('Cancelled.')
    handle('make it right'); handle('what was the order number again')
    handle('make it right'); advance(FOCUS_MS + 1); handle('yes')
    expect(fns.onRefund).not.toHaveBeenCalled()
    expect(cv.state.pending).toBeNull()
  })

  it('a button that vanished before the yes is not pressed', () => {
    const { cv, fns, said, handle } = setup()
    cv.focusCard('refund-1182', 'the refund card')
    handle('make it right')
    const b = Array.from(document.querySelectorAll('button')).find(x => x.textContent === 'Make it right')!
    b.remove()
    handle('yes')
    expect(fns.onRefund).not.toHaveBeenCalled()
    expect(said.at(-1)).toBe('That card changed. Nothing was pressed.')
  })

  it('sets a field through React and reads it back', () => {
    const { cv, fns, said, handle } = setup()
    cv.focusCard('refund-1182', 'the refund card')
    handle('set the amount to 25.')
    expect(fns.onAmount).toHaveBeenLastCalledWith('25')
    expect(said.at(-1)).toBe('Amount set to 25.')
  })

  it('picks a select option by name', () => {
    const { cv, said, handle } = setup()
    cv.focusCard('refund-1182', 'the refund card')
    handle('change reason to arrived late')
    expect(document.querySelector('[data-testid="reason"]')!.textContent).toBe('late')
    expect(said.at(-1)).toBe('Reason set to Arrived late.')
  })

  it('a button that opens a menu: the menu is scanned and read, then operable', async () => {
    const { cv, fns, said, handle } = setup()
    cv.focusCard('refund-1182', 'the refund card')
    handle('more')
    await flush()
    expect(said.at(-1)).toBe('More actions. Options: 1, Escalate. 2, Copy link.')
    handle('number one')
    expect(fns.onHold).toHaveBeenCalledTimes(1)
  })

  it('actOn("send number 2"-style) goes straight to the named button\'s confirm', () => {
    const { cv, fns, said } = setup()
    act(() => { expect(cv.actOn('refund-1182', 'the refund card', 'make it right')).toBe(true) })
    expect(said.at(-1)).toMatch(/Say yes to confirm/)
    expect(fns.onRefund).not.toHaveBeenCalled()
    expect(cv.actOn('gone', 'x')).toBe(false)
  })

  it('a verb with no matching button reads the options instead', () => {
    const { cv, said } = setup()
    act(() => { cv.actOn('refund-1182', 'the refund card', 'send') })
    expect(said.at(-1)).toBe('the refund card. Options: Hold for review, More, Make it right. Fields: Amount, Reason.')
  })

  it('a free-form edit is not consumed and carries the card prefix for the model', () => {
    const { cv, handle } = setup()
    cv.focusCard('refund-1182', 'the refund card')
    expect(handle('make the note friendlier')).toEqual({
      consumed: false, prefix: '[About the card refund-1182 (the refund card) — update that draft:] ',
    })
  })

  it('without focus (or after it lapses) nothing is consumed', () => {
    const { cv, fns, handle, advance } = setup()
    expect(handle('hold for review')).toEqual({ consumed: false })
    cv.focusCard('refund-1182', 'the refund card'); advance(FOCUS_MS)
    expect(handle('hold for review')).toEqual({ consumed: false })
    expect(fns.onHold).not.toHaveBeenCalled()
  })

  it('skip blurs the card', () => {
    const { cv, said, handle } = setup()
    cv.focusCard('refund-1182', 'the refund card')
    handle('skip')
    expect(said.at(-1)).toBe('Okay, skipped.')
    expect(cv.state.focus).toBeNull()
  })
})

describe('screen-required and password cards', () => {
  it('says "needs the screen", never fills the password, never presses', () => {
    const save = vi.fn(); const typed = vi.fn()
    const said: string[] = []
    render(
      <VoiceCardRoot id="sec-1" taskNumber={3740}>
        <div><input type="password" aria-label="API key" onChange={typed} /><button onClick={save}>Save</button></div>
      </VoiceCardRoot>,
    )
    const cv = createCardVoice({ say: s => said.push(s), wait: () => Promise.resolve() })
    expect(cv.tail('sec-1')).toBe('This one needs the screen. Open task 3740.')
    cv.focusCard('sec-1', 'the key card')
    expect(cv.handle('set the api key to hunter2')).toEqual({ consumed: false })
    expect(cv.handle('save')).toEqual({ consumed: false })
    expect(save).not.toHaveBeenCalled()
    expect(typed).not.toHaveBeenCalled()
    expect((document.querySelector('input') as HTMLInputElement).value).toBe('')
  })

  it('a data-voice-screen root (connect / browser / cart)', () => {
    const go = vi.fn()
    render(<VoiceCardRoot id="cart-1" taskNumber={12} screen><button onClick={go}>Check out</button></VoiceCardRoot>)
    const said: string[] = []
    const cv = createCardVoice({ say: s => said.push(s) })
    expect(cv.actOn('cart-1', 'the cart', 'check out')).toBe(true)
    expect(said.at(-1)).toBe('the cart. This one needs the screen. Open task 12.')
    expect(go).not.toHaveBeenCalled()
  })
})

describe('auto-send never clicks a card', () => {
  it('silence (an empty utterance) is never consumed and never presses — even with a confirm pending', () => {
    const { cv, fns, handle } = setup()
    cv.focusCard('refund-1182', 'the refund card')
    handle('make it right')
    expect(handle('')).toEqual({ consumed: false })
    expect(handle('   ')).toEqual({ consumed: false })
    expect(fns.onRefund).not.toHaveBeenCalled()
    // …and silence does not eat the pending question either: "yes" still answers it.
    handle('yes')
    expect(fns.onRefund).toHaveBeenCalledTimes(1)
  })

  it('a pending confirm left alone never fires on its own', async () => {
    vi.useFakeTimers()
    try {
      const { cv, fns, handle } = setup()
      cv.focusCard('refund-1182', 'the refund card')
      handle('make it right')
      await vi.advanceTimersByTimeAsync(FOCUS_MS * 3)
      expect(fns.onRefund).not.toHaveBeenCalled()
    } finally { vi.useRealTimers() }
  })

  it('HandsFreeProvider.autoSend only posts the buffer: no card voice, no click', () => {
    const src = readFileSync(resolve(__dirname, '../components/HandsFreeProvider.tsx'), 'utf8')
    const start = src.indexOf('const autoSend = useCallback(')
    expect(start).toBeGreaterThan(0)
    const body = src.slice(start, src.indexOf('}, [', start))
    expect(body).toContain('finishSend(')
    expect(body).not.toMatch(/cardVoice|click|activate|onCardAction|runCardAction|cardCommand/)
  })

  it('scanCard is read-only: scanning presses nothing', () => {
    const { fns } = setup()
    scanCard(document.querySelector('[data-voice-card="refund-1182"]')!)
    expect(fns.onRefund).not.toHaveBeenCalled()
    expect(fns.onHold).not.toHaveBeenCalled()
  })
})

/* ------------------------------------------------------------------ */
/* Spoken acks after a confirmed press                                  */
/* ------------------------------------------------------------------ */

// A send-shaped card: "Sending…" while in flight, then a "Sent" pill — or a
// red error line. `result` decides; the voice code knows none of this.
function SendLikeCard({ result }: { result: { current: () => Promise<void> } }) {
  const [sending, setSending] = useState(false)
  const [sent, setSent] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const go = async () => {
    setSending(true); setErr(null)
    try { await result.current(); setSent(true) } catch (e) { setErr((e as Error).message) } finally { setSending(false) }
  }
  return (
    <div>
      <p>Email to Robin — the deck went out yesterday, sent from my phone.</p>
      {sent ? <span>Sent</span>
        : <button className="bg-blue text-on-blue" disabled={sending} onClick={() => void go()}>{sending ? 'Sending…' : 'Send'}</button>}
      {err && <p className="text-red">{err}</p>}
    </div>
  )
}

// A selfmod-shaped card that states its own outcome from the server ledger.
function ShipLikeCard({ status }: { status: string }) {
  return (
    <div>
      <span hidden data-voice-status={status === 'waiting' ? 'idle' : status}
        data-voice-reason={status === 'failed' ? 'The gate refused this branch' : undefined} />
      <p className="text-red">adds new module — looks like an app</p>
      {status === 'waiting' && <button className="bg-blue text-on-blue">Approve &amp; ship</button>}
      {status === 'accepted' && <span className="animate-spin" />}
      {status === 'done' && <b>Promoted</b>}
    </div>
  )
}

function ackSetup(ui: React.ReactElement, id: string) {
  const said: { text: string; when: string }[] = []
  const waits: (() => void)[] = []
  let t = 1_000
  const view = render(<VoiceCardRoot id={id} taskNumber={3740}>{ui}</VoiceCardRoot>)
  const cv = createCardVoice({
    say: s => said.push({ text: s, when: 'say' }),
    ack: (s, when) => said.push({ text: s, when }),
    now: () => t,
    // Waits resolve only when the test ticks, so the watcher polls exactly
    // as often as the test says and can't run out its budget in between.
    wait: () => new Promise<void>(r => { waits.push(r) }),
  })
  const handle = (s: string) => { act(() => { cv.handle(s) }) }
  const tick = async (n = 1) => {
    for (let i = 0; i < n; i++) {
      await act(async () => {
        for (const r of waits.splice(0)) r()
        for (let j = 0; j < 8; j++) await Promise.resolve()
      })
    }
  }
  return { said, cv, view, handle, tick, advance: (ms: number) => { t += ms } }
}

describe('spoken acks after a confirmed press — any card', () => {
  it('Send: "Sending." on yes, "Sent." only once the card shows it', async () => {
    let finish!: () => void
    const result = { current: () => new Promise<void>(r => { finish = r }) }
    const { said, cv, handle, tick } = ackSetup(<SendLikeCard result={result} />, 'em-1')
    cv.focusCard('em-1', 'the email to Robin')
    handle('send')
    expect(said.at(-1)!.text).toBe('Send the email to Robin? Say yes to confirm.')
    handle('yes')
    expect(said.at(-1)).toEqual({ text: 'Sending.', when: 'now' })
    await tick(2)
    // still in flight: nothing claimed
    expect(said.map(s => s.text)).not.toContain('Sent.')
    await act(async () => { finish() })
    await tick(2)
    expect(said.at(-1)).toEqual({ text: 'Sent.', when: 'later' })
  })

  it('a failure is spoken with the card\'s own reason', async () => {
    const result = { current: () => Promise.reject(new Error('Graph said 401. Reconnect Outlook.')) }
    const { said, cv, handle, tick } = ackSetup(<SendLikeCard result={result} />, 'em-2')
    cv.focusCard('em-2', 'the email')
    handle('send'); handle('yes')
    await tick(3)
    expect(said.at(-1)).toEqual({ text: "That didn't go through: Graph said 401.", when: 'later' })
    expect(said.map(s => s.text)).not.toContain('Sent.')
  })

  it('Approve & ship: "Shipping." → "Approved." (server accepted) → "Shipped."', async () => {
    const { said, cv, view, handle, tick } = ackSetup(<ShipLikeCard status="waiting" />, 'sm-1')
    cv.focusCard('sm-1', 'the update')
    handle('approve and ship'); handle('yes')
    expect(said.at(-1)!.text).toBe('Shipping.')
    await tick(2)
    expect(said.map(s => s.text)).not.toContain('Approved.')
    view.rerender(<VoiceCardRoot id="sm-1" taskNumber={3740}><ShipLikeCard status="accepted" /></VoiceCardRoot>)
    await tick(2)
    expect(said.at(-1)).toEqual({ text: 'Approved.', when: 'later' })
    view.rerender(<VoiceCardRoot id="sm-1" taskNumber={3740}><ShipLikeCard status="done" /></VoiceCardRoot>)
    await tick(2)
    expect(said.at(-1)).toEqual({ text: 'Shipped.', when: 'later' })
  })

  it('a refused promotion: the pre-existing red line is not the reason, the refusal is', async () => {
    const { said, cv, view, handle, tick } = ackSetup(<ShipLikeCard status="waiting" />, 'sm-2')
    cv.focusCard('sm-2', 'the update')
    handle('approve and ship'); handle('yes')
    await tick(2)
    view.rerender(<VoiceCardRoot id="sm-2" taskNumber={3740}><ShipLikeCard status="failed" /></VoiceCardRoot>)
    await tick(2)
    expect(said.at(-1)!.text).toBe("That didn't go through: The gate refused this branch.")
  })

  it('a card that never moves: no success is claimed', async () => {
    const { said, cv, handle, tick } = ackSetup(<ShipLikeCard status="waiting" />, 'sm-3')
    cv.focusCard('sm-3', 'the update')
    handle('approve and ship'); handle('yes')
    await tick(200)
    const texts = said.map(s => s.text)
    expect(texts).not.toContain('Shipped.')
    expect(texts).not.toContain('Approved.')
    expect(texts.at(-1)).toBe('No answer yet. Check the card.')
  })

  it('reset() (session over) silences a watcher', async () => {
    let finish!: () => void
    const result = { current: () => new Promise<void>(r => { finish = r }) }
    const { said, cv, handle, tick } = ackSetup(<SendLikeCard result={result} />, 'em-3')
    cv.focusCard('em-3', 'the email')
    handle('send'); handle('yes')
    await tick(3) // the watcher is polling now
    cv.reset()
    await act(async () => { finish() })
    await tick(4)
    expect(said.map(s => s.text)).not.toContain('Sent.')
  })

  it('skip / no are acknowledged', () => {
    const { said, cv, handle } = ackSetup(<ShipLikeCard status="waiting" />, 'sm-4')
    cv.focusCard('sm-4', 'the update')
    handle('approve and ship'); handle('no')
    expect(said.at(-1)).toEqual({ text: 'Cancelled.', when: 'now' })
    handle('skip')
    expect(said.at(-1)).toEqual({ text: 'Okay, skipped.', when: 'now' })
  })

  it('"Ruben Shep." on a focused card asks first and never presses without the yes', () => {
    const clicked = vi.fn()
    render(<VoiceCardRoot id="sm-5" taskNumber={3740}><button className="bg-blue text-on-blue" onClick={clicked}>Approve &amp; ship</button></VoiceCardRoot>)
    const said: string[] = []
    const cv = createCardVoice({ say: s => said.push(s), wait: () => Promise.resolve() })
    cv.focusCard('sm-5', 'the update')
    act(() => { cv.handle('Ruben Shep.') })
    expect(clicked).not.toHaveBeenCalled()
    expect(said.at(-1)).toBe('Approve and ship the update? Say yes to confirm.')
    act(() => { cv.handle('A proven ship.') }) // not a yes: dropped, re-asked
    expect(clicked).not.toHaveBeenCalled()
    act(() => { cv.handle('yes') })
    expect(clicked).toHaveBeenCalledTimes(1)
  })

  it('"Ruben Shep." with no card in focus does nothing', () => {
    const clicked = vi.fn()
    render(<VoiceCardRoot id="sm-6" taskNumber={3740}><button onClick={clicked}>Approve &amp; ship</button></VoiceCardRoot>)
    const cv = createCardVoice({ say: () => {}, wait: () => Promise.resolve() })
    let r: ReturnType<typeof cv.handle> | undefined
    act(() => { r = cv.handle('Ruben Shep.') })
    expect(r).toEqual({ consumed: false })
    expect(clicked).not.toHaveBeenCalled()
  })
})
