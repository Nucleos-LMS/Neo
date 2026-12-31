// The tabs a THREAD owns in its right-pane browser.
// The server sends {t:'tabs', current, tabs:[{id,url,title,active,shown}]}
// whenever the thread's tabs change; the pane shows a compact strip only
// when there is more than one, and a tap sends {t:'switch_tab', id}.
//
// Instant open: the last frame each pane painted is kept here (module
// scope, per task + platform) so a 2nd open paints it immediately while
// the socket attaches, instead of a blank "connecting" box.

export type PaneTab = {
  id: string
  url: string
  title: string
  active: boolean
  shown: boolean
}

export function parseTabs(m: Record<string, unknown>): PaneTab[] {
  const raw = Array.isArray(m.tabs) ? m.tabs : []
  const out: PaneTab[] = []
  for (const r of raw) {
    if (!r || typeof r !== 'object') continue
    const t = r as Record<string, unknown>
    const id = typeof t.id === 'string' ? t.id : ''
    if (!id) continue
    out.push({
      id,
      url: typeof t.url === 'string' ? t.url : '',
      title: typeof t.title === 'string' ? t.title : '',
      active: Boolean(t.active),
      shown: Boolean(t.shown),
    })
  }
  return out
}

/** The strip's label: the page title, else its host, else "New tab". */
export function tabLabel(t: Pick<PaneTab, 'title' | 'url'>): string {
  const title = (t.title || '').trim()
  if (title) return title.length > 28 ? `${title.slice(0, 27)}…` : title
  try {
    const u = new URL(t.url)
    if (u.protocol === 'http:' || u.protocol === 'https:') return u.host.replace(/^www\./, '')
  } catch {
    /* not a URL */
  }
  return 'New tab'
}

/** Show the strip only when the thread owns more than one tab. */
export function showStrip(tabs: PaneTab[]): boolean {
  return tabs.length > 1
}

const FRAME_CAP = 16
const frames = new Map<string, string>()
// Per DEVICE too: each device has its own tab, so switching
// "Runs on" must never paint the other device's last frame.
const key = (task: number, platform: string, device = '') => `${task}:${platform}:${device}`

export function rememberFrame(task: number, platform: string, dataUrl: string, device = ''): void {
  if (!(task > 0) || !dataUrl) return
  const k = key(task, platform, device)
  frames.delete(k)
  frames.set(k, dataUrl)
  while (frames.size > FRAME_CAP) {
    const oldest = frames.keys().next().value
    if (oldest === undefined) break
    frames.delete(oldest)
  }
}

export function cachedFrame(task: number, platform: string, device = ''): string {
  return (task > 0 && frames.get(key(task, platform, device))) || ''
}

export function forgetFrame(task: number, platform: string, device?: string): void {
  if (device !== undefined) {
    frames.delete(key(task, platform, device))
    return
  }
  const pre = `${task}:${platform}:`
  for (const k of [...frames.keys()]) if (k.startsWith(pre)) frames.delete(k)
}

/** WHO HOLDS THE WHEEL, last heard from the server, per pane (task + platform
 *  — the server remembers the wheel per pane, not per device or tab). A
 *  reconnect or a remount (the header button re-opens the pane on the tab
 *  Neo just opened) paints THIS until the server's "ready" says otherwise;
 *  it used to paint "You're driving" on every (re)connect, so an agent-opened
 *  tab read as the human taking over. */
const wheels = new Map<string, 'you' | 'neo'>()
const wheelKey = (task: number, platform: string) => `${task}:${platform}`

export function rememberControl(task: number, platform: string, who: 'you' | 'neo'): void {
  if (task > 0) wheels.set(wheelKey(task, platform), who)
}

export function lastControl(task: number, platform: string): 'you' | 'neo' {
  return (task > 0 && wheels.get(wheelKey(task, platform))) || 'you'
}

/** Keep only the tabs of the device the strip belongs to: a
 *  {t:'tabs'} line names its device as ``dev``; tabs carry theirs too. */
export function tabsForDevice(m: Record<string, unknown>, dev: string): PaneTab[] {
  const tabs = parseTabs(m)
  if (!dev) return tabs
  const raw = Array.isArray(m.tabs) ? (m.tabs as Record<string, unknown>[]) : []
  const devOf = new Map(raw.map(r => [String(r?.id || ''), typeof r?.dev === 'string' ? r.dev : '']))
  return tabs.filter(t => {
    const d = devOf.get(t.id) || ''
    return !d || d === dev
  })
}

// A tab NEO closed: the server's {t:'tabs'} line carries
// `gone` — {id, url, why, at, msg} — so the pane can say "Neo closed
// e.portal.example after 15 min idle" with a Reopen, instead of the tab silently
// vanishing. Dismissed (or reopened) notices stay gone for this page load,
// keyed by tab id + when it closed, so a reconnect doesn't bring one back.
export type PaneGone = { id: string; url: string; msg: string; at: number }

const goneSeen = new Set<string>()
const goneKey = (task: number, g: PaneGone) => `${task}:${g.id}:${g.at}`

export function parseGone(task: number, m: Record<string, unknown>): PaneGone | null {
  const g = m.gone
  if (!g || typeof g !== 'object') return null
  const r = g as Record<string, unknown>
  const out: PaneGone = {
    id: typeof r.id === 'string' ? r.id : '',
    url: typeof r.url === 'string' ? r.url : '',
    msg: typeof r.msg === 'string' ? r.msg : '',
    at: typeof r.at === 'number' ? r.at : 0,
  }
  if (!out.id || !out.msg || goneSeen.has(goneKey(task, out))) return null
  return out
}

export function dismissGone(task: number, g: PaneGone): void {
  goneSeen.add(goneKey(task, g))
}
