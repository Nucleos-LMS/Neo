import { describe, expect, it } from 'vitest'
import { parseUtterance } from './voiceCommands'

const kind = (s: string) => parseUtterance(s)?.kind

describe('parseUtterance whole-utterance commands', () => {
  it.each(['Stop.', 'stop listening', 'End.', 'end hands-free', 'Turn off hands free', 'hands free mode off', 'Okay, end it.', 'exit hands-free'])(
    '%s ends the session', s => expect(kind(s)).toBe('stop'),
  )
  it.each(['Skip.', 'next', 'Next one.', 'skip this one', 'Okay, next.'])(
    '%s skips', s => expect(kind(s)).toBe('skip'),
  )
  it.each(['Repeat that.', 'say that again', 'what was that?'])(
    '%s repeats', s => expect(kind(s)).toBe('repeat'),
  )
  it.each(['Read the last message.', 'read me the latest message', "What's the last message?"])(
    '%s reads the last message', s => expect(kind(s)).toBe('readLast'),
  )
  it.each([
    'The stop button ends recording.',
    'Tell Toby the next step is the deck.',
    'We should end the pilot in March.',
    "I'm done",
    'Turn hands free',
  ])('%s is content, not a command', s => expect(kind(s)).toBe('append'))
  it('still sends on a trailing send', () => {
    expect(parseUtterance('Skip the intro, send it')).toEqual({ kind: 'send', text: 'Skip the intro' })
  })
})
