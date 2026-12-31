import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { useEffect, useRef } from 'react'
import { useHandsFree, type HandsFree } from '../lib/handsFree'
import type { Speakable } from '../lib/speakable'

vi.mock('../lib/api', async orig => ({
  ...(await orig<typeof import('../lib/api')>()),
  ttsSpeech: vi.fn(() => new Promise(() => {})),
  ttsSpeechFirst: vi.fn(() => new Promise(() => {})),
}))

import { HandsFreeProvider } from './HandsFreeProvider'
import { voiceRec } from '../lib/voiceRecorder'

/**
 * "Call Neo" from the TASK LIST (Avery): the list mints a
 * thread and navigates with startCall; CallAutoStart starts the session from
 * its MOUNT effect — the very first commit, before the provider's own effects
 * have published its handlers. The opening listen() was dropped and the
 * session sat on "Hands-free · Starting…" for 3 minutes with a live mic that
 * nothing transcribed. These start on the FIRST commit, exactly like that.
 */
const hfRef: { current: HandsFree | null } = { current: null }
function StartOnMount({ read }: { read?: string }) {
  const hf = useHandsFree()
  const done = useRef(false)
  useEffect(() => {
    hfRef.current = hf
    if (done.current || !hf) return
    done.current = true
    if (read) hf.start(read)
    else hf.startListening()
  })
  return null
}

let events: string[] = []
beforeEach(() => {
  events = []
  hfRef.current = null
  vi.spyOn(voiceRec, 'event').mockImplementation((name: string) => { events.push(name) })
  vi.spyOn(voiceRec, 'snapshot').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(() => Promise.resolve())
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
})
afterEach(() => { vi.restoreAllMocks() })

const flush = () => act(async () => { await new Promise(r => setTimeout(r, 20)) })

describe('a session started on the first commit still opens', () => {
  it('listen-first (call Neo from the task list) leaves Starting…', async () => {
    const r = render(
      <HandsFreeProvider items={[]} onSend={() => {}} taskNumber={3940}>
        <StartOnMount />
      </HandsFreeProvider>,
    )
    await flush()
    expect(hfRef.current?.active).toBe(true)
    // jsdom has no mic, so listen() parks in 'waiting' for it. Before the fix
    // listen() never ran at all and the state stayed 'starting'.
    expect(hfRef.current?.state).not.toBe('starting')
    expect(hfRef.current?.state).toBe('waiting')
    r.unmount()
  })

  it('read-first started on mount still reads its item', async () => {
    const items: Speakable[] = [{ id: '9001', text: 'Read me.' }]
    const r = render(
      <HandsFreeProvider items={items} onSend={() => {}} taskNumber={3940}>
        <StartOnMount read="9001" />
      </HandsFreeProvider>,
    )
    await flush()
    expect(events).toContain('speak')
    r.unmount()
  })
})
