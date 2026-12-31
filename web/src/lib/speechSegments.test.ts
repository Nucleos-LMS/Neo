import { describe, it, expect } from 'vitest'
import {
  firstSentenceEnd, splitFirstSentence, speechSegments, estimateClipSeconds, settleTimes,
  type ClipTiming,
} from './speechSegments'
import { splitParagraphs } from './readCursor'
import { tokenizeWords } from './wordCursor'

const REST = 'The meeting moved to Tuesday at three, and Shiloh confirmed the room.'

describe('splitFirstSentence', () => {
  it('splits the first sentence off a long paragraph', () => {
    expect(splitFirstSentence(`I checked your calendar. ${REST}`)).toEqual([
      'I checked your calendar.', REST,
    ])
  })
  it('splits on ? and ! and keeps a closing quote with its sentence', () => {
    expect(splitFirstSentence(`Want me to send it? ${REST}`)?.[0]).toBe('Want me to send it?')
    expect(splitFirstSentence(`He said "done today." ${REST}`)?.[0]).toBe('He said "done today."')
  })
  it('does not split on abbreviations, initials or decimals', () => {
    expect(firstSentenceEnd('Dr. Smith will call at 3.5 pm today. Then more.')).toBe(
      'Dr. Smith will call at 3.5 pm today.'.length,
    )
    expect(firstSentenceEnd('Talk to J. Smith, e.g. tomorrow. Next one.')).toBe(
      'Talk to J. Smith, e.g. tomorrow.'.length,
    )
    expect(firstSentenceEnd('Ship it to the U.S. office now. Then more.')).toBe(
      'Ship it to the U.S. office now.'.length,
    )
  })
  it('a lower-case continuation is not a new sentence', () => {
    expect(firstSentenceEnd('Version 2. then the next thing. Okay.')).toBe(
      'Version 2. then the next thing.'.length,
    )
  })
  it('leaves short pieces whole: a tiny first sentence or a tiny remainder', () => {
    expect(splitFirstSentence(`Sure. ${REST}`)).toBeNull()
    expect(splitFirstSentence('I checked your calendar. All clear.')).toBeNull()
    expect(splitFirstSentence('One sentence only, no break at all')).toBeNull()
  })
})

describe('speechSegments', () => {
  it('only the FIRST paragraph is split; the rest stay paragraphs', () => {
    const text = `I checked your calendar. ${REST}\n\nSecond paragraph has two sentences in it. Here is the other one, long enough.`
    const paras = splitParagraphs(text)
    const segs = speechSegments(text)
    expect(segs).toEqual(['I checked your calendar.', REST, paras[1]])
  })
  it('same text → same segments (a parked cursor index stays valid)', () => {
    const text = `I checked your calendar. ${REST}\n\nMore here, enough characters to be its own paragraph.`
    expect(speechSegments(text)).toEqual(speechSegments(text))
  })
  it('nothing to split: exactly the paragraphs', () => {
    const text = 'Short one.\n\nAnother paragraph that is long enough to stand on its own here.'
    expect(speechSegments(text)).toEqual(splitParagraphs(text))
    expect(speechSegments('')).toEqual([])
  })
  it('the segments still say every word, in order', () => {
    const text = `I checked your calendar. ${REST}\n\nAnd a final paragraph, long enough to keep.`
    const words = (s: string) => s.split(/\s+/).filter(Boolean)
    expect(speechSegments(text).flatMap(words)).toEqual(words(text))
  })
})

describe('estimated word times for streamed clips', () => {
  const timing = (speech: string, over: Partial<ClipTiming> = {}): ClipTiming => ({
    words: tokenizeWords(speech), times: null, aligned: false, speech, ...over,
  })

  it('estimateClipSeconds grows with the text', () => {
    expect(estimateClipSeconds('')).toBe(0)
    expect(estimateClipSeconds('Hi.')).toBeGreaterThan(0)
    expect(estimateClipSeconds('x'.repeat(150))).toBeCloseTo(10)
  })

  it('a streamed clip with unknown duration gets provisional times at once', () => {
    const tm = timing('I checked your calendar today.', { streamed: true })
    expect(settleTimes(tm, Infinity)).toBe(true)
    expect(tm.provisional).toBe(true)
    expect(tm.times).toHaveLength(tm.words.length)
    expect(tm.times![0]).toBe(0)
    expect(tm.times![tm.times!.length - 1]).toBeGreaterThan(0)
  })

  it('the real duration replaces the guess, then nothing moves again', () => {
    const tm = timing('I checked your calendar today.', { streamed: true })
    settleTimes(tm, NaN)
    const guess = tm.times!.slice()
    expect(settleTimes(tm, 10)).toBe(true)
    expect(tm.provisional).toBe(false)
    expect(tm.times).not.toEqual(guess)
    const settled = tm.times!.slice()
    expect(settleTimes(tm, 12)).toBe(false)
    expect(tm.times).toEqual(settled)
  })

  it('a non-streamed clip waits for its duration (as before)', () => {
    const tm = timing('Plain clip here.')
    expect(settleTimes(tm, Infinity)).toBe(false)
    expect(tm.times).toBeNull()
    expect(settleTimes(tm, 2)).toBe(true)
  })

  it('aligned times are never touched', () => {
    const tm = timing('Aligned.', { aligned: true, times: [0.1], streamed: true })
    expect(settleTimes(tm, 5)).toBe(false)
    expect(tm.times).toEqual([0.1])
  })
})
