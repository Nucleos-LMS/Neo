import { useEffect } from 'react'
import { useNavigate } from 'react-router-dom'

/**
 * A tapped notification routes the app window that is ALREADY open
 * (neo/web/static/sw.js posts {type:'neo-navigate', url}) instead of opening a
 * second copy of the app. Two copies on one iPhone both ran hands-free and
 * talked over each other.
 *
 * `url` is a server path ("/app/tasks/2984"); the router wants it relative to
 * its basename. Anything outside the app is refused (null).
 */
export function appPath(url: unknown, base: string): string | null {
  if (typeof url !== 'string' || !url.startsWith('/')) return null
  const b = base.replace(/\/$/, '')
  if (!b) return url
  if (url === b) return '/'
  if (!url.startsWith(`${b}/`) && !url.startsWith(`${b}?`) && !url.startsWith(`${b}#`)) return null
  const rest = url.slice(b.length)
  return rest.startsWith('/') ? rest : `/${rest}`
}

export function useSwNavigate(base: string): void {
  const navigate = useNavigate()
  useEffect(() => {
    const sw = typeof navigator !== 'undefined' ? navigator.serviceWorker : undefined
    if (!sw) return
    const onMsg = (e: MessageEvent) => {
      const d = e.data as { type?: string; url?: unknown } | null
      if (d?.type !== 'neo-navigate') return
      const path = appPath(d.url, base)
      if (path) navigate(path)
    }
    sw.addEventListener('message', onMsg)
    return () => sw.removeEventListener('message', onMsg)
  }, [navigate, base])
}
