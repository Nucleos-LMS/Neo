import { afterEach, describe, expect, it } from 'vitest'
import {
  bestSignIn,
  canSignIn,
  entryInFamily,
  entrySites,
  isTotpOnly,
  lastUsed,
  otpSource,
  plausibleUsername,
  rankEntries,
  rememberLastUsed,
  signInBarVisible,
  siteFamily,
  siteOf,
  siteToOffer,
} from './PaneVault'
import type { VaultEntry } from '../../lib/api'

const e = (
  id: string,
  label: string,
  url: string,
  extra: Partial<VaultEntry> & { kind?: string } = {},
): VaultEntry =>
  ({ id, label, url, kind: 'login', username: `${id}@x.com`, has_password: true, ...extra } as unknown as VaultEntry)

afterEach(() => localStorage.clear())

describe('site + family', () => {
  it('reduces a URL to its registrable site', () => {
    expect(siteOf('https://login.microsoftonline.com/common/oauth2')).toBe('microsoftonline.com')
    expect(siteOf('admin.microsoft.com')).toBe('microsoft.com')
    expect(siteOf('')).toBe('')
  })
  it('treats every Microsoft sign-in host as one family', () => {
    for (const h of [
      'https://login.microsoftonline.com/x', 'https://admin.microsoft.com', 'https://m365.cloud.microsoft',
      'https://www.office.com', 'https://outlook.office365.com', 'https://www.microsoft365.com',
      'https://login.live.com', 'https://portal.azure.com', 'https://x.windowsazure.com',
    ]) expect(siteFamily(h), h).toBe('microsoft')
    expect(siteFamily('https://github.com/login')).toBe('github.com')
    expect(siteFamily('')).toBe('')
  })
})

describe('ranking', () => {
  it('puts same-family logins first and drops cards', () => {
    const rows = rankEntries(
      [e('1', 'Alpha', 'https://example.com'), e('2', 'Zed', 'https://admin.microsoft.com'),
       e('3', 'Card', '', { kind: 'card' } as never)],
      'https://login.microsoftonline.com/x', '')
    expect(rows.map(r => r.id)).toEqual(['2', '1'])
  })
  it('ranks the last-used entry above other same-family entries', () => {
    const all = [e('a', 'Alpha', 'https://portal.azure.com'), e('b', 'Beta', 'https://admin.microsoft.com')]
    expect(rankEntries(all, 'https://login.microsoftonline.com', '').map(r => r.id)).toEqual(['a', 'b'])
    expect(rankEntries(all, 'https://login.microsoftonline.com', '', 'b').map(r => r.id)).toEqual(['b', 'a'])
  })
  it('remembers the last-used entry per family', () => {
    rememberLastUsed('microsoft', 'b')
    expect(lastUsed('microsoft')).toBe('b')
    expect(lastUsed('github.com')).toBe('')
  })
  it('filters by search text', () => {
    const rows = rankEntries([e('1', 'Sample M365 admin', 'https://admin.microsoft.com'),
      e('2', 'Other', 'https://x.com')], '', 'm365')
    expect(rows.map(r => r.id)).toEqual(['1'])
  })
})

describe('authenticator-only rows', () => {
  it('a label typed into the username box is not a username', () => {
    expect(plausibleUsername('avery@org7.example')).toBe(true)
    expect(plausibleUsername('tuser')).toBe(true)
    expect(plausibleUsername('DOMAIN\\owner')).toBe(true)
    expect(plausibleUsername('Sample M365 admin')).toBe(false)
    expect(plausibleUsername('')).toBe(false)
    // No @ and not a short id: a pasted note, not a login.
    expect(plausibleUsername('a'.repeat(80))).toBe(false)
    expect(plausibleUsername('see:vault/notes#2')).toBe(false)
  })
  it('offers an implausible-username TOTP entry as Code only', () => {
    const t = e('t', 'MS authenticator', 'https://login.microsoftonline.com',
      { username: 'Sample M365 admin', has_totp: true })
    expect(isTotpOnly(t)).toBe(true)
    expect(canSignIn(t)).toBe(false)
    const full = e('f', 'Full', 'https://login.microsoftonline.com', { has_totp: true })
    expect(isTotpOnly(full)).toBe(false)
    expect(canSignIn(full)).toBe(true)
    // An implausible username without an authenticator is not "TOTP-only":
    // it just can't one-tap.
    const bad = e('b', 'Bad', 'https://x.com', { username: 'two words' })
    expect(isTotpOnly(bad)).toBe(false)
    expect(canSignIn(bad)).toBe(false)
  })
})

describe('one-tap bar', () => {
  const ms = 'https://login.microsoftonline.com/common'
  const totp = e('t', 'Codes', 'https://login.microsoftonline.com', { username: 'Demo admin', has_totp: true })
  const a = e('a', 'Alpha', 'https://portal.azure.com')
  const b = e('b', 'Beta', 'https://admin.microsoft.com')
  const gh = e('g', 'GitHub', 'https://github.com')

  it('offers a same-family login, last-used first, never another site', () => {
    expect(bestSignIn([gh, totp, b, a], ms)?.id).toBe('a')
    expect(bestSignIn([gh, totp, b, a], ms, 'b')?.id).toBe('b')
    expect(bestSignIn([gh, totp], ms)).toBeNull()
    expect(bestSignIn([a], '')).toBeNull()
  })
  it('shows only with a login field, a match, and no sign-in running', () => {
    const field = { user: true, pass: false, otp: false, chooser: false }
    expect(signInBarVisible(field, a, false)).toBe(true)
    expect(signInBarVisible({ ...field, user: false, pass: true }, a, false)).toBe(true)
    expect(signInBarVisible({ ...field, user: false, otp: true }, a, false)).toBe(false)
    expect(signInBarVisible(null, a, false)).toBe(false)
    expect(signInBarVisible(field, null, false)).toBe(false)
    expect(signInBarVisible(field, a, true)).toBe(false)
  })
  it('takes the code from the same entry, else the only same-family authenticator', () => {
    const withCode = e('w', 'W', 'https://admin.microsoft.com', { has_totp: true })
    expect(otpSource(withCode, [withCode, totp], ms)).toEqual({ entry: withCode })
    expect(otpSource(a, [a, totp, gh], ms)).toEqual({ entry: totp })
    const totp2 = { ...totp, id: 't2' } as VaultEntry
    expect(otpSource(a, [a, totp, totp2], ms)).toEqual({ choices: [totp, totp2] })
    expect(otpSource(a, [a, gh], ms)).toBeNull()
  })
})

describe('one login, many sites', () => {
  const gh = e('gh', 'GitHub', 'https://github.com', { urls: ['https://git.acme-corp.com'], has_totp: true } as Partial<VaultEntry>)
  const GHE = 'https://git.acme-corp.com/login'

  it('an entry belongs to its own site AND every site added since', () => {
    expect(entrySites(gh)).toEqual(['https://github.com', 'https://git.acme-corp.com'])
    expect(entrySites(e('x', 'X', ''))).toEqual([])
    expect(entryInFamily(gh, siteFamily(GHE))).toBe(true)
    expect(entryInFamily(gh, siteFamily('https://github.com/x'))).toBe(true)
    expect(entryInFamily(gh, siteFamily('https://gitlab.com'))).toBe(false)
    expect(entryInFamily(gh, '')).toBe(false)
  })

  it('an added site ranks it first, finds it by search, and offers it one-tap', () => {
    const other = e('aa', 'Aardvark', 'https://aardvark.com')
    expect(rankEntries([other, gh], GHE, '')[0].id).toBe('gh')
    expect(rankEntries([other, gh], 'https://x.com', 'acme-corp').map(x => x.id)).toEqual(['gh'])
    expect(bestSignIn([other, gh], GHE)?.id).toBe('gh')
    expect(otpSource(null, [other, gh], GHE)).toEqual({ entry: gh })
  })

  it('offers to remember a site only when the picked login is not already for it', () => {
    const plain = e('gh', 'GitHub', 'https://github.com')
    expect(siteToOffer(plain, GHE + '?token=SECRET#x')).toEqual({
      host: 'git.acme-corp.com', origin: 'https://git.acme-corp.com' })
    expect(siteToOffer(plain, 'http://intranet.local:8080/a')).toEqual({
      host: 'intranet.local:8080', origin: 'http://intranet.local:8080' })
    expect(siteToOffer(gh, GHE)).toBeNull()                       // already added
    expect(siteToOffer(plain, 'https://gist.github.com/x')).toBeNull() // same family
    expect(siteToOffer(plain, 'about:blank')).toBeNull()
    expect(siteToOffer(plain, 'ftp://files.acme-corp.com/x')).toBeNull()   // web pages only
    expect(siteToOffer(plain, 'not a url')).toBeNull()
    expect(siteToOffer(e('n', 'Note', '', { kind: 'note' }), GHE)).toBeNull()
  })
})
