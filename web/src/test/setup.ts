import '@testing-library/jest-dom/vitest'
import { afterEach, vi } from 'vitest'
import { cleanup } from '@testing-library/react'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

/* jsdom ships neither of these and React's portals/observers reach for them
 * on mount; without the stubs a component fails to render and the axe run
 * below would pass against an empty container — a green test proving
 * nothing. */
if (!globalThis.matchMedia) {
  globalThis.matchMedia = ((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof globalThis.matchMedia
}

// The IO stub below never fires, so lazy cards (lib/nearViewport.ts) load at
// once in tests unless a test opts out to exercise the lazy path.
;(globalThis as Record<string, unknown>).__NEO_EAGER_NEAR_VIEWPORT__ = true

for (const name of ['ResizeObserver', 'IntersectionObserver'] as const) {
  if (!(name in globalThis)) {
    ;(globalThis as Record<string, unknown>)[name] = class {
      observe() {}
      unobserve() {}
      disconnect() {}
      takeRecords() {
        return []
      }
    }
  }
}

if (!globalThis.scrollTo) {
  globalThis.scrollTo = (() => {}) as typeof globalThis.scrollTo
}
