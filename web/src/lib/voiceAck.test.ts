import { describe, expect, it } from 'vitest'
import {
  verbForms, actionVerbs, ackTexts, failureText, shortReason, classifyOutcome, successCounts,
  type CardSnap,
} from './voiceAck'
import { isApproveSoundalike, isFocusedApproveSoundalike, parseCardCommand } from './voiceCards'
import { mayAnswerNow } from './floor'

describe('verbForms', () => {
  it('irregulars, -e, -y, CVC doubling, and plain', () => {
    expect(verbForms('send')).toEqual({ ing: 'sending', past: 'sent' })
    expect(verbForms('Approve')).toEqual({ ing: 'approving', past: 'approved' })
    expect(verbForms('ship')).toEqual({ ing: 'shipping', past: 'shipped' })
    expect(verbForms('publish')).toEqual({ ing: 'publishing', past: 'published' })
    expect(verbForms('copy')).toEqual({ ing: 'copying', past: 'copied' })
    expect(verbForms('edit')).toEqual({ ing: 'editing', past: 'edited' })
    expect(verbForms('stop')).toEqual({ ing: 'stopping', past: 'stopped' })
    expect(verbForms('book')).toEqual({ ing: 'booking', past: 'booked' })
    expect(verbForms('buy')).toEqual({ ing: 'buying', past: 'bought' })
    expect(verbForms('proceed')).toEqual({ ing: 'proceeding', past: 'proceeded' })
  })
  it('words that are not actions to narrate', () => {
    for (const w of ['yes', 'More', 'details', 'Sending', 'Approved', '', '…', 'x']) {
      expect(verbForms(w)).toBeNull()
    }
  })
})

describe('actionVerbs', () => {
  it('reads the verbs a button names, not every word on it', () => {
    expect(actionVerbs('Approve & ship')).toEqual(['approve', 'ship'])
    expect(actionVerbs('Approve & ship again')).toEqual(['approve', 'ship'])
    expect(actionVerbs('Send')).toEqual(['send'])
    expect(actionVerbs('Schedule · Nov 20, 3:00 PM')).toEqual(['schedule'])
    expect(actionVerbs('Ask Neo to resolve')).toEqual(['ask'])
    expect(actionVerbs('Check out')).toEqual(['checkout'])
    expect(actionVerbs('Save + publish')).toEqual(['save', 'publish'])
    expect(actionVerbs('Yes')).toEqual([])
    expect(actionVerbs('')).toEqual([])
  })
})

describe('ackTexts — derived from the label, any card', () => {
  it('Avery\'s two: "Shipping." / "Sent."', () => {
    expect(ackTexts('Approve & ship')).toEqual({ start: 'Shipping.', accepted: 'Approved.', done: 'Shipped.' })
    expect(ackTexts('Send')).toEqual({ start: 'Sending.', accepted: null, done: 'Sent.' })
  })
  it('a verb nobody wrote voice code for', () => {
    expect(ackTexts('Publish')).toEqual({ start: 'Publishing.', accepted: null, done: 'Published.' })
    expect(ackTexts('Make it right')).toEqual({ start: 'Making.', accepted: null, done: 'Made.' })
    expect(ackTexts('Refund customer')).toEqual({ start: 'Refunding.', accepted: null, done: 'Refunded.' })
    expect(ackTexts('Check out')).toEqual({ start: 'Checking out.', accepted: null, done: 'Checked out.' })
  })
  it('falls back to "On it." / "Done." when the label is not a verb', () => {
    expect(ackTexts('Yes')).toEqual({ start: 'On it.', accepted: null, done: 'Done.' })
    expect(ackTexts('→')).toEqual({ start: 'On it.', accepted: null, done: 'Done.' })
  })
})

describe('failureText', () => {
  it('names the reason in one short sentence', () => {
    expect(failureText('Graph returned 403. Token expired at 3pm.')).toBe("That didn't go through: Graph returned 403.")
    expect(failureText('')).toBe("That didn't go through.")
    expect(failureText(null)).toBe("That didn't go through.")
    expect(shortReason('one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen'))
      .toBe('one two three four five six seven eight nine ten eleven twelve thirteen fourteen')
  })
})

const snap = (p: Partial<CardSnap> = {}): CardSnap => ({
  present: true, controlLive: true, busy: false, errors: [], successes: {}, ...p,
})

describe('classifyOutcome — the card is the source of truth', () => {
  it('nothing changed yet → pending (never claims success early)', () => {
    expect(classifyOutcome(snap(), snap())).toEqual({ kind: 'pending' })
  })
  it('"Sending…" (busy, control disabled) → pending, not done', () => {
    expect(classifyOutcome(snap(), snap({ busy: true, controlLive: false }))).toEqual({ kind: 'pending' })
  })
  it('a local spinner is not "accepted" — only a card that says so is', () => {
    expect(classifyOutcome(snap(), snap({ busy: true, controlLive: false })).kind).toBe('pending')
    expect(classifyOutcome(snap({ status: 'idle' }), snap({ status: 'accepted', controlLive: false })).kind).toBe('accepted')
  })
  it('control gave way to a settled card, or a success word appeared → done', () => {
    expect(classifyOutcome(snap(), snap({ controlLive: false }))).toEqual({ kind: 'done' })
    expect(classifyOutcome(snap({ successes: { sent: 1 } }), snap({ successes: { sent: 2 } }))).toEqual({ kind: 'done' })
  })
  it('a success word already in the body is not a new success', () => {
    expect(classifyOutcome(snap({ successes: { sent: 1 } }), snap({ successes: { sent: 1 } }))).toEqual({ kind: 'pending' })
  })
  it('a NEW error line → failed with its text; an old one is ignored', () => {
    expect(classifyOutcome(snap({ errors: ['adds new module'] }), snap({ errors: ['adds new module'] })).kind).toBe('pending')
    expect(classifyOutcome(snap(), snap({ errors: ['Send failed: 401'], controlLive: true })))
      .toEqual({ kind: 'failed', reason: 'Send failed: 401' })
  })
  it('failure beats a vanished control', () => {
    expect(classifyOutcome(snap(), snap({ errors: ['nope'], controlLive: false })).kind).toBe('failed')
  })
  it('a card that vanished → gone (nothing is claimed)', () => {
    expect(classifyOutcome(snap(), snap({ present: false })).kind).toBe('gone')
  })
  it('a declared status wins and only a CHANGE counts', () => {
    expect(classifyOutcome(snap({ status: 'failed' }), snap({ status: 'failed' })).kind).toBe('pending')
    expect(classifyOutcome(snap({ status: 'accepted' }), snap({ status: 'done' })).kind).toBe('done')
    expect(classifyOutcome(snap({ status: 'accepted' }), snap({ status: 'failed', statusReason: 'The gate refused this branch' })))
      .toEqual({ kind: 'failed', reason: 'The gate refused this branch' })
    // the heuristics don't second-guess a card that declares itself
    expect(classifyOutcome(snap({ status: 'idle' }), snap({ status: 'pending', controlLive: false })).kind).toBe('pending')
  })
  it('successCounts', () => {
    expect(successCounts('Email — sent. Sent. Approved by owner')).toEqual({ sent: 2, approved: 1 })
  })
})

describe('approve-and-ship soundalikes (iPhone ASR)', () => {
  const heard = ['A proven ship.', 'Ruben Shep.', 'Reuben ship', 'approve and ship', 'Approved ship.',
    'a prove and ship', 'improve and ship', 'approve in chip', 'Rubin shipped.', 'yes, Ruben Shep']
  it('every spelling Avery\'s phone produced matches while a card is focused', () => {
    for (const h of heard) expect(isFocusedApproveSoundalike(h), h).toBe(true)
  })
  it('the wild ones (Ruben…) do NOT act at thread level', () => {
    expect(isApproveSoundalike('Ruben Shep.')).toBe(false)
    expect(parseCardCommand('Ruben Shep.')).toBeNull()
  })
  it('ordinary sentences are not soundalikes', () => {
    for (const s of ['Ruben is shipping the deck tomorrow', 'ship the email to Ruben', 'Ruben', 'shop'])
      expect(isFocusedApproveSoundalike(s), s).toBe(false)
  })
})

describe('mayAnswerNow (the ack right after "yes")', () => {
  it('speaks when the only utterance in flight is the yes being answered', () => {
    expect(mayAnswerNow({ speaking: false, pendingUtterances: 1 })).toBe(true)
    expect(mayAnswerNow({ speaking: false, pendingUtterances: 0 })).toBe(true)
  })
  it('waits when they are talking again or another sentence is queued', () => {
    expect(mayAnswerNow({ speaking: true, pendingUtterances: 1 })).toBe(false)
    expect(mayAnswerNow({ speaking: false, pendingUtterances: 2 })).toBe(false)
  })
})
