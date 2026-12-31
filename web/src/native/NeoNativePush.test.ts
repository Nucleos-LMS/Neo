import { describe, it, expect, vi } from 'vitest'
import { initNativePush, nativePushEnabled, registerNativePush, type NativePushPlugin } from './NeoNativePush'

function fakePlugin(receive = 'granted', requested = 'granted') {
  const listeners: Record<string, (x: unknown) => void> = {}
  const p = {
    checkPermissions: vi.fn(async () => ({ receive })),
    requestPermissions: vi.fn(async () => ({ receive: requested })),
    register: vi.fn(async () => { listeners.registration?.({ value: 'abc123' }) }),
    addListener: vi.fn(async (ev: string, fn: (x: unknown) => void) => {
      listeners[ev] = fn
      return { remove: async () => {} }
    }),
  }
  return p as unknown as NativePushPlugin & { [k in keyof typeof p]: ReturnType<typeof vi.fn> }
}

describe('NeoNativePush (APNs, gated off)', () => {
  it('is enabled only with the flag AND on the iOS shell', () => {
    expect(nativePushEnabled('1', 'ios')).toBe(true)
    expect(nativePushEnabled(undefined, 'ios')).toBe(false)
    expect(nativePushEnabled('0', 'ios')).toBe(false)
    expect(nativePushEnabled('1', 'web')).toBe(false)
    expect(nativePushEnabled('1', 'android')).toBe(false)
  })

  it('does nothing without the flag, even on iOS with a plugin', async () => {
    const p = fakePlugin()
    expect(await registerNativePush({ flag: undefined, platform: 'ios', plugin: p })).toBe('off')
    expect(p.checkPermissions).not.toHaveBeenCalled()
    expect(p.register).not.toHaveBeenCalled()
  })

  it('the shipped call site is inert in the PWA / test build', async () => {
    expect(await initNativePush()).toBe('off')
  })

  it('registers and hands the token over when enabled', async () => {
    const p = fakePlugin('prompt', 'granted')
    const onToken = vi.fn()
    expect(await registerNativePush({ flag: '1', platform: 'ios', plugin: p, onToken })).toBe('requested')
    expect(p.requestPermissions).toHaveBeenCalledTimes(1)
    expect(onToken).toHaveBeenCalledWith('abc123')
  })

  it('a denied prompt never registers, and errors never throw', async () => {
    const p = fakePlugin('prompt', 'denied')
    expect(await registerNativePush({ flag: '1', platform: 'ios', plugin: p })).toBe('denied')
    expect(p.register).not.toHaveBeenCalled()
    const bad = fakePlugin()
    bad.register.mockRejectedValueOnce(new Error('no aps-environment'))
    const log = vi.fn()
    expect(await registerNativePush({ flag: '1', platform: 'ios', plugin: bad, log })).toBe('error')
    expect(log).toHaveBeenCalledWith('native_push', expect.objectContaining({ op: 'register' }))
  })
})
