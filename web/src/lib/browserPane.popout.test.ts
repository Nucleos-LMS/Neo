import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  acceptPanePopIn,
  announcePanePopIn,
  closeBrowserPane,
  getBrowserPane,
  onPanePopIn,
  openBrowserPane,
  PANE_CHANNEL,
  paneWindowUrl,
  parsePaneWindow,
  parseSigninStream,
  popOutPane,
} from './browserPane'

// The right pane and the connect card's sign-in
// window are ONE component. These pin the plumbing that moves it between
// the dock and its own window without losing the live tab.

beforeEach(() => {
  closeBrowserPane()
  window.history.replaceState({}, '', '/app/tasks/42')
})
afterEach(() => {
  vi.unstubAllGlobals()
  closeBrowserPane()
})

describe('sign-in stream links', () => {
  it('reads platform, wizard session and device off a connect route', () => {
    expect(parseSigninStream('/browser-session/bill?cs=cs-1&runtime=OwnersMBP&task=4'))
      .toEqual({ platform: 'bill', cs: 'cs-1', runtime: 'OwnersMBP' })
    expect(parseSigninStream('/browser-session/bill')).toEqual({ platform: 'bill', cs: '', runtime: '' })
  })
  it('refuses anything that is not one', () => {
    expect(parseSigninStream('https://evil.example/browser-session/bill')).toBeNull()
    expect(parseSigninStream('/browser-session/web?url=x')).toBeNull()
    expect(parseSigninStream('/app/tasks/4')).toBeNull()
    expect(parseSigninStream('/browser-session/bi ll')).toBeNull()
  })
})

describe('the pop-out window URL', () => {
  it('a connect session carries task, platform, device and wizard session, no url', () => {
    const u = new URL(paneWindowUrl({ task: 42, platform: 'bill', runtime: 'OwnersMBP', cs: 'cs-1' }, 'https://app.bill.com/'), 'http://x')
    expect(u.pathname).toBe('/browser')
    expect(Object.fromEntries(u.searchParams)).toEqual({ task: '42', platform: 'bill', runtime: 'OwnersMBP', cs: 'cs-1' })
  })
  it('a web pane carries the page it is ON, and auto is left out', () => {
    const u = new URL(paneWindowUrl({ task: 42, url: 'https://a.example/', runtime: 'auto' }, 'https://a.example/now'), 'http://x')
    expect(Object.fromEntries(u.searchParams)).toEqual({ task: '42', platform: 'web', url: 'https://a.example/now' })
  })
  it('round-trips through the window route', () => {
    const href = paneWindowUrl({ task: 42, platform: 'bill', runtime: 'OwnersMBP', cs: 'cs-1' })
    expect(parsePaneWindow(new URL(href, 'http://x').search)).toEqual(
      { task: 42, platform: 'bill', url: '', runtime: 'OwnersMBP', cs: 'cs-1' })
  })
  it('a connect window with no thread is fine; a web window needs both', () => {
    expect(parsePaneWindow('?platform=bill')).toMatchObject({ task: 0, platform: 'bill', runtime: 'auto' })
    expect(parsePaneWindow('?platform=web&url=https://a.example/')).toBeNull()
    expect(parsePaneWindow('?task=4&platform=web')).toBeNull()
    expect(parsePaneWindow('?task=4&platform=../x')).toBeNull()
    expect(parsePaneWindow('?task=4&platform=web&url=https://a.example/')).toMatchObject({ task: 4, url: 'https://a.example/' })
  })
})

describe('pop out', () => {
  it('opens the window on the live page and closes the docked pane', () => {
    const open = vi.fn(() => ({ focus() {} }))
    vi.stubGlobal('open', open)
    openBrowserPane(42, '', { platform: 'bill', runtime: 'OwnersMBP', cs: 'cs-1' })
    expect(popOutPane('https://app.bill.com/')).toBeTruthy()
    expect(open).toHaveBeenCalledTimes(1)
    const [href, name] = open.mock.calls[0] as unknown as [string, string]
    expect(href).toBe('/browser?task=42&platform=bill&runtime=OwnersMBP&cs=cs-1')
    expect(name).toBe('neo-browser-42-bill')
    expect(getBrowserPane()).toBeNull()
  })
  it('a blocked popup leaves the pane where it is', () => {
    vi.stubGlobal('open', vi.fn(() => null))
    openBrowserPane(42, 'https://a.example/')
    expect(popOutPane('https://a.example/')).toBeNull()
    expect(getBrowserPane()).toMatchObject({ task: 42, url: 'https://a.example/' })
  })
})

describe('dock back (pop-in)', () => {
  it('the thread window reopens the SAME session with takeover', () => {
    expect(acceptPanePopIn({ type: 'pane-pop-in', task: 42, platform: 'bill', cs: 'cs-1', runtime: 'OwnersMBP' })).toBe(true)
    expect(getBrowserPane()).toMatchObject({ task: 42, platform: 'bill', cs: 'cs-1', runtime: 'OwnersMBP', takeover: true })
  })
  it('a web pane comes back on its page', () => {
    expect(acceptPanePopIn({ type: 'pane-pop-in', task: 42, platform: 'web', url: 'https://a.example/x' })).toBe(true)
    expect(getBrowserPane()).toMatchObject({ task: 42, url: 'https://a.example/x', takeover: true })
  })
  it('only the window showing that thread takes it', () => {
    expect(acceptPanePopIn({ type: 'pane-pop-in', task: 43, platform: 'bill' })).toBe(false)
    expect(acceptPanePopIn({ type: 'pane-pop-in', task: 42, platform: 'bill' }, null)).toBe(false)
    expect(getBrowserPane()).toBeNull()
  })
  it('junk is ignored', () => {
    expect(acceptPanePopIn({ type: 'other', task: 42, platform: 'bill' })).toBe(false)
    expect(acceptPanePopIn({ type: 'pane-pop-in', task: 42, platform: 'web' })).toBe(false)
    expect(acceptPanePopIn({ type: 'pane-pop-in', task: 42, platform: '../x' })).toBe(false)
    expect(acceptPanePopIn(null)).toBe(false)
    expect(getBrowserPane()).toBeNull()
  })
})

class FakeChannel {
  static all: FakeChannel[] = []
  static posted: unknown[] = []
  onmessage: ((e: { data: unknown }) => void) | null = null
  closed = false
  name: string
  constructor(name: string) {
    this.name = name
    FakeChannel.all.push(this)
  }
  postMessage(m: unknown) {
    FakeChannel.posted.push(m)
    for (const c of FakeChannel.all) if (c !== this && !c.closed && c.name === this.name) c.onmessage?.({ data: m })
  }
  close() {
    this.closed = true
  }
}

describe('the channel between the window and the thread', () => {
  beforeEach(() => {
    FakeChannel.all = []
    FakeChannel.posted = []
  })
  it('a Dock to side from the window opens the pane in the thread window', () => {
    vi.stubGlobal('BroadcastChannel', FakeChannel)
    const off = onPanePopIn()
    announcePanePopIn({ task: 42, platform: 'bill', cs: 'cs-1', runtime: 'OwnersMBP' })
    expect(FakeChannel.posted).toEqual([{ type: 'pane-pop-in', task: 42, platform: 'bill', cs: 'cs-1', runtime: 'OwnersMBP' }])
    expect(FakeChannel.all[0].name).toBe(PANE_CHANNEL)
    expect(getBrowserPane()).toMatchObject({ platform: 'bill', takeover: true })
    off()
    expect(FakeChannel.all[0].closed).toBe(true)
  })
  it('with a channel, the opener copy does not open it twice', () => {
    vi.stubGlobal('BroadcastChannel', FakeChannel)
    const off = onPanePopIn()
    window.dispatchEvent(new MessageEvent('message', {
      data: { type: 'pane-pop-in', task: 42, platform: 'bill' }, origin: window.location.origin }))
    expect(getBrowserPane()).toBeNull()
    off()
  })
  it('without a channel, the opener postMessage is the path (same origin only)', () => {
    vi.stubGlobal('BroadcastChannel', undefined)
    const off = onPanePopIn()
    window.dispatchEvent(new MessageEvent('message', {
      data: { type: 'pane-pop-in', task: 42, platform: 'bill' }, origin: 'https://evil.example' }))
    expect(getBrowserPane()).toBeNull()
    window.dispatchEvent(new MessageEvent('message', {
      data: { type: 'pane-pop-in', task: 42, platform: 'bill' }, origin: window.location.origin }))
    expect(getBrowserPane()).toMatchObject({ platform: 'bill', takeover: true })
    off()
  })
})
