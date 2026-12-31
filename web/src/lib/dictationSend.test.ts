import { describe, expect, it } from 'vitest'
import { splitTrailingSend } from './dictationSend'

describe('splitTrailingSend', () => {
  it('strips a standalone "Send." sentence', () => {
    expect(splitTrailingSend("Let's meet after lunch tomorrow. Cool. Thanks. Send."))
      .toBe("Let's meet after lunch tomorrow. Cool. Thanks.")
  })
  it('accepts the variants and lead-ins', () => {
    expect(splitTrailingSend('Ship the deck. Send it.')).toBe('Ship the deck.')
    expect(splitTrailingSend('Ship the deck. Okay, send it now!')).toBe('Ship the deck.')
    expect(splitTrailingSend('Ship the deck! send')).toBe('Ship the deck!')
    expect(splitTrailingSend('Ship the deck Send.')).toBe('Ship the deck')
    expect(splitTrailingSend('Ship the deck. Send.  ')).toBe('Ship the deck.')
  })
  it('a take that is only "Send." leaves nothing to send', () => {
    expect(splitTrailingSend('Send.')).toBe('')
  })
  it('keeps send when it is part of the sentence', () => {
    expect(splitTrailingSend("Tell him I'll send")).toBeNull()
    expect(splitTrailingSend("Tell him I'll send it.")).toBeNull()
    expect(splitTrailingSend('Send the deck to Shiloh.')).toBeNull()
    expect(splitTrailingSend('That was a godsend.')).toBeNull()
    expect(splitTrailingSend('Please resend.')).toBeNull()
    expect(splitTrailingSend('Send. Then the deck.')).toBeNull()
    expect(splitTrailingSend('')).toBeNull()
  })
})
