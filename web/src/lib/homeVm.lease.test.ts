import { describe, expect, it } from 'vitest'
import { leaseText } from './homeVm'

describe('leaseText', () => {
  it('names the holding task, why, time left and the queue', () => {
    expect(leaseText({ device_id: 'd', lease: { task: 4259, why: 'photos sign-in', expires_in: 480 },
      queue: [{ task: 4227 }] })).toBe('In use by task 4259 (photos sign-in) · 8m left · 1 waiting')
  })
  it('is empty when nobody holds the VM', () => {
    expect(leaseText({ device_id: 'd', lease: null, queue: [] })).toBe('')
    expect(leaseText(null)).toBe('')
  })
})
