import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

// Avery: "make browser cards and session browsers also have option
// to open in external device browser like out of Neo". The card opens the
// page the shown frame was on, in the device's own browser.

vi.mock('../../lib/openExternal', () => ({ openExternal: vi.fn() }))
import { openExternal } from '../../lib/openExternal'
import { BrowserRunCard, frameUrl } from './BrowserRunCard'
import { _resetRunStates } from '../../lib/runState'

const NOW = Date.now()
let manifest: Record<string, unknown> = {}

beforeEach(() => {
  _resetRunStates()
  vi.mocked(openExternal).mockClear()
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const u = String(url)
    if (u.includes('/browser-runs/'))
      return new Response(JSON.stringify({ run: 'r1', state: 'live', frames: 2, age_secs: 1 }), { status: 200 })
    if (u.includes('bw_r1.json')) return new Response(JSON.stringify(manifest), { status: 200 })
    return new Response('', { status: 404 })
  }))
})
afterEach(() => { cleanup(); _resetRunStates(); vi.unstubAllGlobals() })

const META = { type: 'browser', run: 'r1', manifest: 'bw_r1.json', title: 'Remote browser' }

it('frameUrl: nearest frame at or before idx wins, then the manifest url, http(s) only', () => {
  const f = [{ n: 'a', t: 1, u: 'https://a.com/1' }, { n: 'b', t: 2 }, { n: 'c', t: 3, u: 'https://a.com/3' }]
  expect(frameUrl(f, 1)).toBe('https://a.com/1')
  expect(frameUrl(f, 2)).toBe('https://a.com/3')
  expect(frameUrl([{ n: 'a', t: 1 }], 0, 'https://m.com/')).toBe('https://m.com/')
  expect(frameUrl([{ n: 'a', t: 1 }], 0, null)).toBeNull()
  expect(frameUrl([{ n: 'a', t: 1, u: 'javascript:alert(1)' }], 0)).toBeNull()
})

it('a live card offers "Open in browser" for the shown frame and hands it to the OS browser', async () => {
  manifest = {
    run: 'r1', live: true, started_at: NOW - 5000, updated_at: NOW,
    frames: [{ n: 'bw_r1_00001.jpg', t: NOW - 4000, u: 'https://x.com/one' },
             { n: 'bw_r1_00002.jpg', t: NOW - 1000, u: 'https://x.com/two' }],
    url: 'https://x.com/two',
  }
  render(<BrowserRunCard taskNumber={1} meta={META} />)
  // Live opens the player; the button lives in its controls row.
  await waitFor(() => expect(screen.getByAltText('Browser frame 2')).toBeTruthy())
  fireEvent.click(screen.getByRole('button', { name: 'Open in your browser' }))
  expect(openExternal).toHaveBeenCalledWith('https://x.com/two')
})

it('an old recording with no page addresses shows no button', async () => {
  manifest = { run: 'r1', live: true, started_at: NOW - 5000, updated_at: NOW,
               frames: [{ n: 'bw_r1_00001.jpg', t: NOW - 1000 }] }
  render(<BrowserRunCard taskNumber={1} meta={META} />)
  await waitFor(() => expect(screen.getByAltText('Browser frame 1')).toBeTruthy())
  expect(screen.queryByRole('button', { name: 'Open in your browser' })).toBeNull()
})
