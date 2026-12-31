import { describe, expect, it } from 'vitest'
import { stickyChord, toVmPoint, vmKey, vmTabLabel, wheelSteps } from './homeVm'

const K = (key: string, m: Partial<{ ctrlKey: boolean; metaKey: boolean; altKey: boolean; shiftKey: boolean }> = {}) => ({
  key, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, ...m,
})

describe('home VM pane helpers', () => {
  it('maps a point on the drawn frame onto the VM screen', () => {
    const rect = { left: 100, top: 50, width: 720, height: 450 }
    expect(toVmPoint(100, 50, rect, [1440, 900])).toEqual({ x: 0, y: 0 })
    expect(toVmPoint(460, 275, rect, [1440, 900])).toEqual({ x: 720, y: 450 })
    // Off the edge clamps to the last pixel, never outside the screen.
    expect(toVmPoint(9999, 9999, rect, [1440, 900])).toEqual({ x: 1439, y: 899 })
  })

  it('sends special keys and chords as keys, plain text as nothing', () => {
    expect(vmKey(K('Enter'))).toEqual({ kind: 'key', key: 'Enter', mods: [] })
    expect(vmKey(K('Tab', { shiftKey: true }))).toEqual({ kind: 'key', key: 'Tab', mods: ['shift'] })
    expect(vmKey(K('L', { metaKey: true }))).toEqual({ kind: 'key', key: 'l', mods: ['meta'] })
    expect(vmKey(K('v', { ctrlKey: true }))).toEqual({ kind: 'paste' })
    expect(vmKey(K('a'))).toBeNull()
    expect(vmKey(K('A', { shiftKey: true }))).toBeNull()
  })

  it('turns wheel pixels into bounded scroll clicks', () => {
    expect(wheelSteps(2)).toBeNull()
    expect(wheelSteps(100)).toEqual({ direction: 'down', amount: 2 })
    expect(wheelSteps(-30)).toEqual({ direction: 'up', amount: 1 })
    expect(wheelSteps(99999)).toEqual({ direction: 'down', amount: 10 })
  })

  it('labels the tab, naming the Mac only when there are several', () => {
    const vm = { device_id: 'd', label: 'Owners-MacBook-Air.local · owner', screen: [1440, 900] as [number, number] }
    expect(vmTabLabel(vm, false)).toBe('Home VM')
    expect(vmTabLabel(vm, true)).toMatch(/^Home VM · /)
  })

  it('wider keys: F-keys, Insert, punctuation chords; copy, cut and paste', () => {
    expect(vmKey(K('F12'))).toEqual({ kind: 'key', key: 'F12', mods: [] })
    expect(vmKey(K('Insert', { shiftKey: true }))).toEqual({ kind: 'key', key: 'Insert', mods: ['shift'] })
    expect(vmKey(K('/', { ctrlKey: true }))).toEqual({ kind: 'key', key: '/', mods: ['ctrl'] })
    expect(vmKey(K('T', { ctrlKey: true, shiftKey: true }))).toEqual({ kind: 'key', key: 't', mods: ['ctrl', 'shift'] })
    expect(vmKey(K('c', { metaKey: true }))).toEqual({ kind: 'copy', cut: false })
    expect(vmKey(K('x', { ctrlKey: true }))).toEqual({ kind: 'copy', cut: true })
    expect(vmKey(K('C', { ctrlKey: true, shiftKey: true }))).toEqual({ kind: 'key', key: 'c', mods: ['ctrl', 'shift'] })
    expect(vmKey(K('é', { ctrlKey: true }))).toBeNull()
    expect(vmKey(K('/'))).toBeNull()
  })

  it('a sticky modifier turns one character into a chord the server takes', () => {
    expect(stickyChord('l', ['ctrl'])).toEqual({ key: 'l', mods: ['ctrl'] })
    expect(stickyChord('T', ['ctrl'])).toEqual({ key: 't', mods: ['ctrl', 'shift'] })
    expect(stickyChord('/', ['alt'])).toEqual({ key: '/', mods: ['alt'] })
    expect(stickyChord('é', ['ctrl'])).toBeNull()
    expect(stickyChord('l', [])).toBeNull()
  })
})
