import { describe, expect, it } from 'vitest'
import {
  cleanCode, codeComplete, codeSentCopy, formatPhone, normalizeE164, phoneErrorCopy,
  sendCodeCopy, sortNumbers,
} from './phoneNumbers'

describe('normalizeE164 (mirrors phone_auth.normalize)', () => {
  it.each([
    ['+14135550100', '+14135550100'],
    ['(413) 555-0100', '+14135550100'],
    ['413.555.0100', '+14135550100'],
    ['14135550100', '+14135550100'],
    ['+44 20 7946 0958', '+442079460958'],
  ])('%s → %s', (raw, out) => expect(normalizeE164(raw)).toBe(out))
  it.each(['', '   ', '12', '555-0100', 'anonymous', '+123', '+1234567890123456'])(
    'refuses %j', raw => expect(normalizeE164(raw)).toBeNull(),
  )
})

describe('formatPhone', () => {
  it('pretty-prints NANP', () => expect(formatPhone('+14135550100')).toBe('+1 (413) 555-0100'))
  it('leaves international as stored', () => expect(formatPhone('+442079460958')).toBe('+442079460958'))
})

describe('code entry', () => {
  it('keeps only 6 digits from a paste', () => expect(cleanCode(' 123-4567 ')).toBe('123456'))
  it('complete only at exactly 6 digits', () => {
    expect(codeComplete('12345')).toBe(false)
    expect(codeComplete('123456')).toBe(true)
  })
})

describe('phoneErrorCopy', () => {
  it('reports attempts left', () => {
    expect(phoneErrorCopy('wrong_code', { attempts_left: 1 })).toMatch(/1 try left/)
    expect(phoneErrorCopy('wrong_code', { attempts_left: 3 })).toMatch(/3 tries left/)
  })
  it('turns retry_after into a wait', () => {
    expect(phoneErrorCopy('throttled', { retry_after: 42 })).toMatch(/42 s/)
    expect(phoneErrorCopy('throttled', { retry_after: 600 })).toMatch(/10 min/)
    expect(phoneErrorCopy('rate_limited', { retry_after: 7200 })).toMatch(/2 h/)
  })
  it('never shows a machine slug', () => {
    for (const c of ['number_taken', 'expired', 'too_many_attempts', 'nope', undefined]) {
      expect(phoneErrorCopy(c)).not.toMatch(/_/)
    }
  })
})

describe('sortNumbers', () => {
  it('unverified first, then oldest first', () => {
    const rows = [
      { number: 'a', verified: true, created_at: 1 },
      { number: 'b', verified: false, created_at: 3 },
      { number: 'c', verified: false, created_at: 2 },
    ]
    expect(sortNumbers(rows).map(r => r.number)).toEqual(['c', 'b', 'a'])
  })
})

describe('verification channel copy (code by voice call)', () => {
  it('says we will CALL and read the code by default', () => {
    expect(sendCodeCopy('+14135550100', 'call'))
      .toBe("We'll call +1 (413) 555-0100 and read you a 6-digit code.")
    expect(sendCodeCopy('+14135550100', 'sms')).toMatch(/^We'll text /)
  })
  it('names the channel the server actually used', () => {
    expect(codeSentCopy('+14135550100', 'call')).toMatch(/calling .* now/)
    expect(codeSentCopy('+14135550100', 'sms')).toMatch(/texted/)
    expect(codeSentCopy('+14135550100', undefined)).toMatch(/calling/)
  })
  it('send_failed copy follows the channel', () => {
    expect(phoneErrorCopy('send_failed', { channel: 'sms' })).toMatch(/text/)
    expect(phoneErrorCopy('send_failed', { channel: 'call' })).toMatch(/call/)
    expect(phoneErrorCopy('send_failed')).toMatch(/call/)
    expect(phoneErrorCopy('invalid_channel')).not.toMatch(/went wrong/)
  })
})
