import { describe, expect, it } from 'vitest'
import {
  buildChecklist,
  deviceRunning,
  pickThisDevice,
  shortDeviceName,
  thisDeviceItems,
  launchCardContext,
  MAC_PANES,
  missingItems,
  browserItems,
  micStatus,
  launchCardItems,
  versionAtLeast,
  openNeoHref,
  matchSelf,
  macAppName,
  grantNote,
  type BrowserSetup,
  type SetupDevice,
} from './setupChecklist'

const B_OK: BrowserSetup = { notification: 'granted', pushEnabled: true, pushSubscribed: true, mic: 'granted' }
const FRESH_MAC: SetupDevice = {
  device_id: 'd1', label: 'MacBook', owned: true, online: true, quiet: false,
  seconds_ago: 20, platform: 'darwin', version: '0.8.2',
  setup: {
    accessibility: false, screen: 'denied', full_disk: 'denied',
    automation_messages: 'unknown', login_item: false, login_item_disabled: false,
    app_name: 'Neo', old_copies: 0,
  },
}

const ids = (xs: { id: string }[]) => xs.map(x => x.id)

describe('setup checklist', () => {
  const here = (d: SetupDevice) => thisDeviceItems({ kind: 'device', device: d })

  it('a fresh Mac lists each missing grant with its exact pane', () => {
    const items = here(FRESH_MAC)
    const missing = missingItems(items)
    expect(ids(missing)).toEqual(['d1:full_disk', 'd1:accessibility', 'd1:screen', 'd1:login_item'])
    const fda = items.find(i => i.id === 'd1:full_disk')!
    expect(fda.action).toEqual({ kind: 'pane', href: MAC_PANES.full_disk })
    expect(fda.required).toBe(true)
    expect(fda.detail).toMatch(/Messages/)
    // Automation can't be known before a send: shown, never nagged about.
    expect(items.find(i => i.id === 'd1:automation_messages')!.status).toBe('unknown')
  })

  it('a quiet device is not running and says when it last checked in', () => {
    expect(deviceRunning({ online: true, quiet: true })).toBe(false)
    expect(deviceRunning({ online: true, quiet: false })).toBe(true)
    const items = here({ ...FRESH_MAC, quiet: true, seconds_ago: 600 })
    expect(items[0].id).toBe('d1:running')
    expect(items[0].title).toBe("Neo isn't running on this Mac")
    expect(items[0].detail).toMatch(/^MacBook last checked in 10 min ago\. Click Open Neo/)
  })

  it('an app too old to self-check still raises Full Disk Access, from the relay error', () => {
    // Avery: the Mac mini (0.8.0) was failing "grant Neo Full Disk
    // Access" and the card said nothing, because setup was null.
    const old: SetupDevice = { ...FRESH_MAC, version: '0.8.0', setup: null,
      imessage: { running: true, lastError: 'Messages database not readable, grant Neo Full Disk Access' } }
    const items = here(old)
    expect(items.find(i => i.id === 'd1:full_disk')!.status).toBe('missing')
    // The other required grants can't be confirmed: raised, with the pane.
    const ax = items.find(i => i.id === 'd1:accessibility')!
    expect(ax.status).toBe('unknown')
    expect(ax.detail).toMatch(/can't check this/)
    expect(ids(missingItems(items))).toEqual(['d1:full_disk', 'd1:accessibility', 'd1:screen'])
    // Optional, unreportable items are simply absent.
    expect(ids(items)).not.toContain('d1:login_item')
    // A healthy relay proves FDA.
    const ok = here({ ...old, imessage: { running: true, lastError: null } })
    expect(ok.find(i => i.id === 'd1:full_disk')!.status).toBe('ok')
  })

  it('a person who turned off open-at-login is not nagged about it', () => {
    const d = { ...FRESH_MAC, setup: { ...FRESH_MAC.setup!, login_item_disabled: true } }
    expect(ids(here(d))).not.toContain('d1:login_item')
  })

  it('non-mac setup lists no macOS grants; old copies and updates surface', () => {
    const win: SetupDevice = {
      ...FRESH_MAC, platform: 'win32', update_available: true, latest_version: '0.8.2', version: '0.8.1',
      setup: { accessibility: null, screen: null, full_disk: null, automation_messages: null,
               login_item: true, old_copies: 1 },
    }
    expect(ids(here(win))).toEqual(['d1:update', 'd1:old_copies'])
  })

  describe('only the device this browser is on', () => {
    const MINI: SetupDevice = { ...FRESH_MAC, device_id: 'mini', label: 'Mac mini', same_network: true }
    const AIR: SetupDevice = { ...FRESH_MAC, device_id: 'air', label: 'Air', same_network: false }

    it('a phone or tablet gets no device items at all', () => {
      expect(pickThisDevice([MINI, AIR], { isDesktop: false })).toEqual({ kind: 'none' })
      expect(buildChecklist(null, [MINI, AIR], { isDesktop: false })).toEqual([])
    })

    it('the one Mac on this network is this Mac; the other is never listed', () => {
      expect(pickThisDevice([MINI, AIR], { isDesktop: true, isMac: true })).toEqual({ kind: 'device', device: MINI, guess: true })
      const items = buildChecklist(null, [MINI, AIR], { isDesktop: true, isMac: true })
      expect(items.every(i => i.id.startsWith('mini:'))).toBe(true)
    })

    it('two Macs on one network: never asked, each one listed under its own name', () => {
      const both = [MINI, { ...AIR, same_network: true, setup: { ...FRESH_MAC.setup!, full_disk: 'denied' } }]
      const t = pickThisDevice(both, { isDesktop: true, isMac: true })
      expect(t.kind).toBe('several')
      const items = thisDeviceItems(t)
      expect(items.some(i => i.action?.kind === ('choose' as never))).toBe(false)
      expect(items.find(i => i.id === 'air:full_disk')!.title).toBe('Full Disk Access on Air')
      expect(items.find(i => i.id === 'mini:full_disk')!.title).toBe('Full Disk Access on Mac mini')
    })

    it('one Mac is that Mac, whatever network it reports', () => {
      expect(pickThisDevice([AIR], { isDesktop: true, isMac: true })).toEqual({ kind: 'device', device: AIR })
      expect(thisDeviceItems(pickThisDevice([AIR], { isDesktop: true, isMac: true })).every(i => !/ on Air$/.test(i.title))).toBe(true)
    })

    it('"this Mac" in a title becomes the Mac\'s name, never doubled', () => {
      const off = { ...AIR, online: false, seconds_ago: 3600, same_network: true }
      const items = thisDeviceItems(pickThisDevice([MINI, off], { isDesktop: true, isMac: true }))
      expect(items.find(i => i.id === 'air:running')!.title).toBe("Neo isn't running on Air")
      expect(shortDeviceName('Owners-MacBook-Air.local · owneruser')).toBe('Owners-MacBook-Air')
    })

    it('no desktop app: a computer is told; stale, foreign and other-platform devices are ignored', () => {
      expect(ids(buildChecklist(null, [], { isDesktop: true }))).toEqual(['desktop:none'])
      expect(buildChecklist(null, null, { isDesktop: true })).toEqual([])
      const stale = { ...MINI, seconds_ago: 30 * 86400 }
      expect(pickThisDevice([stale], { isDesktop: true, isMac: true })).toEqual({ kind: 'absent' })
      expect(pickThisDevice([{ ...MINI, owned: false }], { isDesktop: true, isMac: true })).toEqual({ kind: 'absent' })
      expect(pickThisDevice([{ ...MINI, platform: 'win32' }], { isDesktop: true, isMac: true })).toEqual({ kind: 'absent' })
    })
  })

  describe('Grant only on the Mac this window can prove it is on', () => {
    // Avery's two Macs, both on 0.8.5, both reporting same_network=false.
    const AIR: SetupDevice = { ...FRESH_MAC, device_id: 'air', label: 'Owners-MacBook-Air.local · owneruser',
      version: '0.8.5', same_network: false }
    const MINI: SetupDevice = { ...FRESH_MAC, device_id: 'mini', label: 'Owners-Mac-mini.local · owneruser',
      version: '0.8.5', same_network: false }
    const neoLinks = (xs: ReturnType<typeof thisDeviceItems>) => xs.flatMap(i =>
      i.action?.kind === 'buttons' ? i.action.buttons.map(b => b.href) : i.action?.kind === 'pane' ? [i.action.href] : [])

    it('without the app saying which Mac this is, NO row offers a neo:// Grant or a pane on this computer', () => {
      const t = pickThisDevice([AIR, MINI], { isDesktop: true, isMac: true })
      expect(t.kind).toBe('several')
      const items = thisDeviceItems(t, { origin: 'https://neo.example' })
      expect(items.some(i => i.id.startsWith('air:')) && items.some(i => i.id.startsWith('mini:'))).toBe(true)
      expect(neoLinks(items)).toEqual([])
      const fda = items.find(i => i.id === 'mini:full_disk')!
      expect(fda.title).toBe('Full Disk Access on Owners-Mac-mini')
      expect(fda.detail).toMatch(/Do this on Owners-Mac-mini: open Neo there and click Grant, or in System Settings → Privacy & Security → Full Disk Access/)
      expect(fda.detail).not.toMatch(/Click Grant:/)
    })

    it('a network guess is still not proof: named, no neo:// button', () => {
      const t = pickThisDevice([{ ...AIR, same_network: true }, MINI], { isDesktop: true, isMac: true })
      expect(t).toMatchObject({ kind: 'device', guess: true })
      const items = thisDeviceItems(t)
      expect(neoLinks(items)).toEqual([])
      expect(items.find(i => i.id === 'air:accessibility')!.title).toBe('Accessibility on Owners-MacBook-Air')
    })

    it('the desktop app names this Mac: only its rows, each with a working Grant', () => {
      for (const self of [
        { device_id: 'mini' },
        { label: 'Owners-Mac-mini.local · owneruser' },
        { hostname: 'Owners-Mac-mini.local' },
      ]) {
        const t = pickThisDevice([AIR, MINI], { isDesktop: true, isMac: true, self })
        expect(t).toEqual({ kind: 'device', device: MINI })
        const items = thisDeviceItems(t)
        expect(items.every(i => i.id.startsWith('mini:'))).toBe(true)
        const acc = items.find(i => i.id === 'mini:accessibility')!
        expect(acc.action).toEqual({ kind: 'buttons', buttons: [{ label: 'Grant', href: 'neo://setup?item=accessibility', primary: true }] })
        expect(acc.device).toBe('Owners-Mac-mini')
      }
    })

    it('an app that names a Mac Neo does not know (or an ambiguous host) proves nothing', () => {
      expect(matchSelf([AIR, MINI], { device_id: 'nope', label: 'Other.local · x' })).toBeNull()
      expect(matchSelf([AIR, { ...MINI, label: 'Owners-MacBook-Air.local · guest' }], { hostname: 'Owners-MacBook-Air' })).toBeNull()
      expect(pickThisDevice([AIR, MINI], { isDesktop: true, isMac: true, self: null }).kind).toBe('several')
    })

    it('System Settings lists the app as Echo on a Mac whose app_name is Echo: the card says Echo', () => {
      const echo = { ...MINI, setup: { ...FRESH_MAC.setup!, app_name: 'Echo' } }
      expect(macAppName(echo)).toBe('Echo')
      expect(macAppName(MINI)).toBe('Neo')
      const items = thisDeviceItems({ kind: 'device', device: echo })
      expect(items.find(i => i.id === 'mini:accessibility')!.detail).toMatch(/allow Echo in the box/)
      expect(items.find(i => i.id === 'mini:full_disk')!.detail).toMatch(/Drag Echo into the list/)
      const old = thisDeviceItems({ kind: 'device', device: { ...echo, version: '0.8.2' } })
      expect(old.find(i => i.id === 'mini:screen')!.detail).toMatch(/switch Echo on/)
      const remote = thisDeviceItems({ kind: 'several', devices: [echo, AIR] })
      expect(remote.find(i => i.id === 'mini:screen')!.detail).toMatch(/switch Echo on\.$/)
      expect(remote.find(i => i.id === 'air:screen')!.detail).toMatch(/switch Neo on\.$/)
    })

    it('after Grant: "Asking on <Mac>…", then plainly "nothing has changed"', () => {
      expect(grantNote('asking', { device: 'Owners-Mac-mini' })).toBe('Asking on Owners-Mac-mini…')
      expect(grantNote('nothing', { device: 'Owners-Mac-mini' })).toMatch(/^Nothing has changed on Owners-Mac-mini yet\./)
      expect(grantNote('idle', { device: 'x' })).toBeNull()
    })
  })

  it('notifications: grant when default, instructions when denied, hidden when push is off', () => {
    const def = buildChecklist({ ...B_OK, notification: 'default', pushSubscribed: false }, [])
    expect(def[0]).toMatchObject({ id: 'browser:notifications', status: 'missing', action: { kind: 'push' } })
    const denied = buildChecklist({ ...B_OK, notification: 'denied', pushSubscribed: false }, [])
    expect(denied[0].action).toBeUndefined()
    expect(denied[0].detail).toMatch(/Site settings → Notifications → Allow/)
    const granted_unsub = buildChecklist({ ...B_OK, pushSubscribed: false }, [])
    expect(granted_unsub[0].status).toBe('missing')
    expect(ids(buildChecklist({ ...B_OK, pushEnabled: false }, []))).toEqual(['browser:mic'])
  })

  it('notifications already allowed: no Grant, a Retry with the real error', () => {
    const it0 = buildChecklist({ ...B_OK, pushSubscribed: false, pushError: 'subscribe: AbortError (push service error)' }, [])[0]
    expect(it0.action).toEqual({ kind: 'push', label: 'Retry' })
    expect(it0.detail).toMatch(/Chrome allows notifications/)
    expect(it0.detail).toMatch(/AbortError/)
  })

  it('the launch card on a computer leaves out browser notifications; a phone keeps them', () => {
    const items = buildChecklist({ ...B_OK, notification: 'default', pushSubscribed: false, mic: 'prompt' }, [])
    expect(ids(launchCardItems(items, { isDesktop: true }))).toEqual(['browser:mic'])
    expect(ids(launchCardItems(items, { isDesktop: false }))).toEqual(['browser:notifications', 'browser:mic'])
  })

  it('microphone: prompt → Grant, unknown is not missing', () => {
    expect(buildChecklist({ ...B_OK, mic: 'prompt' }, [])[1]).toMatchObject({ status: 'missing', action: { kind: 'mic' } })
    expect(buildChecklist({ ...B_OK, mic: 'unknown' }, [])[1].status).toBe('unknown')
    expect(missingItems(buildChecklist(B_OK, []))).toEqual([])
  })

  it('the launch card belongs to the installed app, not a browser tab', () => {
    expect(launchCardContext({ standalone: true, ua: 'Chrome', embedded: false })).toBe(true)
    expect(launchCardContext({ standalone: false, ua: 'Mozilla Neo Electron/33', embedded: false })).toBe(true)
    expect(launchCardContext({ standalone: false, ua: 'Chrome', embedded: false })).toBe(false)
    expect(launchCardContext({ standalone: true, ua: 'Chrome', embedded: true })).toBe(false)
  })

  describe('every row has a button that does it', () => {
    const DL = { url: '/static/desktop/Neo-mac-AppleSilicon.zip', version: '0.8.4' }
    const O = 'https://neo.example.com'
    const btns = (it: { action?: unknown }) =>
      ((it.action as { kind: string; buttons?: { label: string; href: string; download?: boolean }[] }).buttons) || []

    it('versions compare numerically', () => {
      expect(versionAtLeast('0.8.10', '0.8.4')).toBe(true)
      expect(versionAtLeast('0.8.4', '0.8.4')).toBe(true)
      expect(versionAtLeast('0.8.3', '0.8.4')).toBe(false)
      expect(versionAtLeast(null, '0.8.4')).toBe(false)
      expect(openNeoHref('0.8.4', O)).toBe('neo://open')
      expect(openNeoHref('0.8.2', O)).toBe('neo://connect?server=https%3A%2F%2Fneo.example.com')
    })

    it('no app on this Mac: a real download, not just a settings link', () => {
      const [row] = thisDeviceItems({ kind: 'absent' }, { download: DL, origin: O })
      expect(row.id).toBe('desktop:none')
      expect(btns(row)[0]).toMatchObject({ href: DL.url, download: true })
      // No download published: still points somewhere.
      const [bare] = thisDeviceItems({ kind: 'absent' }, {})
      expect(bare.action).toMatchObject({ kind: 'link', to: '/settings/desktop' })
    })

    it('no app on this computer: install words fit Mac and Windows', () => {
      const text = (isWindows: boolean, download?: typeof DL) =>
        thisDeviceItems({ kind: 'absent' }, { download, origin: O, isWindows })[0].detail
      expect(text(false, DL)).toContain('move Neo into Applications')
      expect(text(false, DL)).toContain('Messages')
      expect(text(true, DL)).toContain('follow the installer')
      for (const t of [text(true, DL), text(true)]) expect(t).not.toMatch(/Applications|Messages|Mac/)
    })

    it('not running: Open Neo plus Download', () => {
      const items = thisDeviceItems({ kind: 'device', device: { ...FRESH_MAC, quiet: true } }, { download: DL, origin: O })
      const b = btns(items[0])
      expect(b.map(x => x.label)).toEqual(['Open Neo', 'Download'])
      expect(b[0].href.startsWith('neo://connect')).toBe(true)
      expect(b[1]).toMatchObject({ href: DL.url, download: true })
    })

    it('an old Echo build that went quiet: download is the fix, no duplicate update row', () => {
      const old: SetupDevice = { ...FRESH_MAC, version: '0.6.6', quiet: true, setup: null, update_available: true, latest_version: '0.8.4' }
      const items = thisDeviceItems({ kind: 'device', device: old }, { download: DL, origin: O })
      expect(btns(items[0])[0]).toMatchObject({ href: DL.url, download: true })
      expect(ids(items)).not.toContain('d1:update')
    })

    it('update while not running is a download; while running it stays one-click Update', () => {
      const stale = { ...FRESH_MAC, quiet: true, update_available: true, latest_version: '0.8.4' }
      const u = thisDeviceItems({ kind: 'device', device: stale }, { download: DL, origin: O }).find(i => i.id === 'd1:update')!
      expect(btns(u)[0]).toMatchObject({ href: DL.url, download: true })
      const live = { ...FRESH_MAC, update_available: true, latest_version: '0.8.4' }
      const u2 = thisDeviceItems({ kind: 'device', device: live }, { download: DL, origin: O }).find(i => i.id === 'd1:update')!
      expect(u2.action).toMatchObject({ kind: 'link', to: '/settings/devices' })
    })

    it('0.8.4+ running: Grant asks via the app, so Neo lands in the macOS list', () => {
      const items = thisDeviceItems({ kind: 'device', device: { ...FRESH_MAC, version: '0.8.4' } }, { download: DL, origin: O })
      for (const k of ['accessibility', 'screen', 'full_disk']) {
        const row = items.find(i => i.id === `d1:${k}`)!
        expect(btns(row)[0]).toMatchObject({ label: 'Grant', href: `neo://setup?item=${k}` })
      }
      expect(items.find(i => i.id === 'd1:full_disk')!.detail).toMatch(/Drag Neo into the list/)
    })

    it('older builds keep the pane and say how to add Neo with +', () => {
      const items = thisDeviceItems({ kind: 'device', device: FRESH_MAC }, { download: DL, origin: O })
      const acc = items.find(i => i.id === 'd1:accessibility')!
      expect(acc.action).toEqual({ kind: 'pane', href: MAC_PANES.accessibility })
      expect(acc.detail).toMatch(/Click \+ under the list/)
    })
  })
})

describe('mic on iOS (card nagged every launch with mic granted)', () => {
  const base = { notification: 'unsupported' as const, pushEnabled: false, pushSubscribed: false }
  it('prompt after a past grant is ok, with no Grant button', () => {
    const [m] = browserItems({ ...base, mic: 'prompt', micGrantedBefore: true }, { isIOS: true })
    expect(m.status).toBe('ok')
    expect(m.action).toBeUndefined()
  })
  it('prompt on iOS with no record is unknown, so the launch card does not raise it', () => {
    const items = browserItems({ ...base, mic: 'prompt' }, { isIOS: true })
    expect(items[0].status).toBe('unknown')
    expect(missingItems(items)).toEqual([])
  })
  it('prompt on a computer with no record is still missing', () => {
    expect(browserItems({ ...base, mic: 'prompt' })[0].status).toBe('missing')
  })
  it('denied is always missing', () => {
    expect(micStatus({ mic: 'denied', micGrantedBefore: true }, { isIOS: true })).toBe('missing')
  })
})
