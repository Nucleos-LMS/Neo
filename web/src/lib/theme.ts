/**
 * Light/dark theme control.
 *
 * Default behavior follows the OS via `@media (prefers-color-scheme)` in
 * tokens.css. Once the user makes an explicit choice we set `data-theme` on
 * <html> (which wins over the media query) and remember it in localStorage.
 * Clearing the choice ("System") removes the attribute and hands control
 * back to the OS.
 */
export type ThemeChoice = 'light' | 'dark' | 'system'

const KEY = 'echo-theme'

export function storedChoice(): ThemeChoice {
  try {
    const v = localStorage.getItem(KEY)
    return v === 'light' || v === 'dark' ? v : 'system'
  } catch {
    return 'system'
  }
}

export function systemTheme(): 'light' | 'dark' {
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}

/** The theme actually showing right now (resolves "system" to the OS value). */
export function resolvedTheme(): 'light' | 'dark' {
  const choice = storedChoice()
  return choice === 'system' ? systemTheme() : choice
}

function apply(choice: ThemeChoice): void {
  const el = document.documentElement
  if (choice === 'system') el.removeAttribute('data-theme')
  else el.setAttribute('data-theme', choice)
}

/**
 * Everyone showing the control listens here. Two controls now render the same
 * choice (the account menu and the Settings page), and both are mounted at
 * once on /settings — without this, changing the theme in one leaves the other
 * with a stale pressed state until it remounts.
 */
const listeners = new Set<(choice: ThemeChoice) => void>()

export function subscribeTheme(fn: (choice: ThemeChoice) => void): () => void {
  listeners.add(fn)
  return () => {
    listeners.delete(fn)
  }
}

export function setTheme(choice: ThemeChoice): void {
  try {
    if (choice === 'system') localStorage.removeItem(KEY)
    else localStorage.setItem(KEY, choice)
  } catch {
    /* private mode / blocked storage — still apply for this session */
  }
  apply(choice)
  listeners.forEach(fn => fn(choice))
}

/** Apply the saved choice on boot. Call before React renders. */
export function initTheme(): void {
  apply(storedChoice())
}
