import { describe, expect, it } from 'vitest'
import { ALL_PANES } from './panes'
import { SETTING_ENTRIES, findSettingElement, hitHref, searchSettings } from './settingEntries'

const admin = { isAdmin: true, publisher: true }
const member = { isAdmin: false, publisher: false }

describe('settings search', () => {
  it('every entry points at a real pane', () => {
    const slugs = new Set(ALL_PANES.map(p => p.slug))
    for (const e of SETTING_ENTRIES) expect(slugs.has(e.pane), e.title).toBe(true)
  })

  it('finds autopilot and the rainbow road', () => {
    expect(searchSettings('rainbow', member)[0].title).toBe('Rainbow road')
    const auto = searchSettings('autopilot', member).map(h => h.title)
    expect(auto.slice(0, 2)).toEqual(['Autopilot', 'Full Autopilot'])
    expect(auto).toContain('Rainbow road')
  })

  it('matches keywords, not just titles', () => {
    expect(searchSettings('dark mode', member)[0].title).toBe('Appearance')
    expect(searchSettings('password', member)[0].title).toBe('Vault')
  })

  it('hides admin-only panes from members', () => {
    expect(searchSettings('allowed domains', member)).toEqual([])
    expect(searchSettings('allowed domains', admin)[0].title).toBe('Allowed domains')
  })

  it('finds the auto-ship switches (they live on Build and Threads, not General)', () => {
    const hits = searchSettings('auto-ship', admin)
    expect(hits.map(h => h.pane)).toContain('build')
    expect(searchSettings('autoship', admin).length).toBeGreaterThan(0)
  })

  it('empty query returns nothing', () => {
    expect(searchSettings('   ', admin)).toEqual([])
  })

  it('links to the pane with the label to scroll to', () => {
    const h = searchSettings('notification channels', member)[0]
    expect(hitHref(h)).toBe('/settings/notifications?find=Channels')
  })

  it('locates a setting by its visible label, headings first', () => {
    document.body.innerHTML = `
      <section><h2>Thread cost</h2><span>Show thread cost</span></section>
      <ul><li><span class="x"> Full Autopilot </span></li></ul>`
    expect(findSettingElement(document.body, 'Thread cost')?.tagName).toBe('H2')
    expect(findSettingElement(document.body, 'Full Autopilot')?.tagName).toBe('SPAN')
    expect(findSettingElement(document.body, 'Nope')).toBeNull()
  })
})
