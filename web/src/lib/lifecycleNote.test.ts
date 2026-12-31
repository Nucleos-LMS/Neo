import { describe, expect, it } from 'vitest'
import { lifecycleNote } from './api'

describe('lifecycleNote', () => {
  it('says nothing when nothing goes on', () => {
    expect(lifecycleNote({ ok: true, stopped: { clocks: {} } })).toBe('')
    expect(lifecycleNote(undefined)).toBe('')
  })
  it('names work that may run and posts that will go out', () => {
    expect(lifecycleNote({ stopped: { not_stopped: 'May run.', still_queued: '2 posts.' } }))
      .toBe('May run.\n\n2 posts.')
    expect(lifecycleNote({ purged: { still_queued: '1 post.' } })).toBe('1 post.')
  })
  it('names each thread when there are many', () => {
    expect(lifecycleNote({
      not_stopped: { 1: 'May run.' }, still_queued: { 2: '2 posts.' },
      failed: { 3: 'It may still be running.', 4: 'no such task' },
    })).toBe('#1: May run.\n#3: It may still be running.\n#2: 2 posts.')
  })
})
