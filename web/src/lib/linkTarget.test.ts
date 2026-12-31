import { describe, expect, it } from 'vitest'
import { classifyHref, safeViewSrc } from './linkTarget'

const O = 'https://echo.org7.example'
const B = '/app'

describe('classifyHref', () => {
  it('an in-app route (relative, as <Link> renders it) opens as a Neo tab', () => {
    expect(classifyHref('/app/tasks/12', O, B)).toEqual({ kind: 'app', path: '/tasks/12', href: `${O}/app/tasks/12` })
  })
  it('an absolute link to this Neo (how message links arrive) opens as a Neo tab, query kept', () => {
    expect(classifyHref(`${O}/app/apps/acme_tracker?x=1`, O, B)).toMatchObject({ kind: 'app', path: '/apps/acme_tracker?x=1' })
    expect(classifyHref(`${O}/app`, O, B)).toMatchObject({ kind: 'app', path: '/' })
  })
  it('a Neo file opens in the /view route', () => {
    expect(classifyHref('/api/tasks/3702/attachments/a b.png', O, B)).toMatchObject({
      kind: 'file',
      path: '/view?src=' + encodeURIComponent('/api/tasks/3702/attachments/a%20b.png'),
    })
  })
  it('another site, or this origin outside the app, is external', () => {
    expect(classifyHref('https://example.com/x', O, B)).toEqual({ kind: 'external', href: 'https://example.com/x' })
    expect(classifyHref(`${O}/static/site-preview/`, O, B)).toMatchObject({ kind: 'external' })
    expect(classifyHref(`${O}/apple`, O, B)).toMatchObject({ kind: 'external' })
  })
  it('non-web links get no menu at all', () => {
    for (const h of ['mailto:mailbox939@mail.example', 'tel:+1555', 'javascript:alert(1)', '#top', '', null])
      expect(classifyHref(h, O, B)).toBeNull()
  })
  it('works when the app is served at the root', () => {
    expect(classifyHref('/tasks/5', O, '')).toMatchObject({ kind: 'app', path: '/tasks/5' })
  })
})

describe('safeViewSrc', () => {
  it('frames only this origin\'s /api/ files', () => {
    expect(safeViewSrc('/api/tasks/1/attachments/x.pdf')).toBe('/api/tasks/1/attachments/x.pdf')
    for (const s of ['https://evil.com/api/x', '//evil.com/api/x', 'javascript:alert(1)', '/app/tasks/1', '/api/\\evil', null])
      expect(safeViewSrc(s)).toBeNull()
  })
})

describe('classifyHref with the instance own origins', () => {
  const HERE = 'https://new.example.org'
  const OWN = [HERE, 'https://old.example.org']
  it("a link to the instance's own LEGACY host is an app page, not an outside site", () => {
    expect(classifyHref('https://old.example.org/app/settings/vault/73', OWN, B)).toEqual({
      kind: 'app', path: '/settings/vault/73', href: 'https://old.example.org/app/settings/vault/73',
    })
    expect(classifyHref('https://old.example.org/app/tasks/9?x=1#m-4', OWN, B))
      .toMatchObject({ kind: 'app', path: '/tasks/9?x=1#m-4' })
  })
  it('relative hrefs still resolve against the FIRST (current) origin', () => {
    expect(classifyHref('/app/tasks/12', OWN, B)).toMatchObject({ kind: 'app', href: `${HERE}/app/tasks/12` })
  })
  it('a foreign host stays external, and look-alikes are not own', () => {
    expect(classifyHref('https://example.com/app/tasks/1', OWN, B)).toMatchObject({ kind: 'external' })
    expect(classifyHref('https://old.example.org.evil.com/app/x', OWN, B)).toMatchObject({ kind: 'external' })
    expect(classifyHref('http://old.example.org/app/x', OWN, B)).toMatchObject({ kind: 'external' })
  })
  it('/api/ on an own host is a file; outside /app on an own host is external', () => {
    expect(classifyHref('/api/tasks/1/attachments/a.pdf', OWN, B)).toMatchObject({ kind: 'file' })
    expect(classifyHref('https://old.example.org/static/x', OWN, B)).toMatchObject({ kind: 'external' })
  })
  it('a single string origin still works (the old signature)', () => {
    expect(classifyHref('https://old.example.org/app/x', HERE, B)).toMatchObject({ kind: 'external' })
  })
})
