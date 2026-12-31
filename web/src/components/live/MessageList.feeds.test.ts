import { expect, it } from 'vitest'
import { withoutRecordingFrames } from './MessageList'

it('a "Files from this turn" message of only progress feeds does not render', () => {
  const body = [
    '📎 Files from this turn:',
    '[progress-job-sweep.json](/api/tasks/7/attachments/progress-job-sweep.json)',
    '[progress-job-build.json](/api/tasks/7/attachments/progress-job-build.json)',
  ].join('\n\n')
  expect(withoutRecordingFrames(body)).toBeNull()
})

it('real files next to a feed still show; only the feed link goes', () => {
  const body = [
    '📎 Files from this turn:',
    '[progress-job-sweep.json](/api/tasks/7/attachments/progress-job-sweep.json)',
    '[report.csv](/api/tasks/7/attachments/report.csv)',
  ].join('\n\n')
  const out = withoutRecordingFrames(body)
  expect(out).toContain('report.csv')
  expect(out).not.toContain('progress-job-sweep.json')
})

it('prose that merely mentions a feed is left alone', () => {
  const body = 'The card reads progress-job-sweep.json every 10s.'
  expect(withoutRecordingFrames(body)).toBe(body)
})
