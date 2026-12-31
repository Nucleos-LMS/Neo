import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import {
  splitParagraphs, resumeOffset, nextParagraph, prevParagraph, blockForParagraph, isFastKind,
} from './readCursor'
import { parseUtterance } from './voiceCommands'
import { routeToCard } from './cardVoice'

const P1 = 'The dead-zone fix passed its gate checks and is waiting for your tap on the card.'
const P2 = 'Words you say just as Neo starts replying are kept now. Before, they were thrown away.'

describe('splitParagraphs', () => {
  it('splits on blank lines', () => {
    expect(splitParagraphs(`${P1}\n\n${P2}`)).toEqual([P1, P2])
  })
  it('makes each list item its own paragraph, folding a short intro into the first', () => {
    const out = splitParagraphs(`What ships:\n1. ${P1}\n2. ${P2}`)
    expect(out).toHaveLength(2)
    expect(out[0]).toContain('What ships:')
    expect(out[0]).toContain(P1)
    expect(out[1]).toContain(P2)
  })
  it('a short trailing piece joins the previous paragraph', () => {
    expect(splitParagraphs(`${P1}\n\nThanks.`)).toEqual([`${P1}\n\nThanks.`])
  })
  it('short text is one paragraph; empty is none', () => {
    expect(splitParagraphs('Sent.')).toEqual(['Sent.'])
    expect(splitParagraphs('  ')).toEqual([])
  })
})

describe('cursor arithmetic', () => {
  const c = { itemId: 'm1', para: 1, total: 3, offsetSec: 10 }
  it('resumes a little before where it stopped, snapping to the start when close', () => {
    expect(resumeOffset(10)).toBe(8)
    expect(resumeOffset(2.5)).toBe(0)
  })
  it('next paragraph moves on and runs out at the end', () => {
    expect(nextParagraph(c)).toEqual({ ...c, para: 2, offsetSec: 0 })
    expect(nextParagraph({ ...c, para: 2 })).toBeNull()
  })
  it('back: start of this paragraph first, then the previous one', () => {
    expect(prevParagraph(c)).toEqual({ ...c, offsetSec: 0 })
    expect(prevParagraph({ ...c, offsetSec: 1 })).toEqual({ ...c, para: 0, offsetSec: 0 })
  })
})

describe('blockForParagraph', () => {
  it('finds the on-screen block that shows a paragraph, through markdown', () => {
    const blocks = ['What ships when you tap:', 'A "Processing…" indicator in the input box', 'Words you say just as Neo starts']
    expect(blockForParagraph(blocks, '2. **Words you say** just as Neo starts replying')).toBe(2)
    expect(blockForParagraph(blocks, 'Nothing like this')).toBe(-1)
  })
})

describe('voice commands Avery named', () => {
  it.each([
    ['next', 'skip'], ['skip', 'skip'], ['Next.', 'skip'],
    ['next paragraph', 'nextPara'], ['skip paragraph', 'nextPara'], ['Skip this paragraph.', 'nextPara'],
    ['close', 'stop'], ['Stop.', 'stop'], ['close voice mode', 'stop'], ['close hands-free', 'stop'],
    ['continue', 'resume'], ['keep going', 'resume'], ['resume', 'resume'],
    ['previous paragraph', 'prevPara'], ['hold on', 'pause'], ['wait', 'pause'],
  ])('%s -> %s', (said, kind) => {
    expect(parseUtterance(said)?.kind).toBe(kind)
  })
  it('the same words inside a sentence are content', () => {
    expect(parseUtterance('next week we should close the deal')?.kind).toBe('append')
    expect(parseUtterance('continue with the RFP draft')?.kind).toBe('append')
  })
  it('every steering command is a fast command; send and clear are not', () => {
    for (const s of ['next', 'next paragraph', 'stop', 'close', 'continue', 'wait', 'repeat that'])
      expect(isFastKind(parseUtterance(s)!.kind)).toBe(true)
    for (const s of ['send it', 'scratch that', 'tell Shiloh hi'])
      expect(isFastKind(parseUtterance(s)!.kind)).toBe(false)
  })
  it('paragraph commands never press a focused card button', () => {
    expect(routeToCard('next paragraph', '', false)).toBe(false)
    expect(routeToCard('hold on', '', false)).toBe(false)
  })
})

// The provider has no harness; these pin the lines the cursor rests on, in
// the repo's existing style (see autoReadBarge.test.ts).
describe('HandsFreeProvider: an interruption parks the cursor, it does not burn the reply', () => {
  const src = readFileSync(resolve(__dirname, '../components/HandsFreeProvider.tsx'), 'utf8')
  const body = (from: string, to: string) => {
    const start = src.indexOf(from)
    expect(start).toBeGreaterThan(0)
    return src.slice(start, src.indexOf(to, start + from.length))
  }

  it('bargeIn parks the cursor when the reply was already sounding', () => {
    expect(body('const bargeIn = useCallback(', 'useCallback(')).toMatch(/parkCursorRef\.current\(true\)/)
  })

  it('parking records the audio position, backed up for context', () => {
    expect(body('const parkCursor = useCallback(', 'useEffect(')).toMatch(/resumeOffset\(el\.currentTime/)
  })

  it('noise gives the floor back and reading resumes from the cursor first', () => {
    const r = body('const readNextIfFree = useCallback(', 'useEffect(')
    // The order lives in lib/readQueue pickNextRead (behaviour-tested in
    // readQueue.test.ts); the provider must dispatch its 'resume' to the cursor.
    expect(r).toMatch(/pickNextRead\(/)
    expect(r).toMatch(/pick\.kind === 'resume'\) \{\s*resumeCursor\(undefined, pick\.why\)/)
  })

  it('a real message stops auto-resume and resumes the reply once it is sent (no offer)', () => {
    expect(body('const processUtterance = useCallback(', 'const endUtterance')).toMatch(/auto: false, offer: false, afterSend: true/)
  })

  it('reads paragraph by paragraph (first sentence split off, lib/speechSegments), prefetching the next', () => {
    const s = body('const speak = useCallback(', 'const advance = useCallback(')
    expect(s).toMatch(/speechSegments\(spoken\)/)
    expect(s).toMatch(/fetchSeg\(i \+ 1\)/)
  })

  it('fast commands fire off the live transcript before the end-of-utterance silence', () => {
    const f = body('const frameStep = useCallback(', 'const onFrame = useCallback(')
    const fast = f.indexOf('FAST_COMMAND_SILENCE_MS')
    expect(fast).toBeGreaterThan(0)
    expect(fast).toBeLessThan(f.indexOf('silentMsRef.current >= END_SILENCE_MS) {'))
    expect(f).toMatch(/fastCommandOk\(u\)/)
  })
})
