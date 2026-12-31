import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

// The home VM as a tab in the right-pane browser (Avery:
// "give me a way to control the vm in the same browser panes we already use
// like another tab"). A fake fetch plays the server: it lists one VM, serves
// JPEG frames and records inputs.

vi.mock('../../lib/api', () => ({
  listVault: vi.fn(async () => ({ provisioned: true, entries: [] })),
  revealVaultEntry: vi.fn(),
  fetchVaultOtp: vi.fn(),
  PANE_PIN_ID: 'pane',
}))
vi.mock('../../hooks/usePins', () => ({
  usePins: () => ({ pins: [], pin: vi.fn(), unpin: vi.fn(), isPinned: () => false, refresh: vi.fn() }),
  pinBrowserPane: vi.fn(async () => {}),
}))

import { BrowserPane } from './BrowserPane'
import { closeBrowserPane } from '../../lib/browserPane'

class FakeWS {
  static OPEN = 1
  readyState = 1
  onopen: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  send() {}
  close() {}
}

const DEV = 'paired-abc'
let inputs: Record<string, unknown>[] = []
let frames = 0
let listed: unknown[] = []

function fakeFetch(url: string, init?: RequestInit): Promise<Response> {
  if (url.includes('/api/devices/home-vm/list')) {
    return Promise.resolve(new Response(JSON.stringify({ vms: listed })))
  }
  if (url.includes(`/api/devices/${DEV}/vm/frame`)) {
    frames += 1
    if (frames > 1) return new Promise(r => setTimeout(() => r(new Response(null, { status: 204 })), 50))
    // A plain stand-in: jsdom's Blob and the fetch Response disagree.
    return Promise.resolve({
      status: 200,
      ok: true,
      headers: new Headers({ 'X-Frame-Seq': '1' }),
      blob: async () => new Blob(['jpeg'], { type: 'image/jpeg' }),
    } as unknown as Response)
  }
  if (url.includes(`/api/devices/${DEV}/vm/input`)) {
    inputs.push(JSON.parse(String(init?.body)))
    return Promise.resolve(new Response(JSON.stringify({ ok: true })))
  }
  return Promise.resolve(new Response(JSON.stringify({ ok: true, devices: [] })))
}

beforeEach(() => {
  localStorage.clear()
  inputs = []
  frames = 0
  listed = [{ device_id: DEV, label: 'Owners-MacBook-Air.local · owner', screen: [1440, 900] }]
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal('fetch', vi.fn(fakeFetch))
})
afterEach(() => {
  act(() => closeBrowserPane())
  cleanup()
  vi.unstubAllGlobals()
})

// jsdom's PointerEvent drops clientX/pointerId, so build the event by hand.
function press(
  el: Element,
  type: 'pointerDown' | 'pointerMove' | 'pointerUp' | 'pointerCancel',
  x: number,
  y: number,
  over: Record<string, unknown> = {},
) {
  const name = type.toLowerCase()
  const ev = new MouseEvent(name, { bubbles: true, cancelable: true, clientX: x, clientY: y, button: 0 })
  for (const [k, v] of Object.entries({ pointerId: 1, pointerType: 'mouse', isPrimary: true, ...over })) {
    Object.defineProperty(ev, k, { value: v })
  }
  fireEvent(el, ev)
}

async function openVm() {
  pane()
  fireEvent.click(await screen.findByTestId('pane-tab-home-vm'))
  const img = (await screen.findByAltText(/Home VM on/)) as HTMLImageElement
  img.getBoundingClientRect = () =>
    ({ top: 0, left: 0, width: 720, height: 450, right: 720, bottom: 450, x: 0, y: 0 }) as DOMRect
  return img
}

function pane() {
  return render(
    <MemoryRouter>
      <BrowserPane task={7} url="https://example.com/" onClose={() => {}} />
    </MemoryRouter>,
  )
}

it('offers a Home VM tab only when the requester owns a VM', async () => {
  listed = []
  pane()
  await act(async () => {})
  expect(screen.queryByTestId('pane-tab-home-vm')).toBeNull()
})

it('opens the VM as a tab, streams its screen and forwards clicks and typing', async () => {
  const log = vi.spyOn(console, 'log')
  const info = vi.spyOn(console, 'info')
  pane()
  const tab = await screen.findByTestId('pane-tab-home-vm')
  expect(tab.textContent).toBe('Home VM')
  fireEvent.click(tab)
  expect(tab.getAttribute('aria-selected')).toBe('true')
  const img = (await screen.findByAltText(/Home VM on/)) as HTMLImageElement
  // prod CSP is img-src 'self' data:, so a blob: frame renders blank
  expect(img.src.startsWith('data:')).toBe(true)

  // The frame is drawn at half size: a click at its centre lands at the VM's.
  img.getBoundingClientRect = () =>
    ({ top: 0, left: 0, width: 720, height: 450, right: 720, bottom: 450, x: 0, y: 0 }) as DOMRect
  press(img, 'pointerDown', 360, 225)
  press(img, 'pointerUp', 360, 225)
  await waitFor(() => expect(inputs[0]).toMatchObject({ kind: 'click', x: 720, y: 450, count: 1, button: 1 }))

  // A double-click lands as ONE double-click, never 1 + 2.
  press(img, 'pointerDown', 36, 45)
  press(img, 'pointerUp', 36, 45)
  press(img, 'pointerDown', 36, 45)
  press(img, 'pointerUp', 36, 45)
  await waitFor(() => expect(inputs).toHaveLength(2))
  expect(inputs[1]).toMatchObject({ kind: 'click', x: 72, y: 90, count: 2 })
  inputs.splice(0)

  // Plain text is batched into one type; Enter goes as a key, after it.
  const kb = screen.getByTestId('home-vm-kb') as HTMLInputElement
  fireEvent.input(kb, { target: { value: 'hunter2' } })
  fireEvent.keyDown(kb, { key: 'Enter' })
  await waitFor(() => expect(inputs).toHaveLength(2))
  expect(inputs[0]).toEqual({ kind: 'type', text: 'hunter2' })
  expect(inputs[1]).toMatchObject({ kind: 'key', key: 'Enter' })

  // Typed text never reaches the console or the visible pane.
  const said = [...log.mock.calls, ...info.mock.calls].flat().map(String).join(' ')
  expect(said).not.toContain('hunter2')
  expect(document.body.textContent).not.toContain('hunter2')
  expect(screen.getByText(/never logged/)).toBeTruthy()
})

it('goes back to the page from the strip', async () => {
  pane()
  fireEvent.click(await screen.findByTestId('pane-tab-home-vm'))
  await screen.findByTestId('home-vm')
  fireEvent.click(screen.getByRole('tab', { name: 'example.com' }))
  expect(screen.queryByTestId('home-vm')).toBeNull()
  expect(screen.getByTestId('pane-frame')).toBeTruthy()
})

// Long press (Avery: "a long press here translate into a long press
// on vm, using its mouse io").
it('a long press holds the VM button: down, moves, up, and no click', async () => {
  const img = await openVm()
  vi.useFakeTimers({ shouldAdvanceTime: true })
  try {
    press(img, 'pointerDown', 100, 100, { pointerType: 'touch' })
    await act(async () => {
      vi.advanceTimersByTime(500)
    })
    expect(screen.getByTestId('home-vm-hold')).toBeTruthy()
    press(img, 'pointerMove', 150, 120, { pointerType: 'touch' })
    await act(async () => {
      vi.advanceTimersByTime(100)
    })
    press(img, 'pointerMove', 200, 140, { pointerType: 'touch' })
    await act(async () => {
      vi.advanceTimersByTime(100)
    })
    press(img, 'pointerUp', 200, 140, { pointerType: 'touch' })
    await act(async () => {
      vi.advanceTimersByTime(1000)
    })
  } finally {
    vi.useRealTimers()
  }
  await waitFor(() => expect(inputs.at(-1)).toMatchObject({ kind: 'up', x: 400, y: 280 }))
  expect(inputs[0]).toMatchObject({ kind: 'down', x: 200, y: 200 })
  const kinds = inputs.map(i => i.kind)
  expect(kinds).toContain('move')
  expect(kinds.indexOf('move')).toBeGreaterThan(0)
  expect(kinds).not.toContain('click')
  expect(kinds).not.toContain('drag')
  expect(screen.queryByTestId('home-vm-hold')).toBeNull()
})

it('a quick tap is still exactly one click', async () => {
  const img = await openVm()
  press(img, 'pointerDown', 100, 100, { pointerType: 'touch' })
  press(img, 'pointerUp', 100, 100, { pointerType: 'touch' })
  await waitFor(() => expect(inputs).toHaveLength(1))
  await new Promise(r => setTimeout(r, 600))
  expect(inputs).toEqual([expect.objectContaining({ kind: 'click', x: 200, y: 200, count: 1, button: 1 })])
})

it('a cancelled hold still lets go of the VM button', async () => {
  const img = await openVm()
  press(img, 'pointerDown', 100, 100, { pointerType: 'touch' })
  await new Promise(r => setTimeout(r, 550))
  await waitFor(() => expect(inputs[0]).toMatchObject({ kind: 'down' }))
  press(img, 'pointerCancel', 100, 100, { pointerType: 'touch' })
  await waitFor(() => expect(inputs.at(-1)).toMatchObject({ kind: 'up', x: 200, y: 200 }))
  expect(inputs.map(i => i.kind)).toEqual(['down', 'up'])
})

it('leaving the tab mid-hold lets go of the VM button', async () => {
  const img = await openVm()
  press(img, 'pointerDown', 100, 100)
  await new Promise(r => setTimeout(r, 550))
  await waitFor(() => expect(inputs[0]).toMatchObject({ kind: 'down' }))
  fireEvent.click(screen.getByRole('tab', { name: 'example.com' }))
  await waitFor(() => expect(inputs.at(-1)).toMatchObject({ kind: 'up' }))
})

it('the frame suppresses the phone long-press menu', async () => {
  const img = await openVm()
  expect(img.style.touchAction).toBe('none')
  expect(img.style.userSelect).toBe('none')
})
