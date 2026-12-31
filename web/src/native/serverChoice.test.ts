import { describe, expect, it } from 'vitest'
import { choices, loginUrl, parseServers, rememberedTarget, validHost } from './serverChoice'

const UA = 'Mozilla/5.0 (iPhone) AppleWebKit/605.1.15 NeoApp-iOS NeoServers/neo.example.com+review.example.com+1-2-3-4.sslip.io'

describe('server allowlist', () => {
  it('reads home + alts from the native UA token', () => {
    expect(parseServers(UA)).toEqual({ home: 'neo.example.com', alts: ['review.example.com', '1-2-3-4.sslip.io'] })
  })

  it('is off without the token or without any alt', () => {
    expect(parseServers('Mozilla/5.0 (iPhone) NeoApp-iOS')).toBeNull()
    expect(parseServers('NeoApp-iOS NeoServers/neo.example.com')).toBeNull()
    expect(parseServers('')).toBeNull()
  })

  it('drops anything that is not a bare host: no scheme, path, port, userinfo, script', () => {
    const ua = 'NeoApp-iOS NeoServers/neo.example.com+https://evil.com+evil.com/x+evil.com:8443'
      + '+a@evil.com+javascript:alert(1)+localhost+%2F%2Fevil.com+ok.example.org'
    expect(parseServers(ua)).toEqual({ home: 'neo.example.com', alts: ['ok.example.org'] })
    for (const bad of ['https://x.com', 'x.com/', 'x.com:1', '-x.com', 'x', '<b>.com', 'x..com']) {
      expect(validHost(bad)).toBeNull()
    }
    expect(validHost('Review.Example.COM')).toBe('review.example.com')
  })

  it('needs a valid home; dedupes and never offers home as an alt', () => {
    expect(parseServers('NeoServers/bad_host+review.example.com')).toBeNull()
    expect(parseServers('NeoServers/neo.example.com+neo.example.com+r.example.com+r.example.com'))
      .toEqual({ home: 'neo.example.com', alts: ['r.example.com'] })
  })

  it('only ever navigates to https://<allowed>/login', () => {
    expect(loginUrl('review.example.com')).toBe('https://review.example.com/login')
    expect(loginUrl('neo.example.com', true)).toBe('https://neo.example.com/login?server=default')
  })

  it('remembers a choice only while it is still allowed, and only on home', () => {
    const s = parseServers(UA)!
    expect(rememberedTarget(s, 'neo.example.com', 'review.example.com', '')).toBe('review.example.com')
    expect(rememberedTarget(s, 'neo.example.com', 'gone.example.com', '')).toBeNull()
    expect(rememberedTarget(s, 'neo.example.com', 'https://evil.com', '')).toBeNull()
    expect(rememberedTarget(s, 'neo.example.com', null, '')).toBeNull()
    expect(rememberedTarget(s, 'neo.example.com', 'review.example.com', '?server=default')).toBeNull()
    expect(rememberedTarget(s, 'review.example.com', 'review.example.com', '')).toBeNull()
  })

  it('offers every alt except the server you are on', () => {
    const s = parseServers(UA)!
    expect(choices(s, 'neo.example.com')).toEqual(['review.example.com', '1-2-3-4.sslip.io'])
    expect(choices(s, 'review.example.com')).toEqual(['1-2-3-4.sslip.io'])
  })
})
