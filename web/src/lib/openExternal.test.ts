import { describe, expect, it } from 'vitest'
import { externalUrlFor } from './openExternal'

describe('externalUrlFor', () => {
  it('iOS app (Home Screen / native shell) hands the link to Safari', () => {
    expect(externalUrlFor('https://x.sharepoint.com/a?b=1', { ios: true, app: true }))
      .toBe('x-safari-https://x.sharepoint.com/a?b=1')
    expect(externalUrlFor('http://e.com/', { ios: true, app: true })).toBe('x-safari-http://e.com/')
  })
  it('a Safari tab, desktop and Android keep the plain URL (already the real browser)', () => {
    expect(externalUrlFor('https://e.com/', { ios: true, app: false })).toBe('https://e.com/')
    expect(externalUrlFor('https://e.com/', { ios: false, app: true })).toBe('https://e.com/')
  })
  it('never rewrites a non-http scheme', () => {
    expect(externalUrlFor('mailto:a@b.c', { ios: true, app: true })).toBe('mailto:a@b.c')
  })
})
