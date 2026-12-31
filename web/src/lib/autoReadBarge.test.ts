import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

// Hands-free "auto-read sometimes doesn't start". The barge
// gate is armed from the TTS fetch, before any sound: a cough or road noise in
// that window marked the reply spoken and held the floor until the next send,
// so only the post's own play button would read it. The provider has no
// harness; these pin the three lines the fix rests on.
describe('HandsFreeProvider: a barge must not swallow an unheard reply', () => {
  const src = readFileSync(resolve(__dirname, '../components/HandsFreeProvider.tsx'), 'utf8')
  const body = (from: string, to: string) => {
    const start = src.indexOf(from)
    expect(start).toBeGreaterThan(0)
    return src.slice(start, src.indexOf(to, start + from.length))
  }

  it('bargeIn puts back an item whose sound never started', () => {
    const b = body('const bargeIn = useCallback(', 'useCallback(')
    expect(b).toMatch(/spokenRef\.current\.delete\(unheard\)/)
  })

  it('the item only counts as heard once play() resolves', () => {
    const s = body('const speak = useCallback(', 'const advance = useCallback(')
    expect(s).toMatch(/unheardRef\.current = (?:from \? null : )?item\.id/)
    const played = s.indexOf('playing = true')
    expect(played).toBeGreaterThan(0)
    expect(s.slice(played, played + 80)).toMatch(/unheardRef\.current = null/)
  })

  it('readNextIfFree releases a floor taken by noise', () => {
    const r = body('const readNextIfFree = useCallback(', 'useEffect(')
    const release = r.search(/if \(bargeWasNoise\(floor\)\) \{\s+floorRef\.current = false\s+floor\.interrupted = false/)
    expect(release).toBeGreaterThan(0)
    // The floor rule itself now lives in lib/readQueue pickNextRead.
    expect(release).toBeLessThan(r.indexOf('pickNextRead('))
  })

  it('"skip" over a put-back reply skips that reply', () => {
    const k = body("case 'skip':", 'return true')
    expect(k).toMatch(/spokenRef\.current\.add\(requeuedRef\.current\)/)
  })
})
