import { afterEach, describe, expect, it, vi } from 'vitest'
import { callbackReturn, installNativeSignIn, nativeConnectUrl, runNativeConnect } from './nativeAuth'

const O = 'https://neo.example.test'
const S = `neo-${'0a'.repeat(20)}`
const BACK = '/auth/acme/callback?code=C&state=S'
const answer = (path = BACK, iss = O, scheme = S) =>
  `${scheme}://auth/complete?${new URLSearchParams({ return: path, iss })}`
const page = (ok: boolean) => `<main data-finish-root data-ok="${ok ? 1 : 0}" data-slug="acme">
  <h1 class="finish-heading">Heading</h1><div class="finish-body"><p>Body</p></div></main>`
const reply = (body: string, type: string, ok = true) =>
  ({ ok, headers: new Headers({ 'content-type': type }), text: async () => body, json: async () => JSON.parse(body) })

function deps(over: { sheet?: () => Promise<{ url: string }>; start?: unknown; ok?: boolean } = {}) {
  const f = vi.fn(async (u: string) => u.includes('/callback') ? reply(page(over.ok ?? true), 'text/html')
    : over.start ?? reply(JSON.stringify({ url: 'https://acme.example.com/authorize?state=S', callback_scheme: S }), 'application/json'))
  const start = vi.fn(over.sheet ?? (async () => ({ url: answer() })))
  return { plugin: { start }, origin: O, fetch: f as unknown as typeof fetch, navigate: vi.fn(), f }
}

describe('which links go through the sheet', () => {
  it('any service, only on iOS, only this server', () => {
    expect(nativeConnectUrl('ios', '/auth/acme/start', O)).toBe(`${O}/auth/acme/start`)
    expect(nativeConnectUrl('ios', '/auth/google/connect/x?login_hint=a', O)).toBe(`${O}/auth/google/connect/x?login_hint=a`)
    for (const p of ['web', 'electron', 'android', null]) expect(nativeConnectUrl(p, '/auth/acme/start', O)).toBeNull()
    for (const h of ['https://evil.test/auth/acme/start', '/auth/google/login', '/browser-session/x', '/app/'])
      expect(nativeConnectUrl('ios', h, O)).toBeNull()
  })
  it('the answer must name this server and a callback on it', () => {
    expect(callbackReturn(answer(), S, O)).toBe(O + BACK)
    for (const bad of [answer(BACK, 'https://evil.test'), answer('https://evil.test/auth/a/callback'),
      answer('//evil.test/auth/a/callback'), answer('/logout'), answer(BACK, O, 'neo'), `${S}://auth/complete?code=C&iss=${O}`, 'https://x/', null])
      expect(callbackReturn(bad, S, O)).toBeNull()
  })
})

describe('runNativeConnect', () => {
  it('starts here, shows the service in the sheet, finishes here', async () => {
    const d = deps()
    expect(await runNativeConnect(`${O}/auth/acme/start`, d)).toEqual(
      { status: 'done', ok: true, slug: 'acme', message: 'Heading\nBody' })
    expect(d.f.mock.calls[0]).toEqual([`${O}/auth/acme/start`,
      expect.objectContaining({ credentials: 'same-origin', headers: expect.objectContaining({ 'X-Neo-App-Return': '1' }) })])
    expect(d.plugin.start).toHaveBeenCalledWith(
      { url: 'https://acme.example.com/authorize?state=S', callbackScheme: S })
    expect(d.f.mock.calls[1][0]).toBe(O + BACK)
  })
  it('shows the page when Neo refuses or needs setup', async () => {
    const a = deps({ start: reply('<p>Only an administrator</p>', 'text/html', false) })
    expect((await runNativeConnect(`${O}/auth/acme/start`, a)).status).toBe('left')
    expect(a.navigate).toHaveBeenCalledWith(`${O}/auth/acme/start`)
    const b = deps({ start: reply('{"url":"/app/integrations?setup=acme"}', 'application/json') })
    expect((await runNativeConnect(`${O}/auth/acme/start`, b)).status).toBe('left')
    expect(b.navigate).toHaveBeenCalledWith(`${O}/app/integrations?setup=acme`)
    expect(b.plugin.start).not.toHaveBeenCalled()
  })
  it('never waits on an address another app could claim', async () => {
    const d = deps({ start: reply('{"url":"https://acme.example.com/authorize?state=S"}', 'application/json') })
    expect((await runNativeConnect(`${O}/auth/acme/start`, d)).status).toBe('failed')
    expect(d.plugin.start).not.toHaveBeenCalled()
  })
  it('a closed sheet and a wrong answer never count as connected', async () => {
    const c = deps({ sheet: async () => { throw Object.assign(new Error('x'), { code: 'canceled' }) } })
    expect((await runNativeConnect(`${O}/auth/acme/start`, c)).status).toBe('cancelled')
    const w = deps({ sheet: async () => ({ url: answer(BACK, 'https://evil.test') }) })
    expect((await runNativeConnect(`${O}/auth/acme/start`, w)).status).toBe('failed')
    expect(w.f).toHaveBeenCalledTimes(1)
  })
})

describe('in the app', () => {
  const realOpen = window.open
  afterEach(() => { window.open = realOpen; vi.restoreAllMocks(); vi.unstubAllGlobals() })
  it('a connect screen that opens a window gets the sheet, its result and its close', async () => {
    const here = window.location.origin
    const start = vi.fn(async () => ({ url: answer(BACK, here) }))
    ;(window as unknown as { Capacitor: unknown }).Capacitor = {
      getPlatform: () => 'ios', isPluginAvailable: () => true, Plugins: { NeoAuthSession: { start } },
    }
    delete document.documentElement.dataset.neoNativeAuth
    vi.stubGlobal('fetch', deps().fetch)
    const said = vi.fn()
    window.addEventListener('message', (e) => said(e.data))
    expect(installNativeSignIn(window)).toBe(true)
    const w = window.open('/auth/acme/start', 'echo-connect') as Window
    expect(w.closed).toBe(false)
    await vi.waitFor(() => expect(said).toHaveBeenCalledWith({ type: 'echo-connect-done', slug: 'acme', ok: true }))
    expect(w.closed).toBe(true)
  })
})

describe('connecting in an app that is signed for an https address', () => {
  const A = 'https://app.example.org/neo-app/return'
  const START = `${O}/auth/acme/start`
  const offer = (o: object) => reply(JSON.stringify({ url: 'https://acme.example.com/authorize?state=S', ...o }), 'application/json')
  const signed = (d: ReturnType<typeof deps>) => ({ ...d, say: vi.fn(), plugin: { ...d.plugin, returnAddress: async () => ({ url: A }) } })
  it('waits there and finishes here', async () => {
    const d = signed(deps({ start: offer({ callback_url: A }),
      sheet: async () => ({ url: `${A}#${new URLSearchParams({ return: BACK, iss: O })}` }) }))
    expect((await runNativeConnect(START, d)).status).toBe('done')
    expect(d.f.mock.calls[0]).toEqual([START, expect.objectContaining({ headers: expect.objectContaining({ 'X-Neo-App-Return-To': A }) })])
    expect(d.plugin.start).toHaveBeenCalledWith({ url: 'https://acme.example.com/authorize?state=S', callbackUrl: A })
  })
  it('says why when this Neo refuses the app, and leaves the page alone', async () => {
    const d = signed(deps({ start: { ...reply('{"error":"app_too_old"}', 'application/json', false), status: 409 } }))
    expect((await runNativeConnect(START, d)).status).toBe('cancelled')
    expect(d.say).toHaveBeenCalledTimes(1)
    expect(d.say.mock.calls[0][0]).toContain('does not accept this copy')
    expect(d.navigate).not.toHaveBeenCalled()
    const old = { ...d, say: vi.fn(), plugin: { start: d.plugin.start } }
    expect((await runNativeConnect(START, old)).status).toBe('cancelled')
    expect(old.say.mock.calls[0][0]).toContain('newest Neo app')
    for (const said of [d.say, old.say]) {
      expect(said.mock.calls[0][0]).toContain('in a browser')
      expect(said.mock.calls[0][0]).not.toContain('sign in')
    }
  })
  it('tries the scheme once when iOS will not wait there', async () => {
    const d = signed(deps({ start: offer({ callback_url: A }), sheet: async () => { throw { code: 'return_unavailable' } } }))
    expect((await runNativeConnect(START, d)).status).toBe('failed')   // this server offers no scheme
    expect(d.f).toHaveBeenCalledTimes(2)
    expect(d.f.mock.calls[1]).toEqual([START, expect.objectContaining({ headers: expect.not.objectContaining({ 'X-Neo-App-Return-To': A }) })])
  })
})
