import { describe, it, expect } from 'vitest'
import {
  parseNavCommand, spokenNumber, normalizeSpokenNumbers, hasNavCue, matchTasks, ownedTasks, decideNav, speakChoices, topicScore, arrivalSpeech, nearMiss, hedgedCandidates,
} from './voiceNav'
import type { TaskSummary } from './api'

const t = (task_number: number, title: string, extra: Partial<TaskSummary> = {}): TaskSummary =>
  ({ task_number, title, status: 'open', ...extra }) as TaskSummary

const TASKS = [
  t(3741, 'iOS app'),
  t(3742, 'Budget review Q4'),
  t(3743, 'Budget planning 2027'),
  t(3744, 'Globex partnership', { summary: 'Contoso email integration' }),
  t(3750, 'iOS app launch plan', { shared_with_me: true }),
  t(3751, 'Secret salary sheet', { shared_with_me: true }),
]

describe('parseNavCommand — whole utterance only', () => {
  it.each([
    ['go to task 3741', 3741],
    ['Go to task 3741.', 3741],
    ['open task 3741', 3741],
    ['switch to task 3741', 3741],
    ['okay, go to task number 3741', 3741],
    ['go to task #3741', 3741],
    ['go to task 37 41', 3741],
    ['go to task 3,741', 3741],
    ['take me to thread 12 please', 12],
    ['go to the 3741 thread', 3741],
  ])('%s → goto %i', (s, n) => {
    expect(parseNavCommand(s)).toEqual({ kind: 'goto', task: n })
  })

  it.each([
    'I went to task 5 yesterday',
    'go to task 5 and tell them the deck is late',
    'we should switch to task 9 soon',
    'tell Shiloh to open task 3741',
    'go to the store',
    'go to the next one',
    'go to the next thread',
    'I am done',
    'number',
    'go back to the client and say no',
    '',
  ])('%s → not a command', s => {
    expect(parseNavCommand(s)).toBeNull()
  })

  it('topic', () => {
    expect(parseNavCommand('go to the iOS app thread')).toEqual({ kind: 'topic', topic: 'iOS app' })
    expect(parseNavCommand('open my budget task')).toEqual({ kind: 'topic', topic: 'budget' })
    expect(parseNavCommand('switch to the Globex partnership conversation.')).toEqual({ kind: 'topic', topic: 'Globex partnership' })
  })

  it('back', () => {
    expect(parseNavCommand('go back')).toEqual({ kind: 'back' })
    expect(parseNavCommand('Go back.')).toEqual({ kind: 'back' })
    expect(parseNavCommand('take me back')).toEqual({ kind: 'back' })
    expect(parseNavCommand('go to the previous thread')).toEqual({ kind: 'back' })
  })

  it('pick', () => {
    expect(parseNavCommand('number 2')).toEqual({ kind: 'pick', n: 2 })
    expect(parseNavCommand('Number two.')).toEqual({ kind: 'pick', n: 2 })
    expect(parseNavCommand('go to number 3')).toEqual({ kind: 'pick', n: 3 })
    expect(parseNavCommand('the second one')).toEqual({ kind: 'pick', n: 2 })
    // A bare number is not a pick, nor is "send number 2" (a card command).
    expect(parseNavCommand('two')).toBeNull()
    expect(parseNavCommand('send number 2')).toBeNull()
  })
})

describe('matchTasks — owner scoped', () => {
  it('ownedTasks drops shared threads', () => {
    expect(ownedTasks(TASKS).map(x => x.task_number)).toEqual([3741, 3742, 3743, 3744])
  })
  it('one clear match', () => {
    expect(matchTasks(TASKS, 'iOS app').map(x => x.task_number)).toEqual([3741])
    expect(matchTasks(TASKS, 'globex').map(x => x.task_number)).toEqual([3744])
  })
  it('never matches a shared thread, even an exact title', () => {
    expect(matchTasks(TASKS, 'secret salary sheet')).toEqual([])
    expect(matchTasks(TASKS, 'iOS app launch plan').map(x => x.task_number)).not.toContain(3750)
    expect(matchTasks(TASKS, 'launch plan')).toEqual([])
  })
  it('several matches → all of them, for a numbered choice', () => {
    expect(matchTasks(TASKS, 'budget').map(x => x.task_number)).toEqual([3742, 3743])
  })
  it('excludes the current thread', () => {
    expect(matchTasks(TASKS, 'iOS app', 3741)).toEqual([])
  })
  it('summary-only and fuzzy words', () => {
    expect(topicScore(TASKS[3], 'contoso')).toBe(0.5)
    expect(matchTasks(TASKS, 'budjet review').map(x => x.task_number)).toEqual([3742])
    expect(matchTasks(TASKS, 'zebra')).toEqual([])
  })
})

describe('decideNav', () => {
  const ctx = { current: 3742, from: 3741, tasks: TASKS, choices: null }
  it('goto a thread in your list', () => {
    expect(decideNav({ kind: 'goto', task: 3744 }, ctx)).toEqual({ go: 3744 })
  })
  it('goto a thread that is not in your list is refused', () => {
    expect(decideNav({ kind: 'goto', task: 9999 }, ctx).go).toBeUndefined()
  })
  it('goto with no list goes (server decides)', () => {
    expect(decideNav({ kind: 'goto', task: 9999 }, { ...ctx, tasks: null })).toEqual({ go: 9999 })
  })
  it('goto the current thread says so', () => {
    expect(decideNav({ kind: 'goto', task: 3742 }, ctx).go).toBeUndefined()
  })
  it('back', () => {
    expect(decideNav({ kind: 'back' }, ctx)).toEqual({ go: 3741 })
    expect(decideNav({ kind: 'back' }, { ...ctx, from: null }).go).toBeUndefined()
  })
  it('topic: several → numbered choices, then number 2 picks', () => {
    const d = decideNav({ kind: 'topic', topic: 'budget' }, { ...ctx, current: 3741 })
    expect(d.go).toBeUndefined()
    expect(d.choices).toEqual([3742, 3743])
    expect(d.say).toContain('Number 2, task 3743, Budget planning 2027.')
    expect(decideNav({ kind: 'pick', n: 2 }, { ...ctx, choices: d.choices! })).toEqual({ go: 3743, choices: null })
    expect(decideNav({ kind: 'pick', n: 5 }, { ...ctx, choices: d.choices! }).go).toBeUndefined()
  })
  it('pick with no list', () => {
    expect(decideNav({ kind: 'pick', n: 1 }, ctx).go).toBeUndefined()
  })
  it('topic: one → go', () => {
    expect(decideNav({ kind: 'topic', topic: 'globex' }, ctx)).toEqual({ go: 3744 })
  })
  it('topic never lands in a shared thread', () => {
    expect(decideNav({ kind: 'topic', topic: 'salary' }, ctx).go).toBeUndefined()
  })
})

describe('speech', () => {
  it('speakChoices numbers them', () => {
    expect(speakChoices([TASKS[0], TASKS[1]])).toBe(
      'I found 2 threads. Number 1, task 3741, iOS app. Number 2, task 3742, Budget review Q4. Say number 1, or number 2.',
    )
  })
  it('arrival', () => {
    expect(arrivalSpeech(TASKS[0], 3741)).toBe('Now in task 3741, iOS app. Want me to read the last message?')
    expect(arrivalSpeech(null, 77)).toBe('Now in task 77. Want me to read the last message?')
    expect(arrivalSpeech(null, 77, false)).toBe('Now in task 77. Nothing from Neo here yet.')
  })
})

describe('parseNavCommand — the looser goto', () => {
  it.each([
    // The two real utterances from the session recorder.
    ['Cool. And can you jump over to task 3740', 3740],
    ['can you go to task 5', 5],
    ['could you please switch over to task 3741', 3741],
    ["let's jump to task 3741", 3741],
    ['I want to go to task 3741', 3741],
    ['hop over to thread 12 please', 12],
    ['head over to task 3741 now', 3741],
    ['pull up task 3741', 3741],
    ['okay jump to task twenty two ninety four', 2294],
    ['go to task thirty seven forty', 3740],
    ['go to task thirty seven forty one', 3741],
    ['go to task three thousand seven hundred forty one', 3741],
    ['jump to task number two two nine four', 2294],
    ['go to task twenty two oh five', 2205],
    ['take me to task nineteen', 19],
  ])('%s → goto %i', (s, n) => {
    expect(parseNavCommand(s)).toEqual({ kind: 'goto', task: n })
  })

  it.each([
    'go to task five and tell them the deck is late',
    'jump to task 3741 and send the email to Shiloh',
    'we should switch to task 9 soon',
    'tell Shiloh to open task 3741',
    'can you tell Shiloh to go to task 3741',
    'go to task 3741 then reply to Robin',
    'go to task 3741 with the new numbers please',
    // Over the word cap: dictation that happens to start like a command.
    'go to task 3741 the one where we were talking about the budget for next year',
    'jump over to the task where we were doing the voice mode',
  ])('%s → not a local command', s => {
    expect(parseNavCommand(s)).toBeNull()
  })

  it('spoken numbers', () => {
    expect(spokenNumber('two two nine four')).toBe(2294)
    expect(spokenNumber('twenty two ninety four')).toBe(2294)
    expect(spokenNumber('thirty seven forty')).toBe(3740)
    expect(spokenNumber('one hundred twelve')).toBe(112)
    expect(spokenNumber('banana')).toBeNull()
    // A trailing homophone is a word, not a digit.
    expect(normalizeSpokenNumbers('go to task five to Shiloh')).toBe('go to task 5 to Shiloh')
    expect(normalizeSpokenNumbers('the second one')).toBe('the second one')
  })

  it('nav cue: only short utterances with a move word are held for the fast lane', () => {
    expect(hasNavCue('Cool. And can you jump over to the task where we were doing the voice mode')).toBe(true)
    expect(hasNavCue('take me to the budget one')).toBe(true)
    expect(hasNavCue('what did Shiloh say about pricing')).toBe(false)
    expect(hasNavCue(`${'word '.repeat(40)}task`)).toBe(false)
  })
})

describe('hedged numbers ("two two nine four or whatever")', () => {
  const T = (n: number, title = `T${n}`) => ({ task_number: n, title, status: 'open' }) as TaskSummary
  it('a hedge is flagged; a plain number is not', () => {
    expect(parseNavCommand('Go to task two two nine four or whatever. Was.')).toEqual({ kind: 'goto', task: 2294, hedged: true })
    expect(parseNavCommand('can you go to task 2984 I think')).toEqual({ kind: 'goto', task: 2984, hedged: true })
    expect(parseNavCommand('go to task 2984')).toEqual({ kind: 'goto', task: 2984 })
  })
  it('near misses: a digit or two off, a swap, one slip in length', () => {
    expect(nearMiss(2294, 2984)).toBe(true)
    expect(nearMiss(2984, 2948)).toBe(true)
    expect(nearMiss(3740, 374)).toBe(true)
    expect(nearMiss(2294, 3740)).toBe(false)
    expect(nearMiss(2294, 2294)).toBe(false)
  })
  it('the thread you came from leads, then the literal, then other near misses — max 3, never here', () => {
    const tasks = [T(3740), T(2984), T(2294), T(2290), T(2234), T(1111)]
    expect(hedgedCandidates(2294, { current: 3740, from: 2984, tasks })).toEqual([2984, 2294, 2290])
    expect(hedgedCandidates(2294, { current: 2984, from: 2984, tasks })[0]).toBe(2294)
  })
  it('decideNav: several candidates → a list to pick from, never a jump', () => {
    const tasks = [T(3740), T(2984, 'Org24'), T(2294, 'Sample recap')]
    const d = decideNav({ kind: 'goto', task: 2294, hedged: true }, { current: 3740, from: 2984, tasks, choices: null })
    expect(d.go).toBeUndefined()
    expect(d.choices).toEqual([2984, 2294])
    expect(d.say).toMatch(/Number 1, task 2984, Org24\./)
  })
  it('decideNav: one candidate → that one (still confirmed by the caller)', () => {
    const tasks = [T(3740), T(2984, 'Org24')]
    expect(decideNav({ kind: 'goto', task: 2294, hedged: true }, { current: 3740, from: 2984, tasks, choices: null }))
      .toEqual({ go: 2984 })
  })
})
