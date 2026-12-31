import { describe, it, expect, beforeEach } from 'vitest'
import {
  newAlerts, alertSpeech, firstSentence, alertsEnabled, shouldPollAlerts,
  threadAlertsSetting, cacheThreadAlertsSetting, ALERT_ID_PREFIX,
} from './threadAlerts'
import type { NotificationRow } from './api'

const row = (id: number, task_number: number | null, kind = 'reply', body = 'The build passed. Details below.', title = 'iOS app'): NotificationRow => ({
  id, user_email: 'avery@org7.example', kind, title, body, url: `/app/tasks/${task_number}`,
  task_number, channels: [], created_at: 0, read_at: null,
})

describe('newAlerts', () => {
  it('first look only sets the baseline', () => {
    const r = newAlerts([row(5, 3741), row(4, 3742)], { sinceId: null, current: 1 })
    expect(r.alerts).toEqual([])
    expect(r.maxId).toBe(5)
  })
  it('announces new rows from OTHER threads only', () => {
    const r = newAlerts([row(7, 3741), row(6, 3700), row(5, 3742)], { sinceId: 5, current: 3700 })
    expect(r.alerts.map(a => a.id)).toEqual([`${ALERT_ID_PREFIX}3741-7`])
    expect(r.alerts[0].text).toBe('New in task 3741, iOS app: The build passed. Say go to task 3741.')
    expect(r.maxId).toBe(7)
  })
  it('collapses one thread to one alert; a card outranks a reply', () => {
    const r = newAlerts(
      [row(9, 3741), row(8, 3741, 'approval', 'A email card is waiting', 'Needs your review: iOS app'), row(7, 3741)],
      { sinceId: 1, current: 1 },
    )
    expect(r.alerts).toHaveLength(1)
    expect(r.alerts[0].text).toBe('New in task 3741, iOS app: a card is waiting for you. Say go to task 3741.')
  })
  it('skips mentions, task-less and already-read rows', () => {
    const read = { ...row(9, 3741), read_at: 123 }
    const r = newAlerts([read, row(8, 3742, 'mention'), row(7, null)], { sinceId: 1, current: 1 })
    expect(r.alerts).toEqual([])
  })
  it('alert ids are voice-say lines (never move card focus)', () => {
    expect(ALERT_ID_PREFIX.startsWith('voice-say-')).toBe(true)
  })
})

describe('speech helpers', () => {
  it('firstSentence strips markdown and caps', () => {
    expect(firstSentence('**Done.** [link](http://x) more')).toBe('Done.')
    expect(firstSentence('no punctuation here')).toBe('no punctuation here')
    expect(firstSentence('a '.repeat(200)).length).toBeLessThanOrEqual(141)
  })
  it('alertSpeech without a body', () => {
    expect(alertSpeech({ kind: 'reply', title: '', body: '', task_number: 9 })).toBe('New in task 9. Say go to task 9.')
  })
})

describe('the setting', () => {
  beforeEach(() => localStorage.clear())
  it('defaults ON; only explicit false is off', () => {
    expect(alertsEnabled(undefined)).toBe(true)
    expect(alertsEnabled(null)).toBe(true)
    expect(alertsEnabled(true)).toBe(true)
    expect(alertsEnabled(false)).toBe(false)
    expect(threadAlertsSetting()).toBe(true)
  })
  it('round-trips through the cache', () => {
    cacheThreadAlertsSetting(false)
    expect(threadAlertsSetting()).toBe(false)
    cacheThreadAlertsSetting(true)
    expect(threadAlertsSetting()).toBe(true)
    cacheThreadAlertsSetting(undefined)
    expect(threadAlertsSetting()).toBe(true)
  })
  it('polls only while hands-free runs AND the setting is on', () => {
    expect(shouldPollAlerts({ active: true, setting: true })).toBe(true)
    expect(shouldPollAlerts({ active: true, setting: false })).toBe(false)
    expect(shouldPollAlerts({ active: false, setting: true })).toBe(false)
  })
})
