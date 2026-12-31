import { describe, expect, it } from 'vitest'
import type { NeoInstallProgress, NeoUpdates } from '../../lib/api'
import {
  RESTART_GIVE_UP_MS, expectOffline, fmtDuration, fmtLocal, fmtRel, fmtSpan, installActive, installView,
  restartLiveView, restartView, securityView, serverUpText, shownVersion, stepList,
} from './updateStatus'

// a fixed local "now": Fri Nov 20 2026 14:30 in the viewer's zone
const NOW = new Date(2026, 10, 20, 14, 30, 0).getTime()
const at = (h: number, m: number, s = 0, day = 20) => new Date(2026, 10, day, h, m, s).toISOString()

const STEPS = ['verifying', 'unpacking', 'venvs', 'draining', 'stopping', 'snapshot', 'migrating',
  'flipping', 'restarting', 'health', 'checking', 'downloading']

function data(progress: Partial<NeoInstallProgress> | null, state = 'idle', pending = false) {
  return {
    status: { state, progress: progress as NeoInstallProgress | null },
    pending_request: pending ? { action: 'install', requested_by: 'a@b.c', requested_at: NOW / 1000 } : null,
  } as unknown as Pick<NeoUpdates, 'status' | 'pending_request'>
}

describe('shownVersion', () => {
  it('names the release and keeps the build number', () => {
    expect(shownVersion('2026.12.28.1', '3.7')).toBe('Neo 3.7 (build 2026.12.28.1)')
    expect(shownVersion('2026.12.28.1', '3.7.1')).toBe('Neo 3.7.1 (build 2026.12.28.1)')
  })
  it('shows older records without a name as before', () => {
    expect(shownVersion('2026.11.09.1')).toBe('2026.11.09.1')
    expect(shownVersion('2026.11.09.1', null)).toBe('2026.11.09.1')
    expect(shownVersion(null, '3.7')).toBe('')
  })
  it('drops a name that does not look like one', () => {
    for (const bad of ['', '3', '3.7\n', '<b>3.7</b>', '2026.12.28.1', 7 as unknown as string]) {
      expect(shownVersion('2026.12.28.1', bad)).toBe('2026.12.28.1')
    }
  })
})

describe('time helpers', () => {
  it('formats in the viewer zone with Today/Yesterday', () => {
    expect(fmtLocal(at(14, 18), NOW)).toMatch(/^Today 2:18\s?PM$/)
    expect(fmtLocal(at(9, 2, 0, 19), NOW)).toMatch(/^Yesterday 9:02\s?AM$/)
    expect(fmtLocal(at(14, 18, 0, 17), NOW)).toMatch(/Nov 17/)
    expect(fmtLocal(null, NOW)).toBe('—')
  })
  it('relative and durations', () => {
    expect(fmtRel(at(14, 22), NOW)).toBe('8 min ago')
    expect(fmtRel(at(14, 29, 50), NOW)).toBe('just now')
    expect(fmtRel(NOW / 1000 - 3 * 3600, NOW)).toBe('3 h ago')
    expect(fmtDuration(42)).toBe('42s')
    expect(fmtDuration(69)).toBe('1m 9s')
    expect(fmtDuration(3720)).toBe('1h 2m')
    expect(fmtDuration(null)).toBe('')
    expect(fmtSpan(720)).toBe('12 min')
  })
})

describe('installView', () => {
  const running = {
    active: true, started_at: at(14, 28), step: 'snapshot', label: 'Backing up data', index: 6, total: 12,
    steps: STEPS.slice(0, 12), to_version: '2026.11.20.1',
  }
  it('shows step N of M with elapsed time', () => {
    const v = installView(data(running), { failures: 0 }, NOW)
    expect(v.kind).toBe('running')
    if (v.kind !== 'running') throw new Error()
    expect(v.text).toBe('Installing 2026.11.20.1: Backing up data (step 6 of 12)')
    expect(v.elapsedS).toBe(120)
    expect(v.tone).toBe('busy')
  })
  it('failed polls mid-install are neutral "reconnecting", never an error', () => {
    const v = installView(data(running), { failures: 3 }, NOW)
    expect(v.kind).toBe('reconnecting')
    expect(v.tone).toBe('busy')
    expect(v.kind === 'reconnecting' && v.text).toBe('Neo is restarting… reconnecting')
  })
  it('a just-tapped install that loses the server also reconnects', () => {
    expect(installView(data(null), { failures: 1, tappedAt: NOW - 5000 }, NOW).kind).toBe('reconnecting')
  })
  it('a failed poll with no install going is not a reconnect', () => {
    expect(installView(data(null), { failures: 1 }, NOW).kind).toBe('idle')
  })
  it('success: green with version, local time and duration', () => {
    const v = installView(data({ active: false, result: 'success', ok: true, to_version: '2026.11.20.1',
      finished_at: at(14, 18), duration_s: 42 }), { failures: 0 }, NOW)
    expect(v.tone).toBe('good')
    expect(v.kind === 'done' && v.text).toMatch(/^Installed 2026\.11\.20\.1 · Today 2:18\s?PM · took 42s$/)
  })
  it('says so when there was nothing newer', () => {
    const v = installView(data({ active: false, result: 'up-to-date', ok: false, finished_at: new Date(NOW).toISOString() }), { failures: 0 }, NOW)
    expect(v).toMatchObject({ kind: 'done', tone: 'good' })
    expect(v.text).toContain('Nothing newer to install')
  })

  it('rollback: red with the step, reason and rollback note', () => {
    const v = installView(data({ active: false, result: 'rolled_back', ok: false, to_version: '2026.11.20.1',
      finished_at: at(14, 18), failed_label: 'Health check', failed_step: 'health', reason: 'web did not answer',
      rolled_back_to: '2026.11.10.1' }), { failures: 0 }, NOW)
    expect(v.kind).toBe('failed')
    if (v.kind !== 'failed') throw new Error()
    expect(v.tone).toBe('bad')
    expect(v.text).toContain('at "Health check"')
    expect(v.text).toContain('The new version did not start properly, so Neo went back to 2026.11.10.1')
    expect(v.folded).toBe(true)
    expect(v.detail).toBe('web did not answer')
  })
  it('queued but not started yet', () => {
    expect(installView(data(null, 'idle', true), { failures: 0 }, NOW).kind).toBe('starting')
    expect(installActive(data(null, 'idle', true))).toBe(true)
    expect(installActive(data({ active: false, result: 'success' }))).toBe(false)
    expect(installActive(data(running))).toBe(true)
  })
  it('stepper marks done/current/todo', () => {
    const items = stepList(running as NeoInstallProgress)
    expect(items[0].state).toBe('done')
    expect(items[5]).toEqual({ key: 'snapshot', label: 'Backing up data', state: 'current' })
    expect(items[6].state).toBe('todo')
  })
  it('knows when the web service is expected to be down', () => {
    expect(expectOffline(data({ ...running, step: 'restarting' }))).toBe(true)
    expect(expectOffline(data({ ...running, step: 'venvs' }))).toBe(false)
  })
})

describe('securityView', () => {
  it('requested -> running -> done with count and time', () => {
    expect(securityView({ state: 'requested', requested_at: at(14, 29) }, NOW).kind).toBe('requested')
    const r = securityView({ state: 'running', started_at: at(14, 29) }, NOW)
    expect(r.kind === 'running' && r.text).toContain('1m so far')
    const d = securityView({ state: 'done', ok: true, finished_at: at(14, 18), duration_s: 63,
      package_count: 3, installed: ['nginx', 'openssl', 'libssl3'] }, NOW)
    expect(d.tone).toBe('good')
    expect(d.kind === 'done' && d.text).toMatch(/^Installed 3 security updates · Today 2:18\s?PM · took 1m 3s$/)
  })
  it('failure is red with the reason', () => {
    const f = securityView({ state: 'failed', ok: false, finished_at: at(14, 18), reason: 'dpkg lock held' }, NOW)
    expect(f.tone).toBe('bad')
    expect(f.kind === 'failed' && f.detail).toBe('dpkg lock held')
  })
  it('a fresh tap is "requested" until the record moves past it', () => {
    const old = { state: 'done', ok: true, finished_at: at(9, 0) }
    expect(securityView(old, NOW, NOW - 2000).kind).toBe('requested')
    expect(securityView({ state: 'running', started_at: at(14, 30) }, NOW, NOW - 2000).kind).toBe('running')
  })
})

describe('restart', () => {
  const tap = NOW - 10_000
  it('going offline -> offline (neutral) -> back online', () => {
    expect(restartLiveView({ tappedAt: tap, sawOffline: false, failures: 0 }, undefined, undefined, NOW)?.kind)
      .toBe('going_offline')
    const off = restartLiveView({ tappedAt: tap, sawOffline: true, failures: 2 }, undefined, undefined, NOW)
    expect(off?.kind).toBe('offline')
    expect(off?.tone).toBe('busy')
    const back = restartLiveView({ tappedAt: tap, sawOffline: true, failures: 0 },
      { state: 'done', at: new Date(tap).toISOString(), offline_s: 48 },
      { boot_at: new Date(tap + 20_000).toISOString(), uptime_s: 30 }, NOW + 60_000)
    expect(back?.kind).toBe('back')
    expect(back?.text).toBe('Back online · took 48s')
    expect(back?.tone).toBe('good')
  })
  it('an old boot time does not count as back', () => {
    const v = restartLiveView({ tappedAt: tap, sawOffline: false, failures: 0 },
      { state: 'rebooting', at: new Date(tap).toISOString() },
      { boot_at: at(8, 0), uptime_s: 3600 }, NOW)
    expect(v?.kind).toBe('going_offline')
  })
  it('only errors after five minutes', () => {
    const live = { tappedAt: tap, sawOffline: true, failures: 9 }
    expect(restartLiveView(live, undefined, undefined, tap + RESTART_GIVE_UP_MS - 1000)?.tone).toBe('busy')
    const late = restartLiveView(live, undefined, undefined, tap + RESTART_GIVE_UP_MS + 1000)
    expect(late?.kind).toBe('failed')
    expect(late?.tone).toBe('bad')
  })
  it('settled row: when, who, offline time', () => {
    const v = restartView({ state: 'done', at: at(14, 20), by: 'admin@example.org', back_online_at: at(14, 21),
      offline_s: 48 }, NOW)
    expect(v.kind).toBe('done')
    expect(v.kind === 'done' && v.text).toMatch(
      /^Restarted Today 2:20\s?PM \(10 min ago\) · back online Today 2:21\s?PM \(offline 48s\) · requested by admin@example\.org$/)
    expect(restartView({ state: 'done', at: at(14, 20) }, NOW).text).not.toContain('requested by')
    expect(restartView({ state: 'failed', at: at(14, 20), error: 'did not restart' }, NOW).tone).toBe('bad')
  })
  it('server up since', () => {
    expect(serverUpText({ boot_at: at(14, 18), uptime_s: 720 }, NOW)).toMatch(/^Server up since Today 2:18\s?PM \(12 min\)$/)
    expect(serverUpText({ boot_at: null, uptime_s: null }, NOW)).toBeNull()
  })
})
