import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

// Upload INTO the right-pane browser (user sweep, #3: "You should
// be able to upload what gives?"). The server relays the page's file chooser
// as {t:'file_chooser'}; the pane offers "Choose file" on THIS device and
// sends the picked bytes back as {t:'files'}. Same harness as the copy test.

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

import { BrowserPane, fileToBase64 } from './BrowserPane'
import { closeBrowserPane } from '../../lib/browserPane'

class FakeWS {
  static last: FakeWS | null = null
  static OPEN = 1
  readyState = 1
  sent: Record<string, unknown>[] = []
  onopen: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  constructor() {
    FakeWS.last = this
  }
  send(s: string) {
    this.sent.push(JSON.parse(s))
  }
  close() {}
  emit(m: Record<string, unknown>) {
    act(() => this.onmessage?.({ data: JSON.stringify(m) }))
  }
}

beforeEach(() => {
  localStorage.clear()
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true, devices: [] }))))
})
afterEach(() => {
  act(() => closeBrowserPane())
  cleanup()
  vi.unstubAllGlobals()
})

const URL_ = 'https://forms.example.com/apply'

function openPane() {
  render(<BrowserPane task={7} url={URL_} onClose={() => {}} />)
  const ws = FakeWS.last!
  ws.emit({ t: 'ready', where: 'server', device: '', url: URL_, control: 'you' })
  ws.emit({ t: 'frame', data: 'AAAA' })
  return ws
}

it('a file chooser in the page offers Choose file and sends the picked bytes', async () => {
  const ws = openPane()
  expect(screen.queryByTestId('pane-file-bar')).toBeNull()
  ws.emit({ t: 'file_chooser', multiple: false, max_bytes: 1024 })
  expect(screen.getByTestId('pane-file-bar').textContent).toContain('wants a file')
  const input = screen.getByTestId('pane-file-input') as HTMLInputElement
  const file = new File(['hello'], 'resume.pdf', { type: 'application/pdf' })
  fireEvent.change(input, { target: { files: [file] } })
  await waitFor(() => expect(ws.sent.some(m => m.t === 'files')).toBe(true))
  const msg = ws.sent.find(m => m.t === 'files')!
  expect(msg.files).toEqual([{ name: 'resume.pdf', mime: 'application/pdf', b64: btoa('hello') }])
  ws.emit({ t: 'files_result', ok: true, n: 1, names: ['resume.pdf'] })
  expect(screen.queryByTestId('pane-file-bar')).toBeNull()
})

it('a file over the cap is refused on the device, never sent', async () => {
  const ws = openPane()
  ws.emit({ t: 'file_chooser', multiple: true, max_bytes: 4 })
  const input = screen.getByTestId('pane-file-input') as HTMLInputElement
  fireEvent.change(input, { target: { files: [new File(['too big'], 'a.bin')] } })
  await waitFor(() => expect(screen.getByTestId('pane-file-bar').textContent).toContain('more than 10 MB'))
  expect(ws.sent.some(m => m.t === 'files')).toBe(false)
})

it('cancel tells the server and closes the prompt; a refusal keeps it up with the reason', async () => {
  const ws = openPane()
  ws.emit({ t: 'file_chooser', multiple: false })
  ws.emit({ t: 'files_result', ok: false, error: 'page_refused' })
  expect(screen.getByTestId('pane-file-bar').textContent).toContain('did not take the file')
  fireEvent.click(screen.getByTestId('pane-file-cancel'))
  expect(ws.sent.some(m => m.t === 'files_cancel')).toBe(true)
  expect(screen.queryByTestId('pane-file-bar')).toBeNull()
})

it('fileToBase64 encodes binary bytes exactly', async () => {
  const bytes = new Uint8Array([0, 255, 128, 10])
  expect(await fileToBase64(new Blob([bytes]))).toBe('AP+ACg==')
})
