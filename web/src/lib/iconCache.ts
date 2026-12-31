// App icons as DATA, in the paint cache (Avery: "it loads, it
// takes less than 20 ms, it includes last known list of apps and their
// status and icons").
//
// A tile that paints from the cached apps list still had an <img src=/api/
// org/apps/<slug>/icon?...> — a network round trip, behind whatever the
// server was busy with, before the logo appeared; on a slow afternoon that
// was seconds per icon and the tiles stayed blank. The HTTP cache cannot
// help with a response the browser never got. So the first time an icon
// body arrives it is kept here as a data: URL, per account, next to the
// list it belongs to, and from then on the tile's first frame carries it.
//
// The icon URL is versioned by the server with the icon's content hash
// (`?v=<rev>.<digest>`), so a URL names exactly one body: an entry can only
// go stale by never being asked for again. Bounded: one entry per URL, a
// per-icon size cap, and the oldest entries fall off past MAX_ICONS.
import { useEffect, useState } from 'react'
import { readPaint, writePaint } from './paintCache'

const KEY = 'icons'
/** Generated logos are 1–6 KB of SVG; a raster someone shipped can be more. */
export const MAX_ICON_CHARS = 24 * 1024
export const MAX_ICONS = 400

type IconMap = Record<string, string>

function load(): IconMap {
  const m = readPaint<IconMap>(KEY)
  return m && typeof m === 'object' ? m : {}
}

/** The cached data: URL for an icon URL, or undefined. Synchronous: it is
 *  read on the way to the first frame. */
export function cachedIcon(url: string | null | undefined): string | undefined {
  if (!url) return undefined
  return load()[url]
}

/** Keep an icon body. Too big, and it is simply not kept. */
export function rememberIcon(url: string, dataUrl: string): void {
  if (!url || !dataUrl || dataUrl.length > MAX_ICON_CHARS) return
  const m = load()
  if (m[url] === dataUrl) return
  const next: IconMap = { ...m, [url]: dataUrl }
  const keys = Object.keys(next)
  if (keys.length > MAX_ICONS) {
    for (const k of keys.slice(0, keys.length - MAX_ICONS)) delete next[k]
  }
  writePaint(KEY, next)
}

const inflight = new Set<string>()

/** Fetch an icon once and remember it. Never throws; a miss just means the
 *  next visit fetches again. */
export async function captureIcon(url: string): Promise<void> {
  if (!url || cachedIcon(url) || inflight.has(url)) return
  inflight.add(url)
  try {
    const res = await fetch(url, { credentials: 'same-origin' })
    if (!res.ok) return
    const ctype = (res.headers.get('content-type') || 'image/svg+xml').split(';')[0].trim()
    if (!ctype.startsWith('image/')) return
    const bytes = new Uint8Array(await res.arrayBuffer())
    if (bytes.length > MAX_ICON_CHARS) return
    let bin = ''
    for (let i = 0; i < bytes.length; i += 0x2000) {
      bin += String.fromCharCode(...bytes.subarray(i, i + 0x2000))
    }
    const dataUrl = `data:${ctype};base64,${btoa(bin)}`
    rememberIcon(url, dataUrl)
  } catch {
    /* an icon is an accelerator, never a dependency */
  } finally {
    inflight.delete(url)
  }
}

/** The src to paint for an icon URL: the cached data: URL when there is one
 *  (no network, first frame), else the URL itself — and in that case the
 *  body is captured in the background so the NEXT frame of this page, and
 *  every later visit, paints from data. */
export function useIconSrc(url: string | null | undefined): string | null {
  const [src, setSrc] = useState<string | null>(() => (url ? cachedIcon(url) ?? url : null))
  useEffect(() => {
    if (!url) { setSrc(null); return }
    const hit = cachedIcon(url)
    setSrc(hit ?? url)
    if (hit) return
    let alive = true
    void captureIcon(url).then(() => {
      const got = cachedIcon(url)
      if (alive && got) setSrc(got)
    })
    return () => { alive = false }
  }, [url])
  return src
}
