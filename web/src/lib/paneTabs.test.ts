import { describe, expect, it } from 'vitest'
import { cachedFrame, forgetFrame, parseTabs, rememberFrame, showStrip, tabLabel, tabsForDevice } from './paneTabs'

describe('paneTabs', () => {
  it('parses the server tabs message and drops junk', () => {
    const tabs = parseTabs({
      t: 'tabs',
      tabs: [
        { id: 'A1', url: 'https://microsoft.com/devicelogin', title: 'Device login', active: true, shown: true },
        { id: '', url: 'x' },
        null,
        { id: 'B2', url: 'https://portal.azure.com/' },
      ],
    })
    expect(tabs.map(t => t.id)).toEqual(['A1', 'B2'])
    expect(tabs[0].active).toBe(true)
    expect(tabs[1].active).toBe(false)
  })

  it('shows the strip only for more than one tab', () => {
    expect(showStrip([])).toBe(false)
    expect(showStrip(parseTabs({ tabs: [{ id: 'A' }] }))).toBe(false)
    expect(showStrip(parseTabs({ tabs: [{ id: 'A' }, { id: 'B' }] }))).toBe(true)
  })

  it('labels a tab by title, then host, then New tab', () => {
    expect(tabLabel({ title: 'Sign in', url: 'https://login.microsoftonline.com/x' })).toBe('Sign in')
    expect(tabLabel({ title: '', url: 'https://www.portal.azure.com/a' })).toBe('portal.azure.com')
    expect(tabLabel({ title: '', url: 'about:blank' })).toBe('New tab')
    expect(tabLabel({ title: 'x'.repeat(40), url: '' }).length).toBe(28)
  })

  it('keeps the last frame per task + platform for an instant 2nd open', () => {
    expect(cachedFrame(77, 'web')).toBe('')
    rememberFrame(77, 'web', 'data:image/jpeg;base64,AAA')
    rememberFrame(77, 'linkedin', 'data:image/jpeg;base64,BBB')
    expect(cachedFrame(77, 'web')).toBe('data:image/jpeg;base64,AAA')
    expect(cachedFrame(77, 'linkedin')).toBe('data:image/jpeg;base64,BBB')
    expect(cachedFrame(78, 'web')).toBe('')
    rememberFrame(0, 'web', 'data:x') // no task: never cached
    expect(cachedFrame(0, 'web')).toBe('')
    forgetFrame(77, 'web')
    expect(cachedFrame(77, 'web')).toBe('')
  })

  it('caps the frame cache', () => {
    for (let i = 1; i <= 40; i++) rememberFrame(1000 + i, 'web', `f${i}`)
    expect(cachedFrame(1001, 'web')).toBe('')
    expect(cachedFrame(1040, 'web')).toBe('f40')
  })

  it('keeps one last frame PER DEVICE', () => {
    rememberFrame(3695, 'web', 'data:mini', 'Mac mini')
    rememberFrame(3695, 'web', 'data:air', 'MacBook Air')
    expect(cachedFrame(3695, 'web', 'Mac mini')).toBe('data:mini')
    expect(cachedFrame(3695, 'web', 'MacBook Air')).toBe('data:air')
    forgetFrame(3695, 'web', 'Mac mini')
    expect(cachedFrame(3695, 'web', 'Mac mini')).toBe('')
    expect(cachedFrame(3695, 'web', 'MacBook Air')).toBe('data:air')
    forgetFrame(3695, 'web')
    expect(cachedFrame(3695, 'web', 'MacBook Air')).toBe('')
  })

  it('shows only the selected device\'s tabs in the strip', () => {
    const m = {
      t: 'tabs', dev: 'desktop:air-1',
      tabs: [
        { id: 'A1', url: 'https://a/', dev: 'desktop:air-1' },
        { id: 'M1', url: 'https://m/', dev: 'desktop:mini-1' },
        { id: 'S1', url: 'https://s/', dev: 'server' },
      ],
    }
    expect(tabsForDevice(m, 'desktop:air-1').map(t => t.id)).toEqual(['A1'])
    expect(tabsForDevice(m, 'desktop:mini-1').map(t => t.id)).toEqual(['M1'])
    expect(tabsForDevice(m, '').map(t => t.id)).toEqual(['A1', 'M1', 'S1'])
  })
})
