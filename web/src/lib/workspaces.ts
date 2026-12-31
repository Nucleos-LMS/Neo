/**
 * The Neo workspaces this DEVICE knows about (multi-workspace).
 *
 * A person can belong to more than one Neo: an org on this server and other
 * Neo instances (a self-hosted install, another company's Neo) that invited
 * the same email or phone. Each instance keeps its own sign-in and its own
 * data, so this list is only a set of bookmarks the account menu shows as a
 * switcher, like Slack's workspace list. It never carries a session, a token
 * or anything from another workspace: opening one is a plain navigation, and
 * that server signs the person in on its own terms.
 *
 * Stored in localStorage on this origin. The app's CSP is connect-src 'self',
 * so nothing here fetches another origin.
 */

export type Workspace = {
  /** The workspace's origin, e.g. "https://neo.example.com". */
  origin: string
  /** What the menu calls it: the org name when known, else the host. */
  label: string
  /** The address last signed in there from this device, when known. */
  email?: string
  /** ms since epoch of the last time this device opened it. */
  lastUsed?: number
}

export const STORAGE_KEY = 'neo.workspaces.v1'
const MAX = 20

/** Origin of a workspace address, or "" when it is not one we will open.
 *  https only; plain http only for a loopback dev server (the same rule the
 *  desktop app applies to its server). A bare host gets https://. */
export function normalizeWorkspaceUrl(raw: string): string {
  let s = String(raw || '').trim()
  if (!s) return ''
  if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(s)) s = `https://${s}`
  let u: URL
  try {
    u = new URL(s)
  } catch {
    return ''
  }
  if (u.username || u.password) return ''
  if (u.protocol === 'http:') {
    if (!/^(localhost|127\.0\.0\.1|\[::1\])$/.test(u.hostname)) return ''
  } else if (u.protocol !== 'https:') {
    return ''
  }
  if (!u.hostname || (!u.hostname.includes('.') && u.hostname !== 'localhost')) return ''
  return u.origin
}

function read(): Workspace[] {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    const list = raw ? JSON.parse(raw) : []
    if (!Array.isArray(list)) return []
    return list
      .filter(w => w && typeof w.origin === 'string' && normalizeWorkspaceUrl(w.origin) === w.origin)
      .map(w => ({
        origin: w.origin,
        label: typeof w.label === 'string' && w.label.trim() ? w.label.trim() : new URL(w.origin).host,
        email: typeof w.email === 'string' ? w.email : undefined,
        lastUsed: typeof w.lastUsed === 'number' ? w.lastUsed : undefined,
      }))
  } catch {
    return []
  }
}

function write(list: Workspace[]): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(list.slice(0, MAX)))
  } catch {
    /* storage full or blocked: the switcher is a convenience */
  }
}

export function listWorkspaces(): Workspace[] {
  return read()
}

/** Add (or refresh) a workspace. Returns the saved entry, or null when the
 *  address is not one we will open. */
export function addWorkspace(raw: string, label?: string, email?: string): Workspace | null {
  const origin = normalizeWorkspaceUrl(raw)
  if (!origin) return null
  const list = read()
  const prev = list.find(w => w.origin === origin)
  const entry: Workspace = {
    origin,
    label: (label || '').trim() || prev?.label || new URL(origin).host,
    email: email || prev?.email,
    lastUsed: prev?.lastUsed,
  }
  write([entry, ...list.filter(w => w.origin !== origin)])
  return entry
}

/** Record the workspace this page is running in (called when the account
 *  menu learns who is signed in), so the list always holds it with the org
 *  name and the address signed in here. The list is per origin (localStorage),
 *  so each workspace keeps its own list on this device. */
export function rememberCurrent(origin: string, label: string, email?: string): Workspace | null {
  const saved = addWorkspace(origin, label, email)
  if (!saved) return null
  const list = read().map(w => (w.origin === saved.origin ? { ...w, lastUsed: Date.now() } : w))
  write(list)
  return list.find(w => w.origin === saved.origin) || saved
}

export function removeWorkspace(origin: string): void {
  write(read().filter(w => w.origin !== origin))
}

/** Where the menu sends a person to open a workspace: its app root. */
export function workspaceHref(w: Pick<Workspace, 'origin'>): string {
  return `${w.origin}/app/`
}
