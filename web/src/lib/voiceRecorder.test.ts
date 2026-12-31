import { describe, expect, it, vi } from 'vitest'
import {
  BargeTrace, UploadQueue, VoiceSessionRecorder, backoffMs, sanitizeSnapshot, scrubText, scrubUrl, ttsKeyOf,
  type RecorderDeps,
} from './voiceRecorder'
import { newBargeGate, stepBargeGate } from './bargeGate'

describe('UploadQueue', () => {
  it('drops the OLDEST past the item cap and counts it', () => {
    const q = new UploadQueue<number>(3, 1e9)
    for (const n of [1, 2, 3, 4, 5]) q.push(n, 1)
    expect(q.length).toBe(3)
    expect(q.dropped).toBe(2)
    expect(q.take(1e9)).toEqual([3, 4, 5])
  })

  it('drops the oldest past the byte cap', () => {
    const q = new UploadQueue<string>(100, 10)
    q.push('a', 6)
    q.push('b', 6)
    expect(q.take(1e9)).toEqual(['b'])
    expect(q.dropped).toBe(1)
  })

  it('take() respects the byte budget but always returns one', () => {
    const q = new UploadQueue<string>(100, 1e9)
    q.push('big', 50)
    q.push('x', 1)
    expect(q.take(10)).toEqual(['big'])
    expect(q.take(10)).toEqual(['x'])
  })

  it('requeue puts a failed batch back at the front in order', () => {
    const q = new UploadQueue<number>(100, 1e9)
    for (const n of [1, 2, 3]) q.push(n, 1)
    const got = q.take(2)
    q.push(4, 1)
    q.requeue(got, () => 1)
    expect(q.take(1e9)).toEqual([1, 2, 3, 4])
  })

  it('backoff grows and caps', () => {
    expect(backoffMs(0)).toBe(0)
    expect(backoffMs(1)).toBe(2000)
    expect(backoffMs(3)).toBe(8000)
    expect(backoffMs(20)).toBe(60_000)
  })
})

describe('BargeTrace', () => {
  const run = (frames: number[], ambient = 0.01) => {
    const g = newBargeGate(ambient)
    const tr = new BargeTrace(1000)
    const out: { type: string; why?: string }[] = []
    let t = 0
    for (const rms of frames) {
      t += 20
      const tripped = stepBargeGate(g, rms, 20)
      out.push(...tr.feed(g, rms, tripped, t, ambient))
      if (tripped) break
    }
    return out
  }

  it('says why it tripped', () => {
    const out = run([...Array(20).fill(0.01), ...Array(10).fill(0.2)])
    const trip = out.find(e => e.type === 'barge_trip')
    expect(trip).toBeTruthy()
    expect(trip!.why).toMatch(/voiced \d+ms >= 100ms/)
  })

  it('reports a near miss: a short voiced run that decayed', () => {
    const out = run([...Array(20).fill(0.01), 0.2, 0.2, 0.2, ...Array(15).fill(0.01)])
    expect(out.some(e => e.type === 'barge_trip')).toBe(false)
    expect(out.find(e => e.type === 'barge_near')?.why).toMatch(/peaked at \d+ms < 100ms/)
  })

  it('notes loudness during the learn window once', () => {
    const out = run([...Array(10).fill(0.3)])
    expect(out.filter(e => e.type === 'barge_ignored')).toHaveLength(1)
  })

  it('summarises once per window, not every frame', () => {
    const out = run(Array(150).fill(0.01))
    expect(out.filter(e => e.type === 'barge_window')).toHaveLength(2)
  })
})

describe('sanitization', () => {
  it('scrubs secret query params and token-shaped text', () => {
    expect(scrubUrl('/api/a?x=1&sig=abc123&token=zz')).toBe('/api/a?x=1&sig=[redacted]&token=[redacted]')
    expect(scrubText('key sk-ant-api03-ABCDEFGHIJK and Bearer abcdefghijklmnop')).not.toMatch(/ABCDEFGHIJK|abcdefghijklmnop/)
  })

  it('drops scripts, handlers, passwords and input values; keeps text', () => {
    const root = document.createElement('div')
    root.innerHTML = `
      <p onclick="steal()">Hello <b>Avery</b></p>
      <script>alert(1)</script><iframe src="https://x"></iframe>
      <input type="password" value="hunter2"><input type="text" value="secret draft">
      <input autocomplete="current-password" value="pw2">
      <div data-rec-private>card number</div>
      <img src="/api/attachments/x.png?sig=SIG123">
      <a href="data:text/html,evil">x</a>`
    const html = sanitizeSnapshot(root)
    expect(html).toContain('Hello <b>Avery</b>')
    for (const bad of ['steal()', '<script', '<iframe', 'hunter2', 'secret draft', 'pw2', 'card number', 'SIG123', 'data:text']) {
      expect(html).not.toContain(bad)
    }
    // The live DOM is untouched.
    expect(root.querySelector('script')).toBeTruthy()
  })

  it('elides message rows far outside the viewport', () => {
    const root = document.createElement('div')
    root.innerHTML = '<div data-mid="a">far away</div><div data-mid="b">on screen</div>'
    const [a, b] = Array.from(root.querySelectorAll('[data-mid]')) as HTMLElement[]
    a.getBoundingClientRect = () => ({ top: -5000, bottom: -4900, height: 100 }) as DOMRect
    b.getBoundingClientRect = () => ({ top: 100, bottom: 200, height: 100 }) as DOMRect
    const html = sanitizeSnapshot(root, { viewport: { top: 0, bottom: 800 } })
    expect(html).not.toContain('far away')
    expect(html).toContain('data-rec-elided')
    expect(html).toContain('on screen')
  })

  it('caps the size', () => {
    const root = document.createElement('div')
    root.textContent = 'x'.repeat(5000)
    expect(sanitizeSnapshot(root, { maxChars: 100 }).length).toBeLessThan(140)
  })

  it('extracts the stash key from a TTS url', () => {
    expect(ttsKeyOf('/api/tts/audio/AbC_d-123?x=1')).toBe('AbC_d-123')
    expect(ttsKeyOf('https://x/other')).toBe('')
    expect(ttsKeyOf('/api/tts/stream/Str_m-9')).toBe('Str_m-9')
  })
})

/* ---------------------------- the recorder ---------------------------- */

function harness(opts: { enabled?: boolean; status?: number } = {}) {
  let now = 1_000_000
  const calls: { url: string; body: unknown }[] = []
  let failNext = 0
  const attempts = { n: 0 }
  const fetchFn = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/status')) {
      return new Response(JSON.stringify({ enabled: opts.enabled ?? true }), { status: 200 })
    }
    attempts.n++
    if (failNext > 0) { failNext--; throw new TypeError('network') }
    calls.push({ url, body: init?.body })
    return new Response('{}', { status: opts.status ?? 200 })
  })
  const timers: { fn: () => void; at: number; every?: number; id: number }[] = []
  let nextId = 1
  const deps: Partial<RecorderDeps> = {
    fetch: fetchFn as unknown as typeof fetch,
    now: () => now,
    doc: () => document,
    setInterval: (fn, ms) => { const id = nextId++; timers.push({ fn, at: now + ms, every: ms, id }); return id },
    clearInterval: id => { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1) },
    setTimeout: (fn, ms) => { const id = nextId++; timers.push({ fn, at: now + ms, id }); return id },
    clearTimeout: id => { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1) },
    newRecorder: () => null,
  }
  const rec = new VoiceSessionRecorder(deps)
  return {
    rec, calls, fetchFn, attempts,
    advance: (ms: number) => { now += ms },
    fail: (n: number) => { failNext = n },
    batches: () => calls.filter(c => c.url.includes('/batch')).map(c => JSON.parse(String(c.body))),
  }
}

describe('VoiceSessionRecorder', () => {
  it('records nothing for an account the server has not opted in', async () => {
    const h = harness({ enabled: false })
    expect(await h.rec.begin()).toBe(false)
    h.rec.event('x')
    await h.rec.flush(true)
    expect(h.calls).toHaveLength(0)
    expect(h.rec.recording).toBe(false)
  })

  it('records events + snapshots and uploads them with meta once', async () => {
    document.body.innerHTML = '<div id="root"><p>thread</p></div>'
    const h = harness()
    expect(await h.rec.begin({ task: 7 })).toBe(true)
    h.rec.event('utterance_end', { ms: 900 })
    await h.rec.flush(true)
    h.rec.event('another')
    await h.rec.flush(true)
    const [b1, b2] = h.batches()
    expect(b1.meta).toBeTruthy()
    expect(b2.meta).toBeUndefined()
    expect(b1.events.map((e: { type: string }) => e.type)).toEqual(['session_start', 'utterance_end'])
    expect(b1.snapshots[0].html).toContain('thread')
    expect(h.calls[0].url).toMatch(/\/api\/voice-sessions\/hf-[\w-]+\/batch$/)
    h.rec.end('stop')
  })

  it('an unchanged screen uploads a tiny "same" marker, not the HTML again', async () => {
    document.body.innerHTML = '<div id="root"><p>still</p></div>'
    const h = harness()
    await h.rec.begin()
    h.advance(5000)
    h.rec.snapshot('tick')
    await h.rec.flush(true)
    const snaps = h.batches()[0].snapshots
    expect(snaps).toHaveLength(2)
    expect(snaps[1].same).toBe(true)
    expect(snaps[1].html).toBe('')
    h.rec.end('stop')
  })

  it('a failed upload is retried later with nothing lost', async () => {
    const h = harness()
    await h.rec.begin()
    h.rec.event('one')
    h.fail(1)
    await h.rec.flush(true)
    expect(h.batches()).toHaveLength(0)
    // Backed off: a non-forced flush right away does nothing.
    await h.rec.flush()
    expect(h.attempts.n).toBe(1)
    h.advance(2500)
    await h.rec.flush()
    const types = h.batches()[0].events.map((e: { type: string }) => e.type)
    expect(types).toEqual(['session_start', 'one'])
    h.rec.end('stop')
  })

  it('a server refusal (403) stops recording for good', async () => {
    const h = harness({ status: 403 })
    await h.rec.begin()
    await h.rec.flush(true)
    expect(h.rec.recording).toBe(false)
    expect(h.rec.sessionId).toBeNull()
    expect(await h.rec.begin()).toBe(false)
  })

  it('a voice thread switch continues the same session', async () => {
    const h = harness()
    await h.rec.begin()
    const sid = h.rec.sessionId
    h.rec.end('unmount', true)
    h.advance(3000)
    await h.rec.begin()
    expect(h.rec.sessionId).toBe(sid)
    h.rec.end('stop')
    h.advance(120_000)
    await h.rec.begin()
    expect(h.rec.sessionId).not.toBe(sid)
    h.rec.end('stop')
  })

  it('a plain stop does NOT continue even if restarted at once', async () => {
    const h = harness()
    await h.rec.begin()
    const sid = h.rec.sessionId
    h.rec.end('stop')
    await h.rec.begin()
    expect(h.rec.sessionId).not.toBe(sid)
    h.rec.end('stop')
  })

  it('the fetch wrapper logs app fetch failures and is removed on end', async () => {
    const h = harness()
    const orig = window.fetch
    window.fetch = vi.fn(async () => new Response('', { status: 502 })) as unknown as typeof fetch
    const base = window.fetch
    await h.rec.begin()
    expect(window.fetch).not.toBe(base)
    await window.fetch('/api/tasks/9?sig=abc')
    await h.rec.flush(true)
    const ev = h.batches()[0].events.find((e: { type: string }) => e.type === 'fetch_failed')
    expect(ev).toMatchObject({ status: 502, url: '/api/tasks/9?sig=[redacted]' })
    h.rec.end('stop')
    expect(window.fetch).toBe(base)
    window.fetch = orig
  })

  it('mic: rotates a recorder on the SAME stream and uploads each chunk', async () => {
    const h = harness()
    const made: FakeRec[] = []
    class FakeRec {
      state = 'inactive'
      mimeType = 'audio/webm'
      ondataavailable: ((e: { data: Blob }) => void) | null = null
      onstop: (() => void) | null = null
      stream: MediaStream
      constructor(stream: MediaStream) { this.stream = stream; made.push(this) }
      start() { this.state = 'recording' }
      stop() { this.state = 'inactive'; this.ondataavailable?.({ data: new Blob(['abc'], { type: 'audio/webm' }) }); this.onstop?.() }
    }
    const rec = new VoiceSessionRecorder({
      ...(h.rec as unknown as { d: RecorderDeps }).d,
      newRecorder: s => new FakeRec(s) as unknown as MediaRecorder,
    })
    await rec.begin()
    const stream = { getAudioTracks: () => [{ readyState: 'live' }] } as unknown as MediaStream
    rec.syncMic(stream)
    rec.syncMic(stream) // no-op: same stream, still recording
    expect(made).toHaveLength(1)
    expect(made[0].stream).toBe(stream)
    rec.detachMic()
    await rec.flush(true)
    await new Promise(r => setTimeout(r, 0))
    await rec.flush(true)
    const blobUrls = h.calls.filter(c => c.url.includes('/blob?')).map(c => c.url)
    expect(blobUrls[0]).toMatch(/kind=mic&t=\d+&seq=0/)
    rec.end('stop')
  })
})
