import { describe, expect, it, vi } from 'vitest'
import {
  callbackCode, installNativeSignIn, iosAuthPlugin, nativeAuthProvider, runNativeSignIn,
  type AuthSessionPlugin,
} from './nativeAuth'

const O = 'https://neo.example.test'
const S = `neo-${'0a'.repeat(20)}`
const answer = (code: string, scheme = S, iss = O) => `${scheme}://auth/complete?${new URLSearchParams({ code, iss })}`

describe('nativeAuthProvider: the native path is chosen ONLY on iOS', () => {
  it('picks the provider for same-origin sign-in links on ios', () => {
    expect(nativeAuthProvider('ios', '/auth/google/login', O)).toBe('google')
    expect(nativeAuthProvider('ios', `${O}/auth/microsoft/login?interactive=1`, O)).toBe('microsoft')
  })
  it.each(['web', 'android', 'electron', '', null, undefined])('never on platform %s', (p) => {
    expect(nativeAuthProvider(p as string, '/auth/google/login', O)).toBeNull()
  })
  it('ignores other links, other hosts and other providers', () => {
    expect(nativeAuthProvider('ios', '/login', O)).toBeNull()
    expect(nativeAuthProvider('ios', '/auth/github/start', O)).toBeNull()
    expect(nativeAuthProvider('ios', '/auth/google/connect/x', O)).toBeNull()
    expect(nativeAuthProvider('ios', '/auth/google/callback', O)).toBeNull()
    expect(nativeAuthProvider('ios', 'https://evil.test/auth/google/login', O)).toBeNull()
    expect(nativeAuthProvider('ios', null, O)).toBeNull()
  })
})

describe('callbackCode', () => {
  it('reads the code from this attempt\'s own address and this server only', () => {
    expect(callbackCode(answer('abc.def'), S, O)).toBe('abc.def')
    for (const bad of [answer('x', 'neo'), answer('x', `neo-${'1b'.repeat(20)}`), answer('x', S, 'https://evil.test'),
      `${S}://auth/complete?iss=${O}`, `${S}://auth/complete?code=x`, `${S}://other/complete?code=x&iss=${O}`,
      'https://auth/complete?code=x', 'garbage', null]) expect(callbackCode(bad, S, O)).toBeNull()
  })
})

function deps(plugin: AuthSessionPlugin, beginOk = true, scheme: string | undefined = S) {
  const navigate = vi.fn()
  const fetchFn = vi.fn(async () => ({ ok: beginOk, status: beginOk ? 200 : 500,
    json: async () => ({ nonce: 'N'.repeat(32), callback_scheme: scheme }) })) as unknown as typeof fetch
  return { plugin, origin: O, fetch: fetchFn, navigate }
}

describe('runNativeSignIn', () => {
  it('begins, opens the sheet at native-start, then redeems the code in the WebView', async () => {
    const start = vi.fn(async () => ({ url: answer('C1') }))
    const d = deps({ start })
    expect(await runNativeSignIn('google', d)).toBe('redeemed')
    expect(d.fetch).toHaveBeenCalledWith(`${O}/auth/native/begin`, expect.objectContaining({ method: 'POST',
      headers: expect.objectContaining({ 'X-Neo-App-Return': '1' }) }))
    expect(start).toHaveBeenCalledWith({ url: `${O}/auth/google/native-start?n=${'N'.repeat(32)}`, callbackScheme: S })
    expect(d.navigate).toHaveBeenCalledWith(`${O}/auth/native/redeem?code=C1`)
  })
  it('a user cancel stays put', async () => {
    const d = deps({ start: vi.fn(async () => { throw Object.assign(new Error('x'), { code: 'canceled' }) }) })
    expect(await runNativeSignIn('microsoft', d)).toBe('cancelled')
    expect(d.navigate).not.toHaveBeenCalled()
  })
  it('a failed begin never opens the sheet', async () => {
    const start = vi.fn()
    const d = deps({ start }, false)
    expect(await runNativeSignIn('google', d)).toBe('failed')
    expect(start).not.toHaveBeenCalled()
  })
  it.each(['neo', 'neo-short', 'https', ''])('never waits on an address another app could claim: %s', async (scheme) => {
    const start = vi.fn()
    expect(await runNativeSignIn('google', deps({ start }, true, scheme))).toBe('failed')
    expect(start).not.toHaveBeenCalled()
  })
  it('a callback without a code is a failure, not a redeem', async () => {
    const d = deps({ start: vi.fn(async () => ({ url: `${S}://auth/complete?iss=${O}` })) })
    expect(await runNativeSignIn('google', d)).toBe('failed')
    expect(d.navigate).not.toHaveBeenCalled()
  })
})

function fakeWin(platform: string | null, withPlugin = true) {
  const start = vi.fn(async () => ({ url: answer('C2') }))
  const w = window as unknown as { Capacitor?: unknown }
  w.Capacitor = platform === null ? undefined : {
    getPlatform: () => platform,
    isPluginAvailable: (n: string) => withPlugin && n === 'NeoAuthSession',
    Plugins: withPlugin ? { NeoAuthSession: { start } } : {},
  }
  delete (document.documentElement as HTMLElement).dataset.neoNativeAuth
  return { start }
}

describe('installNativeSignIn', () => {
  it('does nothing on the web, Android or without the plugin', () => {
    for (const [p, plug] of [[null, true], ['web', true], ['android', true], ['ios', false]] as const) {
      fakeWin(p, plug)
      expect(iosAuthPlugin(window)).toBeNull()
      expect(installNativeSignIn(window)).toBe(false)
    }
  })
  it('on iOS, a tap on the Google button opens the native sheet instead of navigating', async () => {
    const { start } = fakeWin('ios')
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue(
      { ok: true, status: 200, json: async () => ({ nonce: 'M'.repeat(32), callback_scheme: S }) } as Response)
    expect(installNativeSignIn(window)).toBe(true)
    const a = document.createElement('a')
    a.href = '/auth/google/login'
    document.body.appendChild(a)
    const ev = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 })
    a.dispatchEvent(ev)
    expect(ev.defaultPrevented).toBe(true)
    await vi.waitFor(() => expect(start).toHaveBeenCalled())
    const firstCall = start.mock.calls[0] as unknown as [{ url: string }]
    expect(String(firstCall[0].url)).toContain('/auth/google/native-start?n=')
    // An ordinary link is left alone.
    const b = document.createElement('a')
    b.href = '/app/tasks'
    document.body.appendChild(b)
    const ev2 = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 })
    b.addEventListener('click', (e) => e.preventDefault())   // keep jsdom from navigating
    b.dispatchEvent(ev2)
    expect(start).toHaveBeenCalledTimes(1)
    fetchSpy.mockRestore()
    a.remove(); b.remove()
  })
})

describe('an app that is signed for an https address', () => {
  const A = 'https://app.example.org/neo-app/return'
  const back = (code: string, at = A, iss = O) => `${at}#${new URLSearchParams({ code, iss })}`
  /** `offers`: what the server says, in turn. */
  function run(plugin: Partial<AuthSessionPlugin>, ...offers: Array<{ status?: number; body: unknown }>) {
    const asked: Array<Record<string, string>> = []
    const f = vi.fn(async (_u: string, o: { headers: Record<string, string> }) => {
      asked.push(o.headers)
      const a = offers[Math.min(asked.length, offers.length) - 1]
      return { ok: (a.status ?? 200) < 300, status: a.status ?? 200, json: async () => a.body }
    })
    const d = { plugin: { returnAddress: async () => ({ url: A }), ...plugin } as AuthSessionPlugin, origin: O,
      fetch: f as unknown as typeof fetch, navigate: vi.fn(), say: vi.fn() }
    return { d, asked }
  }
  const atAddress = { body: { nonce: 'N', callback_url: A } }
  const byScheme = { body: { nonce: 'N', callback_scheme: S } }
  const refused = { status: 409, body: { error: 'app_too_old' } }

  it('says so, waits there, and reads the answer behind #', async () => {
    const start = vi.fn(async () => ({ url: back('C1') }))
    const { d, asked } = run({ start }, atAddress)
    expect(await runNativeSignIn('google', d)).toBe('redeemed')
    expect(asked[0]).toMatchObject({ 'X-Neo-App-Return': '1', 'X-Neo-App-Return-To': A })
    expect(start).toHaveBeenCalledWith({ url: `${O}/auth/google/native-start?n=N`, callbackUrl: A })
    expect(d.navigate).toHaveBeenCalledWith(`${O}/auth/native/redeem?code=C1`)
  })
  it('takes nothing but that address and this server', () => {
    expect(callbackCode(back('c'), A, O)).toBe('c')
    for (const bad of [back('c', A + '/'), back('c', A, 'https://evil.test'), back('c') + `&iss=${O}`, `${A}#code=c`,
      `${A}?code=c&iss=${O}`, `${A}?x=1#code=c&iss=${O}`, back('c', 'https://evil.test/neo-app/return'), answer('c')])
      expect(callbackCode(bad, A, O)).toBeNull()
    expect(callbackCode(back('c'), S, O)).toBeNull()
  })
  it('never waits at an address the app did not give', async () => {
    const start = vi.fn()
    const { d } = run({ start }, { body: { nonce: 'N', callback_url: 'https://evil.test/x' } })
    expect(await runNativeSignIn('google', d)).toBe('failed')
    const none = run({ start, returnAddress: async () => ({}) }, atAddress)
    expect(await runNativeSignIn('google', none.d)).toBe('failed')
    expect(start).not.toHaveBeenCalled()
  })
  it('goes by the scheme when iOS will not wait there', async () => {
    const start = vi.fn().mockRejectedValueOnce({ code: 'return_unavailable' }).mockResolvedValueOnce({ url: answer('C2') })
    const { d, asked } = run({ start }, atAddress, byScheme)
    expect(await runNativeSignIn('google', d)).toBe('redeemed')
    expect(asked[1]).not.toHaveProperty('X-Neo-App-Return-To')
    expect(start.mock.calls[1][0]).toMatchObject({ callbackScheme: S })
  })
  it('a person who closes the sheet is not asked a second time', async () => {
    const start = vi.fn().mockRejectedValue({ code: 'canceled' })
    const { d } = run({ start }, atAddress, byScheme)
    expect(await runNativeSignIn('google', d)).toBe('cancelled')
    expect(start).toHaveBeenCalledTimes(1)
  })
  it('on a strict server says why, before the sheet or after iOS refused', async () => {
    const start = vi.fn().mockRejectedValue({ code: 'return_unavailable' })
    const old = run({ start, returnAddress: undefined }, refused)
    expect(await runNativeSignIn('google', old.d)).toBe('refused')
    expect(start).not.toHaveBeenCalled()
    expect(old.d.say.mock.calls[0][0]).toContain('newest Neo app')
    // Signed for an address, but not one this Neo has: an update would not help.
    const foreign = run({ start }, refused)
    expect(await runNativeSignIn('google', foreign.d)).toBe('refused')
    expect(foreign.d.say.mock.calls[0][0]).toContain('does not accept this copy')
    expect(start).not.toHaveBeenCalled()
    const unready = run({ start }, atAddress, refused)
    expect(await runNativeSignIn('google', unready.d)).toBe('refused')
    expect(unready.d.say.mock.calls[0][0]).toContain('could not confirm')
    expect(unready.d.navigate).not.toHaveBeenCalled()
  })
  it('an app from before this answers "not implemented" and goes by the scheme', async () => {
    const start = vi.fn(async () => ({ url: answer('C3') }))
    const { d, asked } = run({ start, returnAddress: async () => { throw new Error('not implemented') } }, byScheme)
    expect(await runNativeSignIn('google', d)).toBe('redeemed')
    expect(asked[0]).not.toHaveProperty('X-Neo-App-Return-To')
  })
})
