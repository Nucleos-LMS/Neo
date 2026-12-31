import { describe, it, expect, vi } from 'vitest'
import { createHandsFreeAudio, handsFreeAudio, type NeoAudioSessionPlugin } from './NeoAudioSession'

function fakePlugin(over: Partial<NeoAudioSessionPlugin> = {}) {
  return {
    configure: vi.fn(async ({ mode }) => ({ held: true, mode, ducksOthers: mode === 'duck' })),
    release: vi.fn(async () => ({ held: false, mode: null })),
    status: vi.fn(async () => ({ held: false, mode: null })),
    ...over,
  } as unknown as NeoAudioSessionPlugin & { configure: ReturnType<typeof vi.fn>; release: ReturnType<typeof vi.fn> }
}

describe('NeoAudioSession', () => {
  it('is a no-op on the PWA (no native runtime)', async () => {
    const a = handsFreeAudio()
    expect(a.available).toBe(false)
    expect(await a.hold('duck')).toBeNull()
    expect(await a.release()).toBeNull()
  })

  it('holds once per mode and releases once', async () => {
    const p = fakePlugin()
    const log = vi.fn()
    const a = createHandsFreeAudio(p, log)
    await a.hold('duck')
    await a.hold('duck')            // repeated begin() on the same session
    expect(p.configure).toHaveBeenCalledTimes(1)
    expect(a.held).toBe('duck')
    await a.hold('mix')             // a mode change does reconfigure
    expect(p.configure).toHaveBeenCalledTimes(2)
    await a.release()
    await a.release()               // stop() then unmount
    expect(p.release).toHaveBeenCalledTimes(1)
    expect(a.held).toBeNull()
    expect(log).toHaveBeenCalledWith('native_audio_session', expect.objectContaining({ op: 'hold', ducksOthers: true }))
  })

  it('never throws into hands-free; a failed hold can be retried', async () => {
    const p = fakePlugin({ configure: vi.fn(async () => { throw new Error('busy') }) })
    const log = vi.fn()
    const a = createHandsFreeAudio(p, log)
    expect(await a.hold('duck')).toBeNull()
    expect(a.held).toBeNull()
    expect(log).toHaveBeenCalledWith('native_audio_session', { op: 'hold', error: 'busy' })
    await a.hold('duck')
    expect(p.configure).toHaveBeenCalledTimes(2)
  })
})
