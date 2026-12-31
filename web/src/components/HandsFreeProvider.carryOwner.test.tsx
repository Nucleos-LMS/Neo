import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { useEffect, useRef } from 'react'
import { useHandsFree, type HandsFree } from '../lib/handsFree'
import { requestCarry, resetCarry } from '../lib/voiceCarry'
import { HandsFreeProvider } from './HandsFreeProvider'
import { voiceRec } from '../lib/voiceRecorder'

/**
 * Only the thread being LEFT in a voice switch carries the recorded session
 * over. The unmounting provider must ask carryPending() with ITS OWN task
 * number: asked with none ("any switch"), the thread the switch ARRIVED at
 * would also mark the session as carried when it unmounts mid-switch.
 */

function Grab() {
  const hf: HandsFree | null = useHandsFree()
  const started = useRef(false)
  const renders = useRef(0)
  useEffect(() => {
    if (++renders.current < 2) return
    if (hf && !hf.active && !started.current) {
      started.current = true
      hf.startListening()
    }
  })
  return null
}
function Page({ n }: { n: number }) {
  return (
    <HandsFreeProvider items={[]} onSend={() => {}} taskNumber={n}>
      <Grab />
    </HandsFreeProvider>
  )
}

const flush = (ms = 20) => act(async () => { await new Promise(r => setTimeout(r, ms)) })

let ends: { reason: string; carry: boolean | undefined }[] = []

beforeEach(() => {
  ends = []
  resetCarry()
  vi.spyOn(voiceRec, 'event').mockImplementation(() => {})
  vi.spyOn(voiceRec, 'snapshot').mockImplementation(() => {})
  vi.spyOn(voiceRec, 'end').mockImplementation((reason: string, carry?: boolean) => { ends.push({ reason, carry }) })
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(() => Promise.resolve())
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {})
})
afterEach(() => {
  resetCarry()
  vi.restoreAllMocks()
})

async function mountAndStart(n: number) {
  const r = render(<Page n={n} />)
  r.rerender(<Page n={n} />)
  await flush()
  return r
}

describe('unmount hands the recorded session over only from the thread being left', () => {
  it('the thread the switch is leaving carries the session', async () => {
    const r = await mountAndStart(1)
    requestCarry(1, 2)
    r.unmount()
    expect(ends).toEqual([{ reason: 'unmount', carry: true }])
  })

  it('the thread the switch arrived at does not', async () => {
    const r = await mountAndStart(2)
    requestCarry(1, 2)
    r.unmount()
    expect(ends).toEqual([{ reason: 'unmount', carry: false }])
  })
})
