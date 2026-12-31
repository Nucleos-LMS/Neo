import { describe, it, expect, vi } from 'vitest'
import { needsAppDownload, downloadAnchor, saveInApp } from './appDownload'

describe('iOS app downloads (Download trapped the app on a full-screen image)', () => {
  it('only takes over inside an iOS app', () => {
    expect(needsAppDownload({ ios: true, app: true })).toBe(true)
    expect(needsAppDownload({ ios: true, app: false })).toBe(false)
    expect(needsAppDownload({ ios: false, app: true })).toBe(false)
  })

  it('finds the download anchor from a click on its icon', () => {
    document.body.innerHTML = '<a href="/api/tasks/1/attachments/x.png?download=1" download="x.png"><span id="p">i</span></a><a id="plain" href="/x">x</a>'
    expect(downloadAnchor(document.getElementById('p'))?.getAttribute('download')).toBe('x.png')
    expect(downloadAnchor(document.getElementById('plain'))).toBeNull()
  })

  it('hands the fetched file to the share sheet and never navigates', async () => {
    const share = vi.fn().mockResolvedValue(undefined)
    const ext = vi.fn()
    const fetchFn = vi.fn().mockResolvedValue({ ok: true, status: 200, blob: async () => new Blob(['img'], { type: 'image/png' }) })
    const r = await saveInApp('/api/tasks/1/attachments/x.png?sig=a&download=1', 'x.png', {
      fetch: fetchFn as unknown as typeof fetch, nav: { share, canShare: () => true }, openExternal: ext,
    })
    expect(r).toBe('shared')
    expect(String(fetchFn.mock.calls[0][0])).toContain('sig=a&download=1')
    expect((share.mock.calls[0][0].files[0] as File).name).toBe('x.png')
    expect(ext).not.toHaveBeenCalled()
  })

  it('closing the share sheet is not a failure', async () => {
    const err = Object.assign(new Error('x'), { name: 'AbortError' })
    const ext = vi.fn()
    const r = await saveInApp('/f.png', 'f.png', {
      fetch: (async () => ({ ok: true, status: 200, blob: async () => new Blob(['x']) })) as unknown as typeof fetch,
      nav: { share: vi.fn().mockRejectedValue(err), canShare: () => true }, openExternal: ext,
    })
    expect(r).toBe('cancelled')
    expect(ext).not.toHaveBeenCalled()
  })

  it('falls back to Safari when the share sheet cannot take files', async () => {
    const ext = vi.fn()
    const r = await saveInApp('/f.pdf', 'f.pdf', {
      fetch: (async () => ({ ok: true, status: 200, blob: async () => new Blob(['x']) })) as unknown as typeof fetch,
      nav: { share: vi.fn(), canShare: () => false }, openExternal: ext,
    })
    expect(r).toBe('external')
    expect(String(ext.mock.calls[0][0])).toMatch(/\/f\.pdf$/)
  })

  it('falls back to Safari when the fetch fails', async () => {
    const ext = vi.fn()
    const r = await saveInApp('/f.pdf', 'f.pdf', {
      fetch: (async () => ({ ok: false, status: 403, blob: async () => new Blob([]) })) as unknown as typeof fetch,
      nav: { share: vi.fn(), canShare: () => true }, openExternal: ext,
    })
    expect(r).toBe('external')
  })
})
