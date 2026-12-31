// Pinned apps (Avery: "a pin option to pin or unpin things on the
// apps page ... the very top section should be those pinned items").
//
// A pin is an id with a closed prefix, stored in the user's settings
// (`pinned_apps`, validated server-side by the same shape):
//   builtin:<key>   a built-in system app (Build, Skills, ...)
//   neo:<slug>      a Neo app record
//   conn:<id>       a connected app from the catalog
//   vault:<id>      one of your vault entries (opens /settings/vault/<id>)
// Order is the order pinned: a new pin goes to the end.

export type PinKind = 'builtin' | 'neo' | 'conn' | 'vault'

export const PIN_MAX = 48
const PIN_RE = /^(builtin|neo|conn|vault):[a-z0-9][a-z0-9_.-]{0,79}$/

export function pinId(kind: PinKind, key: string): string {
  return `${kind}:${key}`.toLowerCase()
}

/** Pins as stored: valid shape, deduped, capped. Anything else is dropped. */
export function cleanPins(raw: unknown): string[] {
  if (!Array.isArray(raw)) return []
  const out: string[] = []
  for (const v of raw) {
    const id = String(v ?? '').trim().toLowerCase()
    if (PIN_RE.test(id) && !out.includes(id)) out.push(id)
    if (out.length >= PIN_MAX) break
  }
  return out
}

/** Pin if unpinned (appended), unpin if pinned. */
export function togglePin(pins: string[], id: string): string[] {
  return pins.includes(id) ? pins.filter(p => p !== id) : cleanPins([...pins, id])
}

/** Split tiles into the pinned section (in PIN order, only ids that still
 *  exist: an uninstalled app's pin just disappears) and everything else (in
 *  its own order). */
export function splitPinned<T extends { pin: string }>(items: T[], pins: string[]): { pinned: T[]; rest: T[] } {
  const byId = new Map(items.map(i => [i.pin, i]))
  const pinned = pins.map(p => byId.get(p)).filter((x): x is T => !!x)
  const set = new Set(pinned.map(i => i.pin))
  return { pinned, rest: items.filter(i => !set.has(i.pin)) }
}

/** Tile order inside a section: A-Z by the name on the tile. */
export const byLabel = (a: { label: string }, b: { label: string }) =>
  a.label.localeCompare(b.label, undefined, { sensitivity: 'base', numeric: true })
