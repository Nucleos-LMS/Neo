import { describe, it, expect } from 'vitest'
import {
  tokenizeWords, normWord, speakableText, wordTimesFromAlignment, estimateWordTimes,
  wordAt, resumeWordIndex, matchWords, nearestMapped, autoScrollDelta, USER_SCROLL_GRACE_MS,
} from './wordCursor'

describe('tokenizeWords', () => {
  it('splits on whitespace and keeps char offsets into the text', () => {
    const t = 'Hello, world — again.'
    const w = tokenizeWords(t)
    expect(w.map(x => x.text)).toEqual(['Hello,', 'world', 'again.'])
    expect(w.map(x => t.slice(x.start, x.end))).toEqual(['Hello,', 'world', 'again.'])
    expect(w.map(x => x.norm)).toEqual(['hello', 'world', 'again'])
  })
  it('folds case and punctuation', () => {
    expect(normWord('“Don’t!”')).toBe('dont')
    expect(normWord('3,741')).toBe('3741')
  })
})

describe('speakableText (matches what the server speaks)', () => {
  it('strips markdown the same way tts.py does', () => {
    expect(speakableText('**Bold** and [the doc](https://x.y/z) and `code`'))
      .toBe('Bold and the doc and code')
    expect(speakableText('- item one\n- item two')).toBe('item one\nitem two')
    expect(speakableText('See https://example.com/a now')).toBe('See a link now')
    expect(speakableText('## Heading\ntext')).toBe('Heading\ntext')
    expect(speakableText('a\n```\nx=1\n```\nb')).toBe('a\n Code block omitted. \nb'.replace(/[ \t]+/g, ' '))
  })
  it('spoken words line up with the screen words for plain markdown', () => {
    const md = 'The **card** you needed had [scrolled](http://a) out of reach.'
    const words = tokenizeWords(speakableText(md)).map(w => w.norm)
    expect(words).toEqual(['the', 'card', 'you', 'needed', 'had', 'scrolled', 'out', 'of', 'reach'])
  })
})

describe('wordTimesFromAlignment', () => {
  const text = 'Hi there. Go'
  const words = tokenizeWords(text)
  const chars = text
  const starts = Array.from(chars, (_, i) => i * 0.1)
  it('takes each word’s first-character time', () => {
    const ts = wordTimesFromAlignment(text, words, { chars, starts })!
    expect(ts.map(x => +x.toFixed(2))).toEqual([0, 0.3, 1.0])
  })
  it('tolerates whitespace differences', () => {
    const al = { chars: 'Hi  there.Go', starts: Array.from('Hi  there.Go', (_, i) => i) }
    const ts = wordTimesFromAlignment(text, words, al)!
    expect(ts).toEqual([0, 4, 10])
  })
  it('returns null on a real mismatch, a malformed alignment, or none', () => {
    expect(wordTimesFromAlignment(text, words, { chars: 'Hi where. Go', starts })).toBeNull()
    expect(wordTimesFromAlignment(text, words, { chars, starts: starts.slice(1) })).toBeNull()
    expect(wordTimesFromAlignment(text, words, null)).toBeNull()
  })
})

describe('estimateWordTimes', () => {
  it('spreads words over the clip by length, starting at 0, ending before duration', () => {
    const words = tokenizeWords('a bbbbbbbbb c')
    const ts = estimateWordTimes(words, 10)
    expect(ts[0]).toBe(0)
    expect(ts[1]).toBeGreaterThan(0)
    // The long word takes most of the time.
    expect(ts[2] - ts[1]).toBeGreaterThan(ts[1] - ts[0] * 1)
    expect(ts[2]).toBeLessThan(10)
  })
  it('adds a pause after a sentence end', () => {
    const plain = estimateWordTimes(tokenizeWords('aaaa bbbb cccc'), 9)
    const stop = estimateWordTimes(tokenizeWords('aaaa. bbbb cccc'), 9)
    expect(stop[1]).toBeGreaterThan(plain[1])
  })
  it('degrades to zeros without a usable duration', () => {
    expect(estimateWordTimes(tokenizeWords('a b'), NaN)).toEqual([0, 0])
  })
})

describe('wordAt', () => {
  const ts = [0.2, 0.5, 0.9, 1.4]
  it('is the last word that has started', () => {
    expect(wordAt(ts, 0)).toBe(-1)
    expect(wordAt(ts, 0.2)).toBe(0)
    expect(wordAt(ts, 0.49)).toBe(0)
    expect(wordAt(ts, 0.5)).toBe(1)
    expect(wordAt(ts, 1.0)).toBe(2)
    expect(wordAt(ts, 99)).toBe(3)
  })
})

describe('resumeWordIndex', () => {
  const words = tokenizeWords('First sentence here. Now a short one. And then a much longer sentence that goes on and on for quite a while.')
  const idx = (w: string) => words.findIndex(x => x.norm === w)
  it('backs up to the start of the sentence', () => {
    expect(resumeWordIndex(words, idx('short'))).toBe(idx('now'))
    expect(resumeWordIndex(words, idx('here'))).toBe(0)
  })
  it('backs up exactly to a sentence start 8 words back', () => {
    // "And then a much longer sentence that goes on": "on" is 8 after "and".
    const at = idx('and') + 8
    expect(resumeWordIndex(words, at)).toBe(idx('and'))
  })
  it('settles for 3 words back when the sentence began more than 8 words earlier', () => {
    const at = idx('and') + 9
    expect(resumeWordIndex(words, at)).toBe(at - 3)
  })
  it('clamps', () => {
    expect(resumeWordIndex([], 4)).toBe(0)
    expect(resumeWordIndex(words, -2)).toBe(0)
  })
})

describe('matchWords', () => {
  it('maps identical streams one to one', () => {
    expect(matchWords(['a', 'b', 'c'], ['a', 'b', 'c'])).toEqual([0, 1, 2])
  })
  it('skips spoken-only words without derailing', () => {
    const spoken = ['see', 'a', 'link', 'now', 'ok']
    const screen = ['see', 'httpsexamplecom', 'now', 'ok']
    const m = matchWords(spoken, screen)
    expect(m[0]).toBe(0)
    expect(m[3]).toBe(2)
    expect(m[4]).toBe(3)
  })
  it('skips screen-only words', () => {
    expect(matchWords(['a', 'b', 'c'], ['a', 'x', 'b', 'c'])).toEqual([0, 2, 3])
  })
  it('pairs a one-for-one substitution and keeps going', () => {
    expect(matchWords(['ten', 'percent', 'up'], ['ten', '', 'up']).slice(0, 1)).toEqual([0])
    expect(matchWords(['a', 'percent', 'b'], ['a', 'pct', 'b'])).toEqual([0, 1, 2])
  })
  it('starts mid-stream (a paragraph that follows earlier blocks)', () => {
    expect(matchWords(['c', 'd'], ['a', 'b', 'c', 'd'])).toEqual([2, 3])
  })
})

describe('nearestMapped', () => {
  it('holds the previous on-screen word across a spoken-only one', () => {
    expect(nearestMapped([0, -1, 2], 1)).toBe(0)
    expect(nearestMapped([-1, -1, 2], 0)).toBe(2)
    expect(nearestMapped([-1, -1], 1)).toBe(-1)
  })
})

describe('autoScrollDelta', () => {
  const base = { viewTop: 0, viewBottom: 1000, now: 100_000, lastUserScrollAt: 0 }
  it('leaves a word in the comfortable band alone', () => {
    expect(autoScrollDelta({ ...base, wordTop: 400, wordBottom: 420 })).toBe(0)
  })
  it('scrolls a word that ran low back up to ~40%', () => {
    expect(autoScrollDelta({ ...base, wordTop: 900, wordBottom: 920 })).toBe(500)
  })
  it('scrolls a word above the band down into view', () => {
    expect(autoScrollDelta({ ...base, wordTop: -50, wordBottom: -30 })).toBe(-450)
  })
  it('never fights a person who just scrolled', () => {
    expect(autoScrollDelta({ ...base, wordTop: 900, wordBottom: 920, lastUserScrollAt: base.now - 1000 })).toBe(0)
    expect(autoScrollDelta({ ...base, wordTop: 900, wordBottom: 920, lastUserScrollAt: base.now - USER_SCROLL_GRACE_MS })).toBe(500)
  })
})
