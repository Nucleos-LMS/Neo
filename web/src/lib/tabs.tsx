import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import { useLocation, useNavigate } from 'react-router-dom'

import { assistantName } from './brand'
/**
 * In-app tabs for the Neo SPA. Each tab remembers a location (path); the
 * router renders whichever tab is active, and switching tabs navigates to that
 * tab's saved location. Tabs persist across reloads (sessionStorage).
 *
 * Keyboard (useTabShortcuts): ⌘/Ctrl+T or +N = new tab, ⌘/Ctrl+W = close,
 * ⌘/Ctrl+← / → (and Ctrl+Tab) = cycle. NB: in a normal browser tab the browser
 * itself intercepts ⌘T/⌘N/⌘W before the page sees them — those work fully only
 * in the INSTALLED PWA (standalone). The arrow/Tab cycling works everywhere.
 */

export type Tab = { id: string; path: string; title: string }

type TabsCtx = {
  tabs: Tab[]
  activeId: string
  newTab: () => void
  /** Open `path` (an in-app route) in a NEW tab and switch to it. From a
   *  split-view pane this asks the parent window, which owns the tabs. */
  openInNewTab: (path: string) => void
  closeTab: (id?: string) => void
  switchTo: (id: string) => void
  cycle: (delta: number) => void
  setActiveTitle: (title: string) => void
  tileMode: boolean
  toggleTile: () => void
  setTileMode: (on: boolean) => void
}

const Ctx = createContext<TabsCtx | null>(null)
const STORE_KEY = 'echo.tabs.v1'
const NEW_TAB_PATH = '/'

let _seq = 0
function uid(): string {
  _seq += 1
  return `t${_seq}_${Math.floor(performance.now())}`
}

function titleFor(pathname: string): string {
  if (pathname.startsWith('/tasks/')) return `#${pathname.split('/')[2] || ''}`
  if (pathname === '/tasks') return 'Tasks'
  if (pathname === '/' || pathname === '') return 'Home'
  if (pathname === '/apps') return 'Apps'
  if (pathname.startsWith('/skills')) return 'Skills'
  // An open app names its own tab, so several apps side by side stay
  // tellable apart. The slug is what we have without fetching.
  if (pathname.startsWith('/apps/')) return pathname.split('/')[2] || 'App'
  if (pathname.startsWith('/integrations')) return 'Add app'
  if (pathname === '/view') return 'File'
  if (pathname.startsWith('/organization')) return 'Settings'
  if (pathname.startsWith('/settings')) return 'Settings'
  return assistantName()
}

// Split-view panes are same-origin iframes running THIS ENTIRE APP — which
// means each pane has its own TabsProvider sharing the parent's
// sessionStorage. Before this guard, every pane kept rewriting the shared
// store with its own location ("?embed=1" paths included), so the parent's
// tabs "misremembered": refresh teleported one thread to another.
// Embedded panes now neither read nor write the store.
const IS_EMBED =
  typeof window !== 'undefined' &&
  new URLSearchParams(window.location.search).has('embed')

// The pane's tab identity, captured ONCE at boot — in-app navigation replaces
// the whole URL (the ?embed=1&tab=… query vanishes on the first click), so
// reading it at report time silently broke the pane→parent bridge.
const EMBED_TAB_ID = IS_EMBED
  ? new URLSearchParams(window.location.search).get('tab')
  : null

function load(): { tabs: Tab[]; activeId: string; split?: boolean } | null {
  if (IS_EMBED) return null
  try {
    const raw = sessionStorage.getItem(STORE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw)
    if (Array.isArray(parsed?.tabs) && parsed.tabs.length && parsed.activeId) {
      return parsed
    }
  } catch {
    /* ignore */
  }
  return null
}

export function TabsProvider({ children }: { children: ReactNode }) {
  const location = useLocation()
  const navigate = useNavigate()
  const here = location.pathname + location.search

  const [tabs, setTabs] = useState<Tab[]>(() => {
    const saved = load()
    if (saved) return saved.tabs
    return [{ id: uid(), path: here, title: titleFor(location.pathname) }]
  })
  const [activeId, setActiveId] = useState<string>(() => load()?.activeId || tabs[0].id)
  // View mode survives reload too ("refresh remembers your last state").
  const [tileMode, setTileMode] = useState(() => load()?.split === true)

  // Keep the active tab pointed at whatever the router is currently showing, so
  // navigating INSIDE a tab (clicking a task, back/forward) updates that tab.
  const activeRef = useRef(activeId)
  activeRef.current = activeId
  useEffect(() => {
    if (IS_EMBED) return // panes report to the parent instead (below)
    setTabs(prev =>
      prev.map(t => {
        if (t.id !== activeRef.current) return t
        // Don't clobber a REAL title (set by the page via setActiveTitle) with the
        // derived "#N" fallback — that's what made task tabs flicker back to a
        // number on every navigation. Keep an existing non-# title on task routes;
        // let setActiveTitle refresh it when the page loads.
        const derived = titleFor(location.pathname)
        const keep =
          (location.pathname.startsWith('/tasks/') && t.title && !t.title.startsWith('#')) ||
          // A file tab is named by its page (the file name), same as a task.
          (location.pathname === '/view' && t.title && t.title !== derived)
        return { ...t, path: here, title: keep ? t.title : derived }
      }),
    )
  }, [here, location.pathname])

  // PANE → PARENT: an embedded pane reports its navigation so the parent's
  // tab follows along — leave split (or refresh) and you're still where you
  // navigated to inside the pane, not where the pane started.
  useEffect(() => {
    if (!IS_EMBED || window.parent === window) return
    const tabId = EMBED_TAB_ID
    if (!tabId) return
    const sp = new URLSearchParams(location.search)
    sp.delete('embed')
    sp.delete('tab')
    const qs = sp.toString()
    const cleanPath = location.pathname + (qs ? `?${qs}` : '')
    window.parent.postMessage(
      { type: 'echo-pane-nav', tab: tabId, path: cleanPath },
      window.location.origin,
    )
  }, [here, location.pathname, location.search])

  // PARENT side of the bridge: adopt pane navigations into the tab store.
  useEffect(() => {
    if (IS_EMBED) return
    const onMsg = (e: MessageEvent) => {
      if (e.origin !== window.location.origin) return
      const d = e.data
      if (!d || d.type !== 'echo-pane-nav' || !d.tab || typeof d.path !== 'string') return
      setTabs(prev =>
        prev.map(t => {
          if (t.id !== d.tab) return t
          const derived = titleFor(d.path.split('?')[0])
          const keep =
            d.path.startsWith('/tasks/') && t.title && !t.title.startsWith('#')
          return { ...t, path: d.path, title: keep ? t.title : derived }
        }),
      )
    }
    window.addEventListener('message', onMsg)
    return () => window.removeEventListener('message', onMsg)
  }, [])

  // Reserve viewport space for the tab strip so full-screen pages (h-app /
  // min-h-app) sit BELOW it instead of tucking under the sticky bar. Matches the
  // bar's fixed height (h-11 = 2.75rem); 0 when the strip is hidden (<2 tabs).
  useEffect(() => {
    const embedded = new URLSearchParams(window.location.search).has('embed')
    // Strip is hidden in split view (panes ARE the tabs) and in embedded panes.
    const showStrip = !embedded && !tileMode && tabs.length >= 2
    document.documentElement.style.setProperty('--echo-tabbar-h', showStrip ? '2.75rem' : '0px')
    return () => document.documentElement.style.setProperty('--echo-tabbar-h', '0px')
  }, [tabs.length, tileMode])

  // Persist (sessionStorage — survives reload, clears with the tab/session).
  // NEVER from an embedded pane: panes are their own app instances and would
  // clobber the parent's tab state (the cross-thread teleport bug).
  useEffect(() => {
    if (IS_EMBED) return
    try {
      sessionStorage.setItem(STORE_KEY, JSON.stringify({ tabs, activeId, split: tileMode }))
    } catch {
      /* ignore quota / private mode */
    }
  }, [tabs, activeId, tileMode])

  const switchTo = useCallback(
    (id: string) => {
      setTabs(prev => {
        const t = prev.find(x => x.id === id)
        if (t) {
          setActiveId(id)
          navigate(t.path)
        }
        return prev
      })
    },
    [navigate],
  )

  const newTab = useCallback(() => {
    const t: Tab = { id: uid(), path: NEW_TAB_PATH, title: titleFor(NEW_TAB_PATH) }
    setTabs(prev => [...prev, t])
    setActiveId(t.id)
    setTileMode(false)
    navigate(NEW_TAB_PATH)
  }, [navigate])

  const openInNewTab = useCallback(
    (path: string) => {
      const target = path && path.startsWith('/') ? path : NEW_TAB_PATH
      if (IS_EMBED && window.parent !== window) {
        window.parent.postMessage({ type: 'echo-open-tab', path: target }, window.location.origin)
        return
      }
      const t: Tab = { id: uid(), path: target, title: titleFor(target.split(/[?#]/)[0]) }
      setTabs(prev => [...prev, t])
      setActiveId(t.id)
      setTileMode(false)
      navigate(target)
    },
    [navigate],
  )

  // A pane's "open in new tab" lands here: the parent owns the tab store.
  useEffect(() => {
    if (IS_EMBED) return
    const onMsg = (e: MessageEvent) => {
      if (e.origin !== window.location.origin) return
      const d = e.data
      if (!d || d.type !== 'echo-open-tab' || typeof d.path !== 'string') return
      if (!d.path.startsWith('/') || d.path.startsWith('//')) return
      openInNewTab(d.path)
    }
    window.addEventListener('message', onMsg)
    return () => window.removeEventListener('message', onMsg)
  }, [openInNewTab])

  const closeTab = useCallback(
    (id?: string) => {
      const target = id || activeRef.current
      setTabs(prev => {
        const idx = prev.findIndex(t => t.id === target)
        if (idx < 0) return prev
        const next = prev.filter(t => t.id !== target)
        if (next.length === 0) {
          const fresh: Tab = { id: uid(), path: NEW_TAB_PATH, title: titleFor(NEW_TAB_PATH) }
          setActiveId(fresh.id)
          navigate(NEW_TAB_PATH)
          return [fresh]
        }
        if (target === activeRef.current) {
          const neighbor = next[Math.min(idx, next.length - 1)]
          setActiveId(neighbor.id)
          navigate(neighbor.path)
        }
        return next
      })
    },
    [navigate],
  )

  const cycle = useCallback(
    (delta: number) => {
      setTabs(prev => {
        if (prev.length < 2) return prev
        const idx = prev.findIndex(t => t.id === activeRef.current)
        const nextIdx = (idx + delta + prev.length) % prev.length
        const t = prev[nextIdx]
        setActiveId(t.id)
        navigate(t.path)
        return prev
      })
    },
    [navigate],
  )

  // In split view many panes' pages call setActiveTitle at once — all targeting
  // the active tab — which would fight. Ignore title writes while tiled.
  const tileRef = useRef(tileMode)
  tileRef.current = tileMode
  const setActiveTitle = useCallback((title: string) => {
    const clean = (title || '').trim()
    if (!clean || tileRef.current) return
    setTabs(prev =>
      prev.map(t => (t.id === activeRef.current ? { ...t, title: clean } : t)),
    )
  }, [])

  const toggleTile = useCallback(() => setTileMode(v => !v), [])

  // Switching / opening / closing a tab always drops out of the tile overview.
  const exitTile = useCallback(() => setTileMode(false), [])
  const switchToAndExit = useCallback(
    (id: string) => {
      exitTile()
      switchTo(id)
    },
    [exitTile, switchTo],
  )

  const value = useMemo(
    () => ({
      tabs,
      activeId,
      newTab,
      openInNewTab,
      closeTab,
      switchTo: switchToAndExit,
      cycle,
      setActiveTitle,
      tileMode,
      toggleTile,
      setTileMode,
    }),
    [tabs, activeId, newTab, openInNewTab, closeTab, switchToAndExit, cycle, setActiveTitle, tileMode, toggleTile],
  )
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>
}

export function useTabs(): TabsCtx {
  const c = useContext(Ctx)
  if (!c) throw new Error('useTabs must be used within TabsProvider')
  return c
}

/** useTabs for a component that also renders outside TabsProvider (embedded
 *  mode, isolated tests): null there, so it can hide its tab affordance. */
export function useOptionalTabs(): TabsCtx | null {
  return useContext(Ctx)
}

/** Global keyboard shortcuts for tabs. Mount once inside TabsProvider. */
export function useTabShortcuts(): void {
  const { newTab, closeTab, cycle, toggleTile, setTileMode } = useTabs()
  useEffect(() => {
    // Inside a split pane (iframe) the shortcuts are off — no nested split.
    if (new URLSearchParams(window.location.search).has('embed')) return
    const onKey = (e: KeyboardEvent) => {
      // Escape leaves the tile overview.
      if (e.key === 'Escape') {
        setTileMode(false)
        return
      }
      const mod = e.metaKey || e.ctrlKey
      // Ctrl+Tab / Ctrl+Shift+Tab — cycle (works in browsers too).
      if (e.ctrlKey && e.key === 'Tab') {
        e.preventDefault()
        cycle(e.shiftKey ? -1 : 1)
        return
      }
      if (!mod) return
      const k = e.key.toLowerCase()
      if (k === 't' || k === 'n') {
        e.preventDefault()
        newTab()
      } else if (k === 'w') {
        e.preventDefault()
        closeTab()
      } else if (k === 'l') {
        e.preventDefault()
        toggleTile() // ⌘L — toggle the tile overview of all open tabs
      } else if (e.key === 'ArrowRight' || (e.shiftKey && k === ']')) {
        e.preventDefault()
        cycle(1)
      } else if (e.key === 'ArrowLeft' || (e.shiftKey && k === '[')) {
        e.preventDefault()
        cycle(-1)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [newTab, closeTab, cycle, toggleTile, setTileMode])
}
