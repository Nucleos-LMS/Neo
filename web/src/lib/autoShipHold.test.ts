import { describe, expect, it } from 'vitest'
import { autoShipHoldText } from './selfmod'

const NOW = 1_800_000_000
const clock = (t: number) =>
  new Date(t * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })

describe('autoShipHoldText', () => {
  it('says nothing without a hold', () => {
    expect(autoShipHoldText(null, NOW)).toBeNull()
    expect(autoShipHoldText({ reason: 'mystery' }, NOW)).toBeNull()
  })

  it('names the batch window and when it ends', () => {
    const t = autoShipHoldText({ reason: 'window', until: NOW + 600, batch: 5, waiting: 1 }, NOW)
    expect(t).toBe(`Waiting for the batch window, ships by ${clock(NOW + 600)} or at 5 cards.`)
  })

  it('a window already past ships on the next check', () => {
    expect(autoShipHoldText({ reason: 'window', until: NOW - 5, batch: 5 }, NOW))
      .toBe('Batch window reached, ships on the next check.')
  })

  it('names the load, the limit and the bounded deadline', () => {
    const t = autoShipHoldText({ reason: 'load', load: 0.92, max_load: 0.85, until: NOW + 1800 }, NOW)
    expect(t).toBe(`Held: box load 0.92 > 0.85, ships when it drops, by ${clock(NOW + 1800)} at the latest.`)
  })

  it('names a running promotion', () => {
    expect(autoShipHoldText({ reason: 'promoting' }, NOW)).toMatch(/another promotion is running/)
  })

  it('names a skip and a refusal in plain words', () => {
    expect(autoShipHoldText({ reason: 'skipped', error: 'branch_moved' }, NOW))
      .toBe('Skipped: the branch moved past this commit. Push a new commit to retry.')
    expect(autoShipHoldText({ reason: 'refused', detail: 'merge conflict in tasks.py' }, NOW))
      .toBe('Refused: merge conflict in tasks.py. Needs Neo to resolve.')
  })

  it('never uses an em dash', () => {
    for (const h of [
      { reason: 'window', until: NOW + 60, batch: 5 },
      { reason: 'load', load: 1, max_load: 0.85, until: NOW + 60 },
      { reason: 'promoting' },
      { reason: 'skipped', error: 'x' },
      { reason: 'refused' },
      { reason: 'approved_idle' },
      { reason: 'retrying' },
      { reason: 'environment' },
    ]) expect(autoShipHoldText(h, NOW)).not.toMatch(/[—–]/)
  })

  it('says an approval that is not running is kept, and env retries are automatic', () => {
    expect(autoShipHoldText({ reason: 'approved_idle' }, NOW))
      .toBe('Approved, not running: joins the next auto-ship batch (approval kept).')
    expect(autoShipHoldText({ reason: 'retrying' }, NOW)).toMatch(/retrying once automatically/)
    expect(autoShipHoldText({ reason: 'environment' }, NOW)).toMatch(/super admins notified/)
  })
})
