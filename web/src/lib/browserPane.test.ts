import { afterEach, describe, expect, it, beforeEach } from 'vitest'
import {
  closeBrowserPane,
  currentThreadNumber,
  getBrowserPane,
  handleMessageLinkClick,
  handlePaneLinkClick,
  paneableHref,
} from './browserPane'
import { setOwnHosts } from './ownOrigins'

function click(over: Partial<React.MouseEvent> = {}) {
  let prevented = false
  const e = {
    button: 0, metaKey: false, ctrlKey: false, shiftKey: false, altKey: false,
    defaultPrevented: false,
    preventDefault: () => { prevented = true },
    ...over,
  } as unknown as React.MouseEvent
  return { e, prevented: () => prevented }
}

describe('browser pane links', () => {
  beforeEach(() => {
    closeBrowserPane()
    window.history.replaceState({}, '', '/app/tasks/3922')
  })

  it('reads the thread number off the path', () => {
    expect(currentThreadNumber('/app/tasks/3922')).toBe(3922)
    expect(currentThreadNumber('/app/tasks')).toBeNull()
    expect(currentThreadNumber('/app/settings')).toBeNull()
  })

  it('only outside http(s) links open in the pane', () => {
    expect(paneableHref('https://login.microsoft.com/device')).toBe('https://login.microsoft.com/device')
    expect(paneableHref('mailto:a@b.c')).toBeNull()
    expect(paneableHref('/api/tasks/1/attachments/x.pdf')).toBeNull()
    expect(paneableHref(`${window.location.origin}/app/tasks/2`)).toBeNull()
    expect(paneableHref(undefined)).toBeNull()
  })

  it('a plain click in a thread opens the pane bound to that thread', () => {
    const c = click()
    handlePaneLinkClick(c.e, 'https://example.com/x')
    expect(c.prevented()).toBe(true)
    expect(getBrowserPane()).toMatchObject({ task: 3922, url: 'https://example.com/x' })
  })

  it('a clicked link ALWAYS asks for a NEW pane tab, never the current one', () => {
    // A clicked link must not replace a signed-in tab.
    const c = click()
    handlePaneLinkClick(c.e, 'https://drive.google.com/file/d/x')
    expect(getBrowserPane()).toMatchObject({ task: 3922, newTab: true })
    // A second link while the pane is open: again a new tab.
    const c2 = click()
    handlePaneLinkClick(c2.e, 'https://example.com/y')
    expect(getBrowserPane()).toMatchObject({ url: 'https://example.com/y', newTab: true })
  })

  it('modifier-click keeps the normal new tab', () => {
    for (const mod of [{ metaKey: true }, { ctrlKey: true }, { shiftKey: true }, { button: 1 }]) {
      const c = click(mod as Partial<React.MouseEvent>)
      handlePaneLinkClick(c.e, 'https://example.com/x')
      expect(c.prevented()).toBe(false)
    }
    expect(getBrowserPane()).toBeNull()
  })

  it('outside a thread links behave normally', () => {
    window.history.replaceState({}, '', '/app/tasks')
    const c = click()
    handlePaneLinkClick(c.e, 'https://example.com/x')
    expect(c.prevented()).toBe(false)
    expect(getBrowserPane()).toBeNull()
  })
})

describe('message links to this app navigate in-app', () => {
  beforeEach(() => {
    closeBrowserPane()
    window.history.replaceState({}, '', '/app/tasks/3936')
    setOwnHosts('https://new.example.org', ['old.example.org'])
  })
  afterEach(() => setOwnHosts('', []))

  it("the instance's legacy host is never sent to the pane", () => {
    expect(paneableHref('https://old.example.org/app/settings/vault/73')).toBeNull()
    expect(paneableHref('https://new.example.org/anything')).toBeNull()
    expect(paneableHref('https://other.example.com/app/x')).toBe('https://other.example.com/app/x')
  })

  it('an own-host /app link navigates to the inner route (prod base /app)', () => {
    const went: string[] = []
    const c = click()
    handleMessageLinkClick(c.e, 'https://old.example.org/app/settings/vault/73?a=1#b', p => went.push(p), '/app')
    expect(c.prevented()).toBe(true)
    expect(went).toEqual(['/settings/vault/73?a=1#b'])
    expect(getBrowserPane()).toBeNull()
  })

  it('an outside link falls through to the pane; modifier-click does nothing', () => {
    const went: string[] = []
    const m = click({ metaKey: true })
    handleMessageLinkClick(m.e, 'https://old.example.org/app/x', p => went.push(p), '/app')
    expect(m.prevented()).toBe(false)
    const c = click()
    handleMessageLinkClick(c.e, 'https://example.com/x', p => went.push(p), '/app')
    expect(c.prevented()).toBe(true)
    expect(went).toEqual([])
    expect(getBrowserPane()).toMatchObject({ task: 3936, url: 'https://example.com/x' })
  })
})
