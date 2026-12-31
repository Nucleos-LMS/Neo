import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

// The home VM viewer must never sit on a still frame in silence, looking
// frozen while the VM itself is fine.
// A long-poll that never settles (a dead connection after sleep / a network
// change / a VM restart under it) or a server that keeps answering 204 with
// no new frame used to leave the last image up forever with no sign and no
// retry. These tests play that server and drive the clock.

import { HomeVmView } from './HomeVmView'
import { fetchWithin, VM_STALE_MS, VM_LOST_MS, VM_FRAME_TIMEOUT_MS, VM_INPUT_TIMEOUT_MS } from '../../lib/vmStream'
import { vmInput } from '../../lib/homeVm'

const DEV = 'paired-abc'
const vm = { device_id: DEV, label: 'Owners-MacBook-Air.local · owner', screen: [1440, 900] as [number, number] }

type Mode = 'live' | 'hang' | 'nochange' | 'down'
let mode: Mode = 'live'
let seq = 0
let frameCalls: string[] = []
let aborted = 0

function jpeg(s: number): Response {
  return {
    status: 200,
    ok: true,
    headers: new Headers({ 'X-Frame-Seq': String(s) }),
    blob: async () => new Blob([`jpeg-${s}`], { type: 'image/jpeg' }),
  } as unknown as Response
}

function fakeFetch(url: string, init?: RequestInit): Promise<Response> {
  if (url.includes('/api/vm/leases')) return Promise.resolve(new Response(JSON.stringify({ vms: [] })))
  if (url.includes(`/api/devices/${DEV}/vm/frame`)) {
    frameCalls.push(url)
    const sig = init?.signal
    if (mode === 'hang') {
      // A dead connection: the request never settles unless aborted.
      return new Promise((_, reject) => {
        sig?.addEventListener('abort', () => {
          aborted += 1
          reject(new DOMException('Aborted', 'AbortError'))
        })
      })
    }
    if (mode === 'down') return Promise.reject(new TypeError('Failed to fetch'))
    const after = Number(new URL(url, 'http://x').searchParams.get('after') || '0')
    if (mode === 'nochange') {
      // The server's frame thread is wedged: 204s, seq never moves.
      return new Promise(r => setTimeout(() => r(new Response(null, { status: 204, headers: { 'X-Frame-Seq': String(seq) } })), 200))
    }
    seq = Math.max(seq, after) + 1
    return new Promise(r => setTimeout(() => r(jpeg(seq)), 100))
  }
  if (url.includes(`/api/devices/${DEV}/vm/input`)) return Promise.resolve(new Response(JSON.stringify({ ok: true })))
  return Promise.resolve(new Response('{}'))
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: false, toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
  mode = 'live'
  seq = 0
  frameCalls = []
  aborted = 0
  vi.stubGlobal('fetch', vi.fn(fakeFetch))
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

async function tick(ms: number) {
  // advance in small steps so the frame loop's awaits interleave
  const step = 100
  for (let t = 0; t < ms; t += step) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(Math.min(step, ms - t))
    })
  }
}

async function liveView() {
  render(<HomeVmView vm={vm} />)
  await tick(600)
  expect(screen.getByAltText(/Home VM on/)).toBeTruthy()
  expect(screen.queryByTestId('home-vm-stream-state')).toBeNull()
}

it('a hung long-poll is noticed, shown, and the viewer reconnects by itself', async () => {
  await liveView()
  mode = 'hang'
  const before = frameCalls.length
  await tick(VM_STALE_MS + 500)
  // the user SEES that the picture is not live
  const banner = screen.getByTestId('home-vm-stream-state')
  expect(banner.textContent).toMatch(/Reconnecting/i)
  // the hung request was abandoned and a fresh one started from seq 0
  expect(aborted).toBeGreaterThanOrEqual(1)
  expect(frameCalls.length).toBeGreaterThan(before)
  expect(frameCalls[frameCalls.length - 1]).toMatch(/after=0\b/)
  // the connection comes back: frames flow, the banner goes, no click needed
  mode = 'live'
  await tick(VM_FRAME_TIMEOUT_MS + VM_STALE_MS)
  expect(screen.queryByTestId('home-vm-stream-state')).toBeNull()
})

it('a server answering 204 forever (no new frame) is a stale stream, not a live one', async () => {
  await liveView()
  mode = 'nochange'
  await tick(VM_STALE_MS + 500)
  expect(screen.getByTestId('home-vm-stream-state').textContent).toMatch(/Reconnecting/i)
  mode = 'live'
  await tick(VM_STALE_MS + 1500)
  expect(screen.queryByTestId('home-vm-stream-state')).toBeNull()
})

it('after VM_LOST_MS it says the connection is lost and offers Reconnect, which works', async () => {
  await liveView()
  mode = 'down'
  await tick(VM_LOST_MS + 1000)
  const banner = screen.getByTestId('home-vm-stream-state')
  expect(banner.textContent).toMatch(/lost/i)
  const btn = screen.getByRole('button', { name: /Reconnect/i })
  mode = 'live'
  const n = frameCalls.length
  fireEvent.click(btn)
  await tick(800)
  expect(frameCalls.length).toBeGreaterThan(n)
  expect(screen.queryByTestId('home-vm-stream-state')).toBeNull()
})

it('a VM restart (server seq reset, new frames from 1) reattaches without a reload', async () => {
  await liveView()
  // the server restarted its stream: seq goes back to a small number while
  // the viewer still asks for after=<old big seq>
  mode = 'nochange'
  await tick(VM_STALE_MS + 500)
  seq = 0
  mode = 'live'
  await tick(VM_STALE_MS + 1500)
  expect(screen.queryByTestId('home-vm-stream-state')).toBeNull()
  const img = screen.getByAltText(/Home VM on/) as HTMLImageElement
  expect(img.src).toMatch(/^data:/)
})

for (const [what, fire] of [
  ['coming back to the tab', () => document.dispatchEvent(new Event('visibilitychange'))],
  ['the network coming back', () => window.dispatchEvent(new Event('online'))],
] as const) {
  it(`${what} reconnects at once when the picture is stale`, async () => {
    await liveView()
    mode = 'hang'
    await tick(VM_STALE_MS - 3000) // stale enough to distrust, before the watch fires
    mode = 'live'
    const n = frameCalls.length
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => false })
    await act(async () => {
      fire()
    })
    await tick(400)
    expect(frameCalls.length).toBeGreaterThan(n)
    expect(frameCalls[n]).toMatch(/after=0\b/)
  })
}

it('fetchWithin gives up on a request that never settles', async () => {
  let gotAbort = false
  vi.stubGlobal(
    'fetch',
    vi.fn((_u: string, init?: RequestInit) =>
      new Promise((_, reject) =>
        init?.signal?.addEventListener('abort', () => {
          gotAbort = true
          reject(new DOMException('Aborted', 'AbortError'))
        }),
      ),
    ),
  )
  const p = fetchWithin('/api/devices/x/vm/frame?after=0', {}, VM_FRAME_TIMEOUT_MS)
  const caught = p.catch((e: Error) => e.name)
  await act(async () => {
    await vi.advanceTimersByTimeAsync(VM_FRAME_TIMEOUT_MS + 10)
  })
  expect(await caught).toBe('AbortError')
  expect(gotAbort).toBe(true)
})

it('a hung input does not swallow every click after it', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn((_u: string, init?: RequestInit) =>
      new Promise((_, reject) =>
        init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError'))),
      ),
    ),
  )
  const p = vmInput(DEV, { kind: 'click', x: 1, y: 1 })
  await act(async () => {
    await vi.advanceTimersByTimeAsync(VM_INPUT_TIMEOUT_MS + 10)
  })
  expect((await p).error).toMatch(/did not answer in time/)
})
