import { describe, expect, it } from 'vitest'
import { releaseFixPrompt } from './NeoUpdatesPane'

describe('releaseFixPrompt', () => {
  it('carries the refusal, the files and the commit into the new thread', () => {
    const p = releaseFixPrompt({
      id: 'cut-beta-20261120T072215Z-1064', action: 'cut-beta', state: 'refused',
      sha: '265b706908abc', summary: 'Build refused: the leak gate found 20 hits.',
      blocked_files: [{ file: 'neo/domain/app_actions.py', hits: 10 }, { file: 'x.py', hits: 1 }],
    }, '2026.11.17.1')
    expect(p).toContain('cut-beta-20261120T072215Z-1064')
    expect(p).toContain('Build refused: the leak gate found 20 hits.')
    expect(p).toContain('- neo/domain/app_actions.py (10 hits)')
    expect(p).toContain('- x.py (1 hit)')
    expect(p).toContain('265b706908abc')
    expect(p).toContain('2026.11.17.1')
    expect(p).toMatch(/already fixes this/)
  })
  it('says publish for a failed publish and survives a job with no reason', () => {
    const p = releaseFixPrompt({ id: 'publish-stable-1', action: 'publish-stable', state: 'failed' }, null)
    expect(p).toContain('Neo publish publish-stable-1')
    expect(p).toContain('no reason was recorded')
    expect(p).not.toContain('Blocked files')
  })
})
