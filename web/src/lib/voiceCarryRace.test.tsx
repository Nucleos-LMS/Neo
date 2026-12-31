import { describe, it, expect, beforeEach, afterEach } from 'vitest'
import { useEffect, useState } from 'react'
import { render } from '@testing-library/react'
import { requestCarry, carryPending, takeArrival, resetCarry } from './voiceCarry'

// The REAL order React runs a keyed thread switch in (TaskDetailShell keys
// TaskChatPage on the task number): the NEW page renders first — and
// VoiceThreadBridge takes its arrival in a useState initializer, i.e. during
// that render — and only then does the OLD page's unmount cleanup run, which
// is where HandsFreeProvider asks carryPending() whether to hand the mic
// over. When takeArrival cleared the pending switch, the old provider saw
// "no switch", stopped the mic and closed the audio element, and the new
// thread came up deaf and mute on iOS — every parsed "go to task N".
function Page({ n, log }: { n: number; log: string[] }) {
  const [arrival] = useState(() => takeArrival(n))
  useEffect(() => () => { log.push(`unmount ${n} carry=${carryPending(n)}`) }, [n, log])
  return <span>{arrival ? `from ${arrival.from}` : 'plain'}</span>
}

describe('voice switch survives React render-before-cleanup ordering', () => {
  beforeEach(() => resetCarry())
  afterEach(() => resetCarry())

  it('the outgoing page still sees the switch after the incoming page took its arrival', () => {
    const log: string[] = []
    const r = render(<Page key={1} n={1} log={log} />)
    requestCarry(1, 2)
    r.rerender(<Page key={2} n={2} log={log} />)
    expect(r.container.textContent).toBe('from 1')
    expect(log).toEqual(['unmount 1 carry=true'])
  })

  it('the arriving page never thinks it is being switched away from', () => {
    requestCarry(1, 2)
    expect(takeArrival(2)).toEqual({ from: 1 })
    expect(carryPending(2)).toBe(false)
    expect(carryPending(1)).toBe(true)
  })

  it('the arrived thread, leaving before it adopted the mic, does not stash it for nobody', () => {
    const log: string[] = []
    const r = render(<Page key={1} n={1} log={log} />)
    requestCarry(1, 2)
    r.rerender(<Page key={2} n={2} log={log} />)
    r.unmount()
    expect(log).toEqual(['unmount 1 carry=true', 'unmount 2 carry=false'])
  })
})
