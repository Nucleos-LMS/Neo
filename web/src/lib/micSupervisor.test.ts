import { describe, it, expect } from 'vitest'
import {
  ATTEMPT_TIMEOUT_MS, BACKOFF_MS, BACKOFF_TAIL_MS, CHECK_EVERY_MS, LOG_SIZE, STARTUP_MS, STEADY_MS,
  ZERO_WEDGE_MAX_MS, ZERO_WEDGE_MS, MicSupervisor, actionFor, analyserAllZero, backoffMs, findFault,
  toMicStatus, type Fault, type HealAction, type MicProbe,
} from './micSupervisor'

/** A healthy hands-free mic at time t (audio clock = t/1000). */
function healthy(t: number, over: Partial<MicProbe> = {}): MicProbe {
  return {
    on: true, owner: 'handsfree', hidden: false,
    track: { readyState: 'live', muted: false, enabled: true },
    ctxState: 'running', ctxTime: t / 1000, pumpAt: t,
    wantsCapture: false, capturing: false, ...over,
  }
}
const ok = { stalled: false, pumpStalled: false, zeros: false }

/** Injected clock + a supervisor + a loop that ticks every CHECK_EVERY_MS. */
function rig() {
  let t = 0
  const lines: string[] = []
  const sup = new MicSupervisor(() => t, l => lines.push(l))
  const actions: { at: number; action: HealAction; token: number }[] = []
  return {
    sup, lines, actions,
    get t() { return t },
    set t(v: number) { t = v },
    tick(p: MicProbe) {
      const r = sup.tick(p)
      if (r.action) actions.push({ at: t, ...r.action })
      return r
    },
    /** Tick every 50ms for `ms`, probing with `probe(t)`; `settle` decides
     *  each action's outcome synchronously (undefined = never settles). */
    run(ms: number, probe: (t: number) => MicProbe, settle?: (a: HealAction) => [boolean, string?] | undefined) {
      const end = t + ms
      let last = null as ReturnType<MicSupervisor['tick']> | null
      while (t <= end) {
        last = this.tick(probe(t))
        if (last.action && settle) {
          const s = settle(last.action.action)
          if (s) sup.settle(last.action.token, s[0], s[1])
        }
        t += CHECK_EVERY_MS
      }
      t -= CHECK_EVERY_MS
      return last!
    },
  }
}
/** Bring a rig to "live with a running clock". */
function warm(r: ReturnType<typeof rig>) {
  r.run(200, healthy)
  expect(r.tick(healthy(r.t)).view.kind).toBe('live')
}

describe('findFault: each probe failure is named', () => {
  const cases: [Partial<MicProbe>, Partial<typeof ok>, Fault][] = [
    [{ track: null }, {}, 'no-mic'],
    [{ track: { readyState: 'ended', muted: false, enabled: true } }, {}, 'track-ended'],
    [{ track: { readyState: 'live', muted: true, enabled: true } }, {}, 'track-muted'],
    [{ track: { readyState: 'live', muted: false, enabled: false } }, {}, 'track-disabled'],
    [{ ctxState: null }, {}, 'ctx-closed'],
    [{ ctxState: 'closed' }, {}, 'ctx-closed'],
    [{ ctxState: 'interrupted' }, {}, 'ctx-interrupted'],
    [{ ctxState: 'suspended' }, {}, 'ctx-suspended'],
    [{}, { stalled: true }, 'no-frames'],
    [{}, { pumpStalled: true }, 'pump-stalled'],
    [{}, { zeros: true }, 'silent-zeros'],
    [{ wantsCapture: true, capturing: false }, {}, 'capture-stopped'],
  ]
  for (const [p, s, f] of cases) it(f, () => expect(findFault(healthy(0, p), { ...ok, ...s })).toBe(f))
  it('healthy = null; capturing while wanted = null', () => {
    expect(findFault(healthy(0), ok)).toBeNull()
    expect(findFault(healthy(0, { wantsCapture: true, capturing: true }), ok)).toBeNull()
  })
  it('a dead pump outranks stale zeros', () => {
    expect(findFault(healthy(0), { stalled: false, pumpStalled: true, zeros: true })).toBe('pump-stalled')
  })
})

describe('actionFor: each fault maps to its fix, escalating', () => {
  it('rebuilds for gone/dead mics', () => {
    for (const f of ['no-mic', 'track-ended', 'track-muted', 'ctx-closed', 'silent-zeros'] as Fault[]) {
      for (const n of [0, 1, 5]) expect(actionFor(f, n)).toBe('reacquire')
    }
  })
  it('disabled track: enable, then rebuild', () => {
    expect(actionFor('track-disabled', 0)).toBe('enable-track')
    expect(actionFor('track-disabled', 1)).toBe('reacquire')
  })
  it('asleep/interrupted context: resume twice, then alternate with a rebuild forever', () => {
    for (const f of ['ctx-suspended', 'ctx-interrupted'] as Fault[]) {
      expect([0, 1, 2, 3, 4, 5].map(n => actionFor(f, n))).toEqual(
        ['resume-ctx', 'resume-ctx', 'resume-ctx', 'reacquire', 'resume-ctx', 'reacquire'])
    }
  })
  it('no frames: resume, then rebuild', () => {
    expect(actionFor('no-frames', 0)).toBe('resume-ctx')
    expect(actionFor('no-frames', 1)).toBe('reacquire')
  })
  it('dead pump restarts the loop; dead recorder restarts capture twice then rebuilds', () => {
    expect(actionFor('pump-stalled', 3)).toBe('restart-loop')
    expect([0, 1, 2].map(n => actionFor('capture-stopped', n))).toEqual(['restart-capture', 'restart-capture', 'reacquire'])
  })
})

describe('backoff', () => {
  it('0, 50, 100, 200, 400, then 1s forever', () => {
    expect(BACKOFF_MS).toEqual([0, 50, 100, 200, 400])
    expect([0, 1, 2, 3, 4, 5, 6, 100, 10_000].map(backoffMs)).toEqual([0, 50, 100, 200, 400, 1000, 1000, 1000, 1000])
  })
  it('a failing reacquire is retried on exactly that schedule', () => {
    const r = rig()
    warm(r)
    r.actions.length = 0
    const dead = (t: number) => healthy(t, { track: { readyState: 'ended', muted: false, enabled: true } })
    // 1ms resolution so the schedule is exact, failing every attempt at once.
    const start = r.t + 1
    for (let t = start; t < start + 5000; t++) {
      r.t = t
      const res = r.sup.tick(dead(t))
      if (res.action) {
        r.actions.push({ at: t, ...res.action })
        r.sup.settle(res.action.token, false, 'NotFoundError')
      }
    }
    const gaps = r.actions.slice(1).map((a, i) => a.at - r.actions[i].at)
    expect(r.actions[0].at).toBe(start) // detected and acted at once
    expect(gaps.slice(0, 6)).toEqual([BACKOFF_MS[1], BACKOFF_MS[2], BACKOFF_MS[3], BACKOFF_MS[4], BACKOFF_TAIL_MS, BACKOFF_TAIL_MS])
  })
})

describe('never terminal', () => {
  const faults: [string, (t: number) => MicProbe][] = [
    ['ended', t => healthy(t, { track: { readyState: 'ended', muted: false, enabled: true } })],
    ['no track', t => healthy(t, { track: null, ctxState: null, ctxTime: null, pumpAt: null })],
    ['suspended', t => healthy(t, { ctxState: 'suspended', ctxTime: 1 })],
    ['interrupted', t => healthy(t, { ctxState: 'interrupted', ctxTime: 1 })],
    ['frozen clock', t => healthy(t, { ctxTime: 1 })],
    ['dead pump', t => healthy(t, { pumpAt: 0 })],
    ['dead recorder', t => healthy(t, { wantsCapture: true })],
  ]
  for (const [name, probe] of faults) {
    it(`${name}: still acting after 60s of failures, never more than 1s apart`, () => {
      const r = rig()
      warm(r)
      r.actions.length = 0
      r.run(60_000, probe, () => [false, 'NotReadableError'])
      expect(r.actions.length).toBeGreaterThan(55)
      const gaps = r.actions.slice(1).map((a, i) => a.at - r.actions[i].at)
      expect(Math.max(...gaps)).toBeLessThanOrEqual(BACKOFF_TAIL_MS + CHECK_EVERY_MS)
      expect(r.actions.at(-1)!.at).toBeGreaterThan(r.t - 1100)
      expect(r.tick(probe(r.t)).view.kind).toBe('healing')
    })
  }
  it('even NotAllowedError keeps retrying (and asks for a tap)', () => {
    const r = rig()
    r.sup.reset()
    r.run(30_000, t => healthy(t, { track: null, ctxState: null, ctxTime: null, pumpAt: null }), () => [false, 'NotAllowedError'])
    expect(r.actions.length).toBeGreaterThan(25)
    const v = r.tick(healthy(r.t, { track: null, ctxState: null, ctxTime: null })).view
    expect(v).toMatchObject({ kind: 'healing', needsTap: true, err: 'NotAllowedError' })
    expect(toMicStatus(v)).toMatchObject({ reason: 'denied', needsTap: true, healing: true })
  })
  it('an attempt that never settles is abandoned and retried', () => {
    const r = rig()
    warm(r)
    r.actions.length = 0
    r.run(20_000, t => healthy(t, { track: null }), () => undefined)
    expect(r.actions.length).toBeGreaterThanOrEqual(5)
    const gaps = r.actions.slice(1).map((a, i) => a.at - r.actions[i].at)
    for (const g of gaps) expect(g).toBeLessThanOrEqual(ATTEMPT_TIMEOUT_MS + BACKOFF_TAIL_MS + 2 * CHECK_EVERY_MS)
    expect(r.sup.log.some(e => e.event === 'failed' && e.err === 'timeout')).toBe(true)
  })
  it('at most one attempt in flight', () => {
    const r = rig()
    warm(r)
    r.actions.length = 0
    r.run(1000, t => healthy(t, { track: null }), () => undefined)
    expect(r.actions.length).toBe(1)
    expect(r.sup.attemptInFlight).toBe('reacquire')
  })
})

describe('the only stops: off, recorder, hidden', () => {
  const broken = (t: number, over: Partial<MicProbe>) => healthy(t, { track: null, ...over })
  it('hands-free off: no action, view off, abandons a flight', () => {
    const r = rig()
    warm(r)
    r.tick(broken(r.t, {}))
    expect(r.sup.attemptInFlight).not.toBeNull()
    r.actions.length = 0
    const res = r.run(5000, t => broken(t, { on: false }), () => [false])
    expect(res.view).toEqual({ kind: 'off' })
    expect(r.actions).toEqual([])
    expect(r.sup.attemptInFlight).toBeNull()
    expect(toMicStatus(res.view)).toBeNull()
  })
  it('recorder owns the mic: no action, a pause', () => {
    const r = rig()
    warm(r)
    r.actions.length = 0
    const res = r.run(5000, t => broken(t, { owner: 'recorder' }), () => [false])
    expect(r.actions).toEqual([])
    expect(toMicStatus(res.view)).toEqual({ live: false, reason: 'recorder' })
  })
  it('hidden: no action, a pause', () => {
    const r = rig()
    warm(r)
    r.actions.length = 0
    const res = r.run(5000, t => broken(t, { hidden: true }), () => [false])
    expect(r.actions).toEqual([])
    expect(toMicStatus(res.view)).toEqual({ live: false, reason: 'background' })
  })
  it('every other owner/visibility combination with a fault acts', () => {
    for (const owner of [null, 'handsfree'] as const) {
      const r = rig()
      warm(r)
      r.actions.length = 0
      r.tick(broken(r.t, { owner }))
      expect(r.actions.length).toBe(1)
    }
  })
})

describe('detection within 100ms', () => {
  it('a frozen audio clock is seen within 100ms and healed on that tick', () => {
    const r = rig()
    warm(r)
    r.actions.length = 0
    const frozeAt = r.t
    const clock = frozeAt / 1000
    let seenAt = -1
    r.run(400, t => {
      const p = healthy(t, { ctxTime: clock })
      return p
    }, a => { if (seenAt < 0) seenAt = r.t; void a; return undefined })
    expect(seenAt).toBeGreaterThan(frozeAt)
    expect(seenAt - frozeAt).toBeLessThanOrEqual(100)
    expect(r.actions[0].action).toBe('resume-ctx')
  })
  it('a hard fault (track ended, ctx interrupted, muted) is acted on at the first tick', () => {
    for (const over of [
      { track: { readyState: 'ended', muted: false, enabled: true } },
      { ctxState: 'interrupted' },
      { track: { readyState: 'live', muted: true, enabled: true } },
    ] as Partial<MicProbe>[]) {
      const r = rig()
      warm(r)
      r.actions.length = 0
      const at = r.t + 1
      r.t = at
      r.tick(healthy(at, over))
      expect(r.actions[0]?.at).toBe(at)
    }
  })
  it('a dead frame pump is seen within 200ms', () => {
    const r = rig()
    warm(r)
    r.actions.length = 0
    const pumpDied = r.t
    r.run(400, t => healthy(t, { pumpAt: pumpDied }), () => undefined)
    expect(r.actions[0].action).toBe('restart-loop')
    expect(r.actions[0].at - pumpDied).toBeLessThanOrEqual(200)
  })
  it('a fresh context gets STARTUP_MS for its first tick, not 100ms', () => {
    const r = rig()
    r.sup.reset()
    r.sup.opened(0)
    expect(STARTUP_MS).toBeGreaterThanOrEqual(1000)
    r.run(900, t => healthy(t, { ctxTime: 0 }))
    expect(r.actions).toEqual([])
    r.run(200, t => healthy(t, { ctxTime: 0 }), () => undefined)
    expect(r.actions.length).toBe(1)
  })
  it('back from hidden: a dead mic is acted on at the first visible tick (no tap)', () => {
    const r = rig()
    warm(r)
    r.run(10_000, t => healthy(t, { hidden: true, ctxState: 'suspended' }))
    r.actions.length = 0
    r.t += CHECK_EVERY_MS
    const res = r.tick(healthy(r.t, { ctxState: 'suspended', ctxTime: 3 }))
    expect(res.action?.action).toBe('resume-ctx')
    expect(res.view).toMatchObject({ kind: 'healing', needsTap: false })
  })
  it('back from hidden: a pending 1s backoff does not delay the heal', () => {
    const r = rig()
    warm(r)
    const dead = (t: number) => healthy(t, { track: null })
    r.run(5000, dead, () => [false]) // deep in the 1s tail
    const last = r.actions.at(-1)!.at
    r.t = last + 50
    r.tick(healthy(r.t, { hidden: true, track: null }))
    r.actions.length = 0
    r.t += 50
    expect(r.tick(dead(r.t)).action?.action).toBe('reacquire')
    expect(r.t - last).toBeLessThan(BACKOFF_TAIL_MS)
  })
  it('back from hidden: a frozen-while-hidden clock and pump are not counted against it', () => {
    const r = rig()
    warm(r)
    const pumpAt = r.t
    const clock = r.t / 1000
    r.run(10_000, t => healthy(t, { hidden: true, pumpAt, ctxTime: clock }))
    r.actions.length = 0
    r.t += CHECK_EVERY_MS
    const res = r.tick(healthy(r.t, { pumpAt, ctxTime: clock }))
    expect(res.view.kind).toBe('live')
    expect(r.actions).toEqual([])
  })
})

describe('recovery, taps, tokens, steadiness', () => {
  it('logs the fault and the recovery with its ms', () => {
    const r = rig()
    warm(r)
    let broken = true
    r.run(300, t => healthy(t, broken ? { track: null } : {}), () => { broken = false; return [true] })
    const rec = r.sup.log.find(e => e.event === 'recovered')
    expect(rec).toMatchObject({ fault: 'no-mic', attempts: 1 })
    expect(rec!.ms).toBeLessThanOrEqual(100)
    expect(r.lines.some(l => l.startsWith('[mic] fault no-mic'))).toBe(true)
    expect(r.lines.some(l => /^\[mic\] recovered no-mic \d+ms/.test(l))).toBe(true)
  })
  it('the log is a ring buffer', () => {
    const r = rig()
    warm(r)
    r.run(120_000, t => healthy(t, { track: null }), () => [false, 'x'])
    expect(r.sup.log.length).toBe(LOG_SIZE)
  })
  it('a suspended context asks for a tap after TAP_AFTER_ATTEMPTS; a gesture retries at once', () => {
    const r = rig()
    warm(r)
    const asleep = (t: number) => healthy(t, { ctxState: 'suspended', ctxTime: 1 })
    let v = r.run(60, asleep, () => [false]).view
    expect(v).toMatchObject({ needsTap: false })
    v = r.run(400, asleep, () => [false]).view
    expect(v).toMatchObject({ needsTap: true })
    expect(toMicStatus(v)).toMatchObject({ reason: 'asleep', needsTap: true })
    // Deep into the 1s tail, a tap acts immediately.
    r.run(5000, asleep, () => [false])
    r.actions.length = 0
    r.t += 1
    r.sup.gesture()
    expect(r.tick(asleep(r.t)).action).not.toBeNull()
    // And recovering clears the tap request.
    r.t += 1
    expect(toMicStatus(r.tick(healthy(r.t)).view)).toEqual({ live: true })
    r.t += 1
    expect(r.tick(asleep(r.t)).view).toMatchObject({ needsTap: false })
  })
  it('gesture abandons a hung attempt', () => {
    const r = rig()
    warm(r)
    r.tick(healthy(r.t, { track: null }))
    expect(r.sup.attemptInFlight).toBe('reacquire')
    r.sup.gesture()
    expect(r.sup.attemptInFlight).toBeNull()
    expect(r.tick(healthy(r.t, { track: null })).action).not.toBeNull()
  })
  it('a stale settle (wrong token) is ignored', () => {
    const r = rig()
    warm(r)
    const a = r.tick(healthy(r.t, { track: null })).action!
    r.sup.settle(a.token - 1, false, 'NotAllowedError')
    expect(r.sup.attemptInFlight).toBe('reacquire')
    r.sup.settle(a.token, true)
    expect(r.sup.attemptInFlight).toBeNull()
  })
  it('the backoff restarts from 0 only after STEADY_MS of health (no flap hammering)', () => {
    const r = rig()
    warm(r)
    r.run(3000, t => healthy(t, { track: null }), () => [false])
    // A blip of health, then failing again: still on the slow tail.
    r.run(200, healthy)
    r.actions.length = 0
    r.run(3000, t => healthy(t, { track: null }), () => [false])
    const gaps = r.actions.slice(1).map((a, i) => a.at - r.actions[i].at)
    expect(Math.min(...gaps)).toBeGreaterThanOrEqual(BACKOFF_TAIL_MS)
    // After a steady second, a new failure starts at 0 again.
    r.run(STEADY_MS + 100, healthy)
    r.actions.length = 0
    r.run(400, t => healthy(t, { track: null }), () => [false])
    const g2 = r.actions.slice(1).map((a, i) => a.at - r.actions[i].at)
    expect(g2[0]).toBe(BACKOFF_MS[1])
  })
  it('the provider\'s own initial open counts as the flight', () => {
    const r = rig()
    r.sup.reset()
    const tok = r.sup.begin()
    r.run(500, t => healthy(t, { track: null, ctxState: null, ctxTime: null, pumpAt: null }))
    expect(r.actions).toEqual([])
    expect(toMicStatus(r.tick(healthy(r.t, { track: null, ctxState: null, ctxTime: null })).view)).toMatchObject({ reason: 'connecting' })
    r.sup.settle(tok, true)
    r.sup.opened(0)
    r.t += 50
    expect(r.tick(healthy(r.t, { ctxTime: 0.05 })).view.kind).toBe('live')
  })
})

describe('zero wedge', () => {
  const zeroRun = (r: ReturnType<typeof rig>, ms: number) => {
    const end = r.t + ms
    while (r.t < end) {
      r.t += CHECK_EVERY_MS
      r.sup.noteZeros(true)
      const res = r.tick(healthy(r.t))
      if (res.action) r.sup.settle(res.action.token, true)
    }
  }
  it('rebuilds after ZERO_WEDGE_MS of bit-exact zeros, then doubles the limit', () => {
    const r = rig()
    warm(r)
    r.actions.length = 0
    zeroRun(r, ZERO_WEDGE_MS - 100)
    expect(r.actions).toEqual([])
    zeroRun(r, 200)
    expect(r.actions.map(a => a.action)).toEqual(['reacquire'])
    zeroRun(r, ZERO_WEDGE_MS * 2 - 100)
    expect(r.actions.length).toBe(1)
    zeroRun(r, 200)
    expect(r.actions.length).toBe(2)
  })
  it('caps the limit, and real audio resets it', () => {
    const r = rig()
    warm(r)
    zeroRun(r, 400_000)
    r.actions.length = 0
    zeroRun(r, ZERO_WEDGE_MAX_MS + 200)
    expect(r.actions.length).toBe(1)
    r.sup.noteZeros(false)
    r.actions.length = 0
    zeroRun(r, ZERO_WEDGE_MS + 200)
    expect(r.actions.length).toBe(1)
  })
  it('a not-counted frame restarts the zero run', () => {
    const r = rig()
    warm(r)
    r.actions.length = 0
    zeroRun(r, ZERO_WEDGE_MS - 1000)
    r.sup.noteZeros(null)
    zeroRun(r, 2000)
    expect(r.actions).toEqual([])
  })
  it('zeros are not counted while Neo talks (null)', () => {
    const r = rig()
    warm(r)
    r.actions.length = 0
    const end = r.t + ZERO_WEDGE_MS * 3
    while (r.t < end) { r.t += 50; r.sup.noteZeros(null); r.tick(healthy(r.t)) }
    expect(r.actions).toEqual([])
  })
})

describe('toMicStatus / analyserAllZero', () => {
  it('a never-live, still-opening mic reads connecting; after being live it reads its fault', () => {
    expect(toMicStatus({ kind: 'healing', fault: 'no-mic', needsTap: false, everLive: false, err: null })).toMatchObject({ reason: 'connecting' })
    expect(toMicStatus({ kind: 'healing', fault: 'no-mic', needsTap: false, everLive: true, err: null })).toMatchObject({ reason: 'ended' })
    expect(toMicStatus({ kind: 'healing', fault: 'no-mic', needsTap: true, everLive: false, err: null })).toMatchObject({ reason: 'ended' })
    expect(toMicStatus({ kind: 'healing', fault: 'no-frames', needsTap: false, everLive: true, err: 'NotAllowedError' })).toMatchObject({ reason: 'denied' })
  })
  it('analyserAllZero', () => {
    const hold = { buf: null as Float32Array<ArrayBuffer> | null }
    expect(analyserAllZero({ fftSize: 4 }, hold)).toBeNull()
    expect(analyserAllZero({ fftSize: 4, getFloatTimeDomainData: b => b.fill(0) }, hold)).toBe(true)
    expect(analyserAllZero({ fftSize: 4, getFloatTimeDomainData: b => { b[2] = 0.01 } }, hold)).toBe(false)
  })
})
