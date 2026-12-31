import { useEffect, useRef, useState } from 'react'
import { getSettings, updateSettings } from '../lib/api'
import { cleanPins, togglePin } from '../lib/appPins'

/**
 * The Apps-page pin list (user setting pinned_apps), for pages OTHER than
 * Apps that offer "Pin to Apps" — the Connections page (Avery:
 * "make connection cards pinnable"). Same optimistic rule as AppsPage: the
 * button flips now, the server's validated list wins, a failed save puts the
 * old list back. `pins` is null until loaded, so callers hide the button
 * rather than show a wrong state.
 */
export function useAppPins() {
  const [pins, setPins] = useState<string[] | null>(null)
  const ref = useRef<string[]>([])

  useEffect(() => {
    const ctrl = new AbortController()
    getSettings(ctrl.signal)
      .then(r => { const p = cleanPins(r.settings.pinned_apps); ref.current = p; setPins(p) })
      .catch(() => {})
    return () => ctrl.abort()
  }, [])

  const isPinned = (id: string) => (pins ?? []).includes(id)
  const toggle = (id: string) => {
    const prev = ref.current
    const next = togglePin(prev, id)
    ref.current = next
    setPins(next)
    updateSettings({ pinned_apps: next })
      .then(r => { if (ref.current === next) { const p = cleanPins(r.settings.pinned_apps); ref.current = p; setPins(p) } })
      .catch(() => { if (ref.current === next) { ref.current = prev; setPins(prev) } })
  }
  return { pins, isPinned, toggle }
}
