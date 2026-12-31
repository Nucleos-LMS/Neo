import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

// The home VM tab's keyboard and two-way clipboard (Avery:
// "Also need keyboard and copy and paste bi directionally with
// vm" / "All controllable by browser session pane"). A fake fetch plays the
// server: it lists one VM, serves frames, records inputs and answers
// clip_get from a fake VM clipboard.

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
let vmClip = ''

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
    const b = JSON.parse(String(init?.body))
    inputs.push(b)
    if (b.kind === 'clip_set') vmClip = b.text
    if (b.kind === 'clip_get') {
      if (b.copy) vmClip = 'copied in the VM'
      return Promise.resolve(new Response(JSON.stringify({ ok: true, text: vmClip })))
    }
    return Promise.resolve(new Response(JSON.stringify({ ok: true })))
  }
  return Promise.resolve(new Response(JSON.stringify({ ok: true, devices: [] })))
}

beforeEach(() => {
  localStorage.clear()
  inputs = []
  vmClip = ''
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


function before(el: Element, inputType: string, data: string | null = null) {
  const ev = new InputEvent('beforeinput', { inputType, data, bubbles: true, cancelable: true })
  fireEvent(el, ev)
  return ev
}

function stubClipboard(c: Partial<Clipboard>) {
  Object.defineProperty(navigator, 'clipboard', { value: c, configurable: true })
}

afterEach(() => {
  Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true })
})

const kbInput = () => screen.getByTestId('home-vm-kb') as HTMLInputElement

it('the toolbar Keyboard button raises the keyboard; a tap on the screen does not', async () => {
  const img = await openVm()
  const kb = kbInput()
  expect(kb.inputMode).toBe('text')
  expect(kb.getAttribute('enterkeyhint')).toBe('send')
  expect(kb.getAttribute('autocapitalize')).toBe('off')
  expect(kb.hasAttribute('data-pane-kb')).toBe(true)
  press(img, 'pointerDown', 100, 100, { pointerType: 'touch' })
  press(img, 'pointerUp', 100, 100, { pointerType: 'touch' })
  await waitFor(() => expect(inputs).toHaveLength(1))
  expect(document.activeElement).not.toBe(kb)
  fireEvent.click(screen.getByTestId('pane-keyboard'))
  expect(document.activeElement).toBe(kb)
})

it('maps beforeinput: text is typed, delete is Backspace, a line break is Enter', async () => {
  await openVm()
  const kb = kbInput()
  fireEvent.click(screen.getByTestId('pane-keyboard'))
  expect(before(kb, 'insertText', 'hi').defaultPrevented).toBe(true)
  await waitFor(() => expect(inputs).toEqual([{ kind: 'type', text: 'hi' }]))
  before(kb, 'deleteContentBackward')
  before(kb, 'insertLineBreak')
  await waitFor(() => expect(inputs).toHaveLength(3))
  expect(inputs[1]).toEqual({ kind: 'key', key: 'Backspace', mods: [] })
  expect(inputs[2]).toEqual({ kind: 'key', key: 'Enter', mods: [] })
  // An IME composition goes as its final text, once.
  fireEvent.compositionStart(kb)
  before(kb, 'insertCompositionText', 'に')
  fireEvent.input(kb, { target: { value: 'に' } })
  fireEvent.compositionEnd(kb, { data: 'にほん' })
  await waitFor(() => expect(inputs).toHaveLength(4))
  expect(inputs[3]).toEqual({ kind: 'type', text: 'にほん' })
})

it('sticky Ctrl from the key strip rides the next character, key or tap, then lets go', async () => {
  const img = await openVm()
  const kb = kbInput()
  const ctrl = screen.getByRole('button', { name: 'Ctrl' })
  fireEvent.click(ctrl)
  expect(ctrl.getAttribute('aria-pressed')).toBe('true')
  before(kb, 'insertText', 'l')
  await waitFor(() => expect(inputs).toEqual([{ kind: 'key', key: 'l', mods: ['ctrl'] }]))
  expect(ctrl.getAttribute('aria-pressed')).toBe('false')
  before(kb, 'insertText', 'x')
  await waitFor(() => expect(inputs[1]).toEqual({ kind: 'type', text: 'x' }))
  // Ctrl + an arrow from the strip; Alt + a tap
  fireEvent.click(ctrl)
  fireEvent.click(screen.getByRole('button', { name: 'Left' }))
  await waitFor(() => expect(inputs[2]).toEqual({ kind: 'key', key: 'ArrowLeft', mods: ['ctrl'] }))
  fireEvent.click(screen.getByRole('button', { name: 'Alt' }))
  press(img, 'pointerDown', 100, 100)
  press(img, 'pointerUp', 100, 100)
  await waitFor(() => expect(inputs[3]).toMatchObject({ kind: 'click', mods: ['alt'] }))
  fireEvent.click(screen.getByRole('button', { name: 'Esc' }))
  fireEvent.click(screen.getByRole('button', { name: 'Tab' }))
  fireEvent.click(screen.getByRole('button', { name: 'Enter' }))
  await waitFor(() => expect(inputs).toHaveLength(7))
  expect(inputs.slice(4).map(i => i.key)).toEqual(['Escape', 'Tab', 'Enter'])
  expect(inputs.slice(4).every(i => (i.mods as string[]).length === 0)).toBe(true)
})

it('wider keys: F5, Insert and a punctuation chord go as keys', async () => {
  await openVm()
  const kb = kbInput()
  fireEvent.keyDown(kb, { key: 'F5' })
  fireEvent.keyDown(kb, { key: 'Insert' })
  fireEvent.keyDown(kb, { key: '/', ctrlKey: true })
  await waitFor(() => expect(inputs).toHaveLength(3))
  expect(inputs).toEqual([
    { kind: 'key', key: 'F5', mods: [] },
    { kind: 'key', key: 'Insert', mods: [] },
    { kind: 'key', key: '/', mods: ['ctrl'] },
  ])
})

it('Paste to VM puts this device clipboard on the VM clipboard and presses ctrl+v there', async () => {
  const log = vi.spyOn(console, 'log')
  stubClipboard({ readText: vi.fn(async () => 'p4ss word\n') })
  await openVm()
  fireEvent.click(screen.getByTestId('pane-vm-paste'))
  await waitFor(() => expect(inputs).toEqual([{ kind: 'clip_set', text: 'p4ss word', paste: true }]))
  // Shift: set the VM's clipboard only
  fireEvent.click(screen.getByTestId('pane-vm-paste'), { shiftKey: true })
  await waitFor(() => expect(inputs[1]).toEqual({ kind: 'clip_set', text: 'p4ss word', paste: false }))
  // Cmd/Ctrl+V in the VM: the browser's paste event goes the same way
  const kb = kbInput()
  fireEvent.keyDown(kb, { key: 'v', metaKey: true })
  fireEvent.paste(kb, { clipboardData: { getData: () => 'from the keys' } })
  await waitFor(() => expect(inputs[2]).toEqual({ kind: 'clip_set', text: 'from the keys', paste: true }))
  expect(inputs).toHaveLength(3)
  expect(log.mock.calls.flat().map(String).join(' ')).not.toContain('p4ss')
  expect(document.body.textContent).not.toContain('p4ss')
})

it('Paste falls back to a visible field when the clipboard cannot be read', async () => {
  stubClipboard({ readText: vi.fn(async () => Promise.reject(new Error('denied'))) })
  await openVm()
  fireEvent.click(screen.getByTestId('pane-vm-paste'))
  const field = (await screen.findByTestId('pane-paste-field')) as HTMLInputElement
  expect(field.getAttribute('aria-label')).toBe('Paste into the home VM')
  fireEvent.paste(field, { clipboardData: { getData: () => 'long-pressed' } })
  await waitFor(() => expect(inputs).toEqual([{ kind: 'clip_set', text: 'long-pressed', paste: true }]))
})

class FakeItem {
  items: Record<string, Promise<Blob>>
  constructor(items: Record<string, Promise<Blob>>) {
    this.items = items
  }
}

it('Copy from VM: ctrl+c in the VM, then its clipboard written here inside the tap', async () => {
  const written: Promise<string>[] = []
  const write = vi.fn((items: FakeItem[]) => {
    written.push(items[0].items['text/plain'].then(b => b.text()))
    return Promise.resolve()
  })
  vi.stubGlobal('ClipboardItem', FakeItem)
  stubClipboard({ write } as unknown as Clipboard)
  await openVm()
  fireEvent.click(screen.getByTestId('pane-vm-copy'))
  // the write started synchronously, in the gesture
  expect(write).toHaveBeenCalledTimes(1)
  expect(await written[0]).toBe('copied in the VM')
  expect(inputs).toEqual([{ kind: 'clip_get', copy: true, cut: false }])
  await screen.findByText(/Copied 16 characters from the VM/)
  // Ctrl/Cmd+C and +X on the keyboard do the same
  const kb = kbInput()
  fireEvent.keyDown(kb, { key: 'c', ctrlKey: true })
  fireEvent.keyDown(kb, { key: 'x', metaKey: true })
  await waitFor(() => expect(inputs).toHaveLength(3))
  expect(inputs[1]).toEqual({ kind: 'clip_get', copy: true, cut: false })
  expect(inputs[2]).toEqual({ kind: 'clip_get', copy: true, cut: true })
  expect(write).toHaveBeenCalledTimes(3)
})

it('Copy falls back to the pane copy bar when the browser will not write', async () => {
  stubClipboard({
    write: vi.fn(async () => Promise.reject(new Error('no'))),
    writeText: vi.fn(async () => Promise.reject(new Error('no'))),
  } as unknown as Clipboard)
  vi.stubGlobal('ClipboardItem', FakeItem)
  await openVm()
  fireEvent.click(screen.getByTestId('pane-vm-copy'))
  const bar = await screen.findByTestId('pane-copy-bar')
  expect(bar.textContent).toContain('Copied in the VM (16 characters)')
  expect(bar.textContent).not.toContain('copied in the VM')
  expect(screen.getByTestId('pane-copy-to-device')).toBeTruthy()
})

it('the page toolbar drives the VM while its tab is active', async () => {
  await openVm()
  expect(screen.queryByRole('button', { name: 'Zoom in' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Sign in from vault' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Back' }))
  fireEvent.click(screen.getByRole('button', { name: 'Forward' }))
  fireEvent.click(screen.getByRole('button', { name: 'Reload' }))
  const addr = screen.getByRole('textbox', { name: 'Open a URL in the home VM' })
  fireEvent.change(addr, { target: { value: 'example.org/x' } })
  fireEvent.submit(addr.closest('form')!)
  await waitFor(() => expect(inputs).toHaveLength(4))
  expect(inputs).toEqual([
    { kind: 'key', key: 'ArrowLeft', mods: ['alt'] },
    { kind: 'key', key: 'ArrowRight', mods: ['alt'] },
    { kind: 'key', key: 'F5', mods: [] },
    { kind: 'open', url: 'https://example.org/x' },
  ])
  // back on the page tab the toolbar is the page's again
  fireEvent.click(screen.getByRole('tab', { name: 'example.com' }))
  expect(screen.getByRole('button', { name: 'Zoom in' })).toBeTruthy()
  expect(screen.queryByTestId('pane-vm-paste')).toBeNull()
})
