import { describe, expect, it } from 'vitest'
import { accessView, connectedLabel, filterTiles, googleConnectRoute, providerStatus, setupPayload, sheetGate, withLoginHint } from './connectSheet'

const m = { type: 'oauth', slug: 'x', label: 'Sign in', detail: '', status: 'available', rank: 1 } as never

describe('accessView', () => {
  it('provider access lines win over category copy', () => {
    const v = accessView({
      capabilities: ['Read mail', 'Neo never deletes'],
      access: [
        { sentence: 'Read your email', group: 'mail', writes: false, sensitive: false },
        { sentence: 'Write drafts', group: 'mail', writes: true, sensitive: false },
        { sentence: 'Other access: weird.scope', group: 'other', writes: false, sensitive: true },
      ],
    })
    expect(v.mode).toBe('access')
    expect(v.items.map(i => i.kind)).toEqual(['read', 'write', 'other'])
    expect(v.items[2].text).toBe('Other access: weird.scope')
  })
  it('no access lines: capabilities, last one is the limit', () => {
    const v = accessView({ capabilities: ['Read mail', 'Neo never deletes'], access: [] })
    expect(v.mode).toBe('capabilities')
    expect(v.items.map(i => i.kind)).toEqual(['read', 'limit'])
  })
  it('a single capability is not a limit line', () => {
    expect(accessView({ capabilities: ['Read mail'] }).items[0].kind).toBe('read')
  })
})

describe('sheetGate', () => {
  it('provider not set up -> ask_admin, even with a method chosen', () => {
    expect(sheetGate({ provider: 'microsoft', provider_ready: false, chosen: m })).toBe('ask_admin')
  })
  it('provider ready + method -> connect', () => {
    expect(sheetGate({ provider: 'microsoft', provider_ready: true, chosen: m })).toBe('connect')
  })
  it('no provider, no method -> blocked', () => {
    expect(sheetGate({ provider: null, provider_ready: true, chosen: null })).toBe('blocked')
  })
  it('missing provider_ready (old server) is not ask_admin', () => {
    expect(sheetGate({ provider: 'google', chosen: m })).toBe('connect')
  })
})

describe('filterTiles', () => {
  const t = (id: string, name: string, connected = false, description = '') =>
    ({ id, name, description, icon: '', connected, accounts: connected ? 1 : 0 })
  const tiles = [t('a', 'Acme Mail', false, 'email'), t('b', 'Bolt Chat', true), t('c', 'Cal Co', false, 'calendar')]
  it('connected first, otherwise server order', () => {
    expect(filterTiles(tiles, '').map(x => x.id)).toEqual(['b', 'a', 'c'])
  })
  it('every word must match, any order, any field', () => {
    expect(filterTiles(tiles, 'mail acme').map(x => x.id)).toEqual(['a'])
    expect(filterTiles(tiles, 'CALENDAR').map(x => x.id)).toEqual(['c'])
    expect(filterTiles(tiles, 'zzz')).toEqual([])
    // two words that each match a DIFFERENT app match neither
    expect(filterTiles(tiles, 'acme calendar')).toEqual([])
  })
  it('does not mutate its input', () => {
    filterTiles(tiles, '')
    expect(tiles.map(x => x.id)).toEqual(['a', 'b', 'c'])
  })
})

describe('providerStatus', () => {
  it('words for each state', () => {
    expect(providerStatus({ ready: false, configured: false, source: 'none' }).label).toBe('Not set up')
    expect(providerStatus({ ready: true, configured: true, source: 'settings' }).label).toBe('Ready')
    expect(providerStatus({ ready: true, configured: true, source: 'env' }).tone).toBe('blue')
  })
})

describe('setupPayload', () => {
  const fields = [
    { key: 'oauth_x_client_id', secret: false, value: 'abc' },
    { key: 'oauth_x_tenant', secret: false, value: '' },
    { key: 'secret', secret: true, value: '' },
  ]
  it('untouched form sends nothing, and never the secret', () => {
    expect(setupPayload(fields, {}, '')).toEqual({ values: {} })
  })
  it('only changed fields, trimmed', () => {
    expect(setupPayload(fields, { oauth_x_client_id: ' abc ', oauth_x_tenant: ' t1 ' }, ''))
      .toEqual({ values: { oauth_x_tenant: 't1' } })
  })
  it('secret only when typed, trimmed; secret field edits ignored', () => {
    expect(setupPayload(fields, { secret: 'nope' }, '  s3 ')).toEqual({ values: {}, secret: 's3' })
  })
  it('clearing a value is a change (falls back to server config)', () => {
    expect(setupPayload(fields, { oauth_x_client_id: '' }, '')).toEqual({ values: { oauth_x_client_id: '' } })
  })
})

describe('connectedLabel', () => {
  it('names the connected account instead of a bare Connected', () => {
    expect(connectedLabel({ accounts: 1, account_labels: ['devon@example.com'] })).toBe('Connected as devon@example.com')
  })
  it('shows the first account and a count for several', () => {
    expect(connectedLabel({ accounts: 2, account_labels: ['a@x.com', 'b@x.com'] })).toBe('a@x.com +1')
  })
  it('falls back only when the server named nobody', () => {
    expect(connectedLabel({ accounts: 1 })).toBe('Connected')
    expect(connectedLabel({ accounts: 3, account_labels: [] })).toBe('3 accounts')
  })
})

describe('googleConnectRoute', () => {
  it('sends Gmail / Google cards to the Google account picker', () => {
    for (const s of ['gmail', 'google', 'Google Calendar', 'google-mail', 'google_personal']) {
      expect(googleConnectRoute(s)).toBe('/auth/google/connect/google_personal')
    }
  })
  it('reads a provider label when the card has no slug', () => {
    expect(googleConnectRoute('', 'Gmail')).toBe('/auth/google/connect/google_personal')
    expect(googleConnectRoute('', 'Google Calendar')).toBe('/auth/google/connect/google_personal')
  })
  it('leaves non-Google and org Google slugs alone', () => {
    expect(googleConnectRoute('ms_graph')).toBeNull()
    expect(googleConnectRoute('google_admin')).toBeNull()
    expect(googleConnectRoute('', 'Outlook')).toBeNull()
  })
  it('adds the named address as login_hint only on a Google connect route', () => {
    expect(withLoginHint('/auth/google/connect/google_personal', 'a@b.com'))
      .toBe('/auth/google/connect/google_personal?login_hint=a%40b.com')
    expect(withLoginHint('/auth/google/connect/x?scopes=gmail', 'a@b.com'))
      .toBe('/auth/google/connect/x?scopes=gmail&login_hint=a%40b.com')
    expect(withLoginHint('/app/integrations', 'a@b.com')).toBe('/app/integrations')
    expect(withLoginHint('/auth/google/connect/x', 'nope')).toBe('/auth/google/connect/x')
  })
})
