import { expect, it, vi } from 'vitest'
import { onTypeCodeRequest, requestTypeCode } from './vaultCodeBus'

it('one request reaches a listener once even over both transports', async () => {
  const handler = vi.fn(async () => ({ ok: true }))
  const off = onTypeCodeRequest(handler)
  const a = await requestTypeCode('78')
  expect(a.ok).toBe(true)
  await new Promise(r => setTimeout(r, 50))
  expect(handler).toHaveBeenCalledTimes(1)
  expect(handler).toHaveBeenCalledWith('78')
  off()
})

it('a deferring listener stands down when another window claimed it', async () => {
  const pane = vi.fn(async () => ({ ok: true }))
  const popout = vi.fn(async () => ({ ok: true }))
  const offA = onTypeCodeRequest(pane)
  const offB = onTypeCodeRequest(popout, { deferMs: 100 })
  await requestTypeCode('78')
  await new Promise(r => setTimeout(r, 250))
  expect(pane).toHaveBeenCalledTimes(1)
  expect(popout).not.toHaveBeenCalled()
  offA(); offB()
})
