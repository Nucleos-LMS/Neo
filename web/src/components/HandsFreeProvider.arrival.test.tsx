import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { useEffect, useRef } from 'react'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import { useHandsFree } from '../lib/handsFree'
import type { Speakable } from '../lib/speakable'

// TTS must never be fetched for history; it just has to exist for the arrival line.
vi.mock('../lib/api', async orig => ({
  ...(await orig<typeof import('../lib/api')>()),
  ttsSpeech: vi.fn(() => new Promise(() => {})),
  ttsSpeechFirst: vi.fn(() => new Promise(() => {})),
}))

import { HandsFreeProvider } from './HandsFreeProvider'
import { voiceRec } from '../lib/voiceRecorder'

/**
 * Arrival after a jump: the bridge resumed the session
 * the moment the thread loaded, but the provider's item list was the previous
 * render's (empty), so NOTHING was marked heard and the oldest message — a
 * 20-paragraph reply — started reading. These render the REAL provider
 * with a child that starts the session from its effect, exactly like
 * VoiceThreadBridge does, in the same commit the messages arrive in.
 */
const OLD: Speakable[] = [
  { id: '7175', text: 'Pulling the calendar event for attendees.\n\nParagraph two.' },
  { id: '7176', text: 'Another old reply.' },
]

function Arriver({ ready, via }: { ready: boolean; via: 'arrive' | 'startListening' }) {
  const hf = useHandsFree()
  const done = useRef(false)
  useEffect(() => {
    if (!ready || !hf || hf.active || done.current) return
    done.current = true
    if (via === 'arrive') hf.arrive?.()
    else hf.startListening()
  }, [ready, hf, via])
  return null
}

function Page({ items, ready, via }: { items: Speakable[]; ready: boolean; via: 'arrive' | 'startListening' }) {
  return (
    <HandsFreeProvider items={items} onSend={() => {}} taskNumber={12}>
      <Arriver ready={ready} via={via} />
    </HandsFreeProvider>
  )
}

let spoke: string[] = []
beforeEach(() => {
  spoke = []
  vi.spyOn(voiceRec, 'event').mockImplementation((name: string, data?: Record<string, unknown>) => {
    if (name === 'speak') spoke.push(String(data?.item))
  })
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(() => Promise.resolve())
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
})
afterEach(() => { vi.restoreAllMocks() })

describe('arriving in a thread never reads its backlog', () => {
  for (const via of ['arrive', 'startListening'] as const) {
    it(`${via}: messages that load in the same commit are all marked heard`, async () => {
      const r = render(<Page items={[]} ready={false} via={via} />)
      await act(async () => { r.rerender(<Page items={OLD} ready via={via} />) })
      await act(async () => { await new Promise(res => setTimeout(res, 20)) })
      expect(spoke).toEqual([])
      // The one arrival line (VoiceThreadBridge adds it) IS read; history is not.
      const line = { id: 'voice-say-arrive-12-1', text: 'Now in task 12, sample recap. Want me to read the last message?' }
      await act(async () => { r.rerender(<Page items={[...OLD, line]} ready via={via} />) })
      await act(async () => { await new Promise(res => setTimeout(res, 20)) })
      expect(spoke).toEqual([line.id])
      r.unmount()
    })
  }
})

describe('source pins: the arrival path', () => {
  const here = dirname(fileURLToPath(import.meta.url))
  const provider = readFileSync(join(here, 'HandsFreeProvider.tsx'), 'utf8')
  const bridge = readFileSync(join(here, 'VoiceThreadBridge.tsx'), 'utf8')
  it('the bridge resumes a carried jump with arrive(), not a plain startListening', () => {
    expect(bridge).toMatch(/if \(hf\.arrive\) hf\.arrive\(\)/)
  })
  it('a carried start skips the unlock play that raced the first real read', () => {
    expect(provider).toMatch(/if \(opts\?\.carried\) voiceRec\.event\('unlock_skipped'/)
  })
  it('a playing paragraph is watched, and a fault heals instead of going quiet', () => {
    // The watch (lib/audioHealth assessPlay) feeds healAudio; behaviour is
    // pinned by HandsFreeProvider.audioHeal.test.tsx.
    expect(provider).toMatch(/if \(a\.fault\) healAudioRef\.current\(a\.fault\)/)
    const at = provider.indexOf('const healAudio = useCallback(')
    expect(at).toBeGreaterThan(0)
    const block = provider.slice(at, at + 4000)
    expect(block).toMatch(/tts_silent/)
    expect(block).toMatch(/speakSeqRef\.current\+\+/)
    expect(block).toMatch(/handlersRef\.current\?\.listen\(\)/)
  })
  it('speak() with no element listens instead of sitting in barge', () => {
    expect(provider).toMatch(/if \(!el0\) \{\s*voiceRec\.event\('speak_failed'[\s\S]{0,80}handlersRef\.current\?\.listen\(\)/)
  })
})
