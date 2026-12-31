import { describe, it, expect } from 'vitest'
import { allZero, barView, pauseReasonText, type MicStatus, type PauseReason } from './micState'

const healing = (reason: PauseReason, needsTap = false): MicStatus => ({ live: false, reason, healing: true, needsTap })

describe('pauseReasonText / allZero', () => {
  it('every reason has words', () => {
    const all: PauseReason[] = ['recorder', 'background', 'denied', 'connecting', 'ended', 'interrupted', 'asleep', 'no-frames']
    for (const r of all) expect(pauseReasonText(r).length).toBeGreaterThan(3)
  })
  it('allZero is exact, and false on empty', () => {
    expect(allZero([0, 0, 0])).toBe(true)
    expect(allZero([0, 1e-9, 0])).toBe(false)
    expect(allZero([])).toBe(false)
  })
})

describe('barView', () => {
  const live: MicStatus = { live: true }
  it('says Listening only over a live mic', () => {
    expect(barView('listening', live, '')).toEqual({ tone: 'listening', label: 'Listening' })
    expect(barView('listening', live, 'hi').label).toContain('say "send"')
    expect(barView('listening', null, '')).toEqual({ tone: 'busy', label: 'Opening the mic…' })
    expect(barView('listening', healing('connecting'), '').label).toBe('Opening the mic…')
  })
  it('a broken mic reads "Reconnecting mic…" (busy), never a resting pause', () => {
    for (const r of ['ended', 'interrupted', 'asleep', 'no-frames', 'denied'] as PauseReason[]) {
      for (const engine of ['listening', 'speaking', 'waiting', 'transcribing']) {
        expect(barView(engine, healing(r), '')).toEqual({ tone: 'busy', label: 'Reconnecting mic…' })
      }
    }
  })
  it('asks for a tap only when the browser needs a gesture', () => {
    expect(barView('listening', healing('asleep', true), '')).toEqual({ tone: 'paused', label: 'Tap anywhere to resume the mic' })
    expect(barView('speaking', healing('denied', true), '').tone).toBe('paused')
  })
  it('the only real pauses: the record button and the background', () => {
    expect(barView('listening', { live: false, reason: 'recorder' }, '')).toEqual({ tone: 'paused', label: 'Mic paused' })
    expect(barView('speaking', { live: false, reason: 'background' }, '')).toEqual({ tone: 'paused', label: 'Mic paused' })
  })
  it('starting and the engine states over a live mic', () => {
    expect(barView('starting', healing('ended'), '').label).toBe('Starting…')
    expect(barView('speaking', live, '').label).toBe('Reading aloud')
    expect(barView('transcribing', live, '').label).toBe('Got it…')
    expect(barView('sending', live, '').label).toBe('Sending')
    expect(barView('waiting', live, '').label).toBe('Waiting for Neo')
  })
})
