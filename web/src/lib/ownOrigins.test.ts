import { afterEach, describe, expect, it } from 'vitest'
import { canonicalOwnHref, ownOrigins, setOwnHosts } from './ownOrigins'

describe('ownOrigins', () => {
  afterEach(() => setOwnHosts('', []))
  it('fails safe: unknown = the current origin only', () => {
    expect(ownOrigins('https://here.example.org')).toEqual(['https://here.example.org'])
  })
  it('adds the public base URL and legacy hostnames from /api/me, current first, deduped', () => {
    setOwnHosts('https://new.example.org/', ['old.example.org', 'OLD.example.org', '', 'javascript:alert(1)'])
    expect(ownOrigins('https://new.example.org')).toEqual(['https://new.example.org', 'https://old.example.org'])
    expect(ownOrigins('http://localhost:5173')).toEqual([
      'http://localhost:5173', 'https://new.example.org', 'https://old.example.org',
    ])
  })
  it('tolerates a malformed payload', () => {
    setOwnHosts(undefined, null)
    setOwnHosts(null, 'old.example.org' as unknown as string[])
    expect(ownOrigins('https://here.example.org')).toEqual(['https://here.example.org'])
  })
})

describe('canonicalOwnHref', () => {
  afterEach(() => setOwnHosts('', []))

  it('rewrites a legacy-host link to the page origin', () => {
    setOwnHosts('https://new.example.org', ['old.example.org'])
    expect(canonicalOwnHref('https://old.example.org/static/a.html?q=1#h', 'https://new.example.org'))
      .toBe('https://new.example.org/static/a.html?q=1#h')
  })

  it('on the legacy host itself (or a non-web shell) it goes to the public base', () => {
    setOwnHosts('https://new.example.org', ['old.example.org'])
    expect(canonicalOwnHref('https://old.example.org/api/f', 'https://old.example.org')).toBe('https://new.example.org/api/f')
    expect(canonicalOwnHref('https://old.example.org/api/f', 'capacitor://localhost')).toBe('https://new.example.org/api/f')
  })

  it('leaves the public base, relative links, other hosts and junk unchanged', () => {
    setOwnHosts('https://new.example.org', ['old.example.org'])
    for (const h of ['https://new.example.org/x', '/app/tasks/1', 'https://sub.old.example.org/x',
      'mailto:a@example.com', '', 'not a url']) {
      expect(canonicalOwnHref(h, 'https://new.example.org')).toBe(h)
    }
    expect(canonicalOwnHref(undefined, 'https://new.example.org')).toBeUndefined()
  })
})
