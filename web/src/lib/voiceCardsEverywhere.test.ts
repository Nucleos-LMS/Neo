import { describe, it, expect } from 'vitest'
import { isEverywhereList, speakListEverywhere, parseCardCommand, type VoiceCard } from './voiceCards'

const card = (label: string): VoiceCard => ({ draftId: label, type: 'email', label, verb: 'Send', screenOnly: false, keywords: label })

describe('isEverywhereList — whole utterance', () => {
  it.each([
    "what's waiting on me everywhere",
    'What is waiting on me in all threads?',
    "what's pending for me in all my threads",
    'list my open cards everywhere',
    'what needs my approval across all my threads',
  ])('%s', s => expect(isEverywhereList(s)).toBe(true))
  it.each([
    "what's waiting on me",
    'tell Shiloh what is waiting on me everywhere',
    "what's waiting on me everywhere and also draft a note",
    'everywhere',
  ])('not: %s', s => expect(isEverywhereList(s)).toBe(false))
  it('the per-thread list command is unchanged', () => {
    expect(parseCardCommand("what's waiting on me")).toEqual({ kind: 'list' })
    expect(parseCardCommand("what's waiting on me everywhere")).toBeNull()
  })
})

describe('speakListEverywhere — owner scoped', () => {
  it('numbers every card with its thread, choices map to threads', () => {
    const r = speakListEverywhere([
      { task_number: 3741, title: 'iOS app', cards: [card('the email to robin'), card('the email to shiloh')] },
      { task_number: 3742, title: 'Budget', cards: [card('the Slack message')] },
    ])
    expect(r.choices).toEqual([3741, 3741, 3742])
    expect(r.speech).toBe(
      '3 cards are waiting on you, in 2 threads. Number 1, task 3741, iOS app: the email to robin. '
      + 'Number 2, task 3741, iOS app: the email to shiloh. Number 3, task 3742, Budget: the Slack message. '
      + 'Say go to number 1 to open that thread.',
    )
  })
  it('a shared thread is never listed', () => {
    const r = speakListEverywhere([
      { task_number: 1, title: 'Theirs', cards: [card('x')], shared_with_me: true },
    ])
    expect(r.choices).toEqual([])
    expect(r.speech).toBe('Nothing in any of your threads is waiting on you.')
  })
  it('caps the list', () => {
    const r = speakListEverywhere([{ task_number: 1, title: 'A', cards: Array.from({ length: 12 }, (_, i) => card(`c${i}`)) }])
    expect(r.choices).toHaveLength(10)
    expect(r.speech).toContain('And 2 more.')
  })
})
