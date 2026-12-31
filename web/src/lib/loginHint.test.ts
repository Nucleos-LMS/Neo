import { describe, it, expect, beforeEach } from 'vitest'
import { rememberLogin, forgetLogin, signedOutTarget, signedOutRedirect, returnPath } from './loginHint'

describe('loginHint (stay signed in when iOS drops every cookie)', () => {
  beforeEach(() => { localStorage.clear() })

  it('sends a plain /login when nothing is remembered', () => {
    expect(signedOutTarget(1000)).toBe('/login')
  })

  it('remembers a Microsoft account and sends it as login_hint', () => {
    rememberLogin('microsoft', 'Someone@Example.com')
    expect(signedOutTarget(1000)).toBe('/login?login_hint=someone%40example.com')
  })

  it('ignores non-Microsoft sign-ins', () => {
    rememberLogin('google', 'a@b.com')
    expect(signedOutTarget(1000)).toBe('/login')
  })

  it('does not bounce through Microsoft twice inside two minutes', () => {
    rememberLogin('microsoft', 'a@b.com')
    expect(signedOutTarget(1000)).toContain('login_hint=')
    expect(signedOutTarget(1000 + 30_000)).toBe('/login?manual=1')
    expect(signedOutTarget(1000 + 3 * 60_000)).toContain('login_hint=')
  })

  it('forgets on sign out', () => {
    rememberLogin('microsoft', 'a@b.com')
    forgetLogin()
    expect(signedOutTarget(1000)).toBe('/login')
  })
})

describe('signed-out deep link survives sign-in (?next=)', () => {
  beforeEach(() => { localStorage.clear() })
  const APP = '/app/apps/sample_app#/issues'
  const loc = (u: string) => {
    const x = new URL(u, 'https://echo.example.com')
    return { pathname: x.pathname, search: x.search, hash: x.hash }
  }

  it('carries path + hash as next on a plain /login', () => {
    expect(signedOutTarget(1000, returnPath(loc(APP))))
      .toBe('/login?next=' + encodeURIComponent(APP))
  })

  it('carries next alongside the Microsoft hint and the manual fallback', () => {
    rememberLogin('microsoft', 'a@b.com')
    const first = signedOutTarget(1000, APP)
    expect(first).toBe('/login?login_hint=a%40b.com&next=' + encodeURIComponent(APP))
    expect(signedOutTarget(2000, APP)).toBe('/login?manual=1&next=' + encodeURIComponent(APP))
  })

  it('keeps the query string', () => {
    expect(returnPath(loc('/app/tasks/7?tab=files#x'))).toBe('/app/tasks/7?tab=files#x')
  })

  it('adds nothing for home or the sign-in pages', () => {
    for (const u of ['/', '/app', '/app/', '/login', '/login?manual=1', '/auth/microsoft/login']) {
      expect(returnPath(loc(u))).toBeNull()
    }
    expect(signedOutTarget(1000, null)).toBe('/login')
  })
})

describe('signedOutRedirect', () => {
  it('never redirects the sign-in page to itself', () => {
    expect(signedOutRedirect('/login', 1000, null)).toBeNull()
    expect(signedOutRedirect('/login/', 1000, null)).toBeNull()
  })
  it('sends the app to sign-in as before', () => {
    expect(signedOutRedirect('/app/', 1000, null)).toBe(signedOutTarget(1000, null))
    expect(signedOutRedirect('/loginx', 1000, null)).not.toBeNull()
  })
})
