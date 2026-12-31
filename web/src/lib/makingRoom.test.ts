import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { postMessage, ROOM_GIVE_UP_MS, ROOM_RETRY_MS } from './api'

const reply = (status: number, body: unknown) => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' } })
const busy = () => reply(507, { ok: false, error: 'making_room', detail: 'Making room.' })
const files = [new File(['x'], 'a.txt')]
const fetcher = vi.fn()

beforeEach(() => { vi.useFakeTimers(); fetcher.mockReset(); vi.stubGlobal('fetch', fetcher) })
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals() })

it('sends the same files again by itself until there is room', async () => {
  fetcher.mockImplementationOnce(async () => busy()).mockImplementationOnce(async () => busy())
    .mockImplementationOnce(async () => reply(200, { ok: true, message_id: 7 }))
  const said: string[] = []
  const sent = postMessage(1, 'hi', { files, onMakingRoom: t => said.push(t) })
  await vi.advanceTimersByTimeAsync(2 * ROOM_RETRY_MS + 100)
  expect((await sent).message_id).toBe(7)
  expect(said).toEqual(['Making room.', 'Making room.'])
  expect(fetcher).toHaveBeenCalledTimes(3)
  expect((fetcher.mock.calls[2][1].body as FormData).getAll('files')).toHaveLength(1)
})

it('a refusal is not repeated', async () => {
  fetcher.mockImplementation(async () => reply(507, {
    ok: false, error: 'server_low_on_space', detail: '1 GB is free.' }))
  await expect(postMessage(1, 'hi', { files })).rejects.toThrow('1 GB is free.')
  expect(fetcher).toHaveBeenCalledTimes(1)
})

it('gives up in the end', async () => {
  fetcher.mockImplementation(async () => busy())
  const sent = postMessage(1, 'hi', { files })
  const end = expect(sent).rejects.toThrow(/still making room.*NOT sent/)
  await vi.advanceTimersByTimeAsync(ROOM_GIVE_UP_MS + 2 * ROOM_RETRY_MS)
  await end
  const n = fetcher.mock.calls.length
  await vi.advanceTimersByTimeAsync(ROOM_GIVE_UP_MS)
  expect(fetcher).toHaveBeenCalledTimes(n)
})
