import { useEffect, useState } from 'react'
import { Sun, Moon, Desktop } from '@phosphor-icons/react'
import clsx from 'clsx'
import { setTheme, storedChoice, subscribeTheme, type ThemeChoice } from '../lib/theme'

const THEME_OPTIONS: { value: ThemeChoice; label: string; Icon: typeof Sun }[] = [
  { value: 'light', label: 'Light', Icon: Sun },
  { value: 'dark', label: 'Dark', Icon: Moon },
  { value: 'system', label: 'System', Icon: Desktop },
]

/**
 * The Light / Dark / System pill. Lives in the account menu AND on the
 * Settings page (a user looked in Settings and found nothing) —
 * one component so the two can never drift apart, and both re-render off
 * `subscribeTheme` so a change in one is reflected live in the other.
 *
 * The choice is device-local (localStorage, see lib/theme.ts): it does not
 * follow you from laptop to phone.
 */
export function ThemeToggle({ size = 'sm' }: { size?: 'sm' | 'md' }) {
  const [theme, setThemeChoice] = useState<ThemeChoice>(storedChoice)

  useEffect(() => subscribeTheme(setThemeChoice), [])

  return (
    <div className="flex gap-1 rounded-pill bg-bubble p-1">
      {THEME_OPTIONS.map(({ value, label, Icon }) => (
        <button
          key={value}
          type="button"
          onClick={() => setTheme(value)}
          aria-pressed={theme === value}
          className={clsx(
            'flex flex-1 items-center justify-center gap-1 rounded-pill transition',
            size === 'md' ? 'px-3 py-2 text-[13px] font-medium' : 'px-2 py-1.5 text-2xs font-medium',
            theme === value ? 'bg-paper text-ink shadow-soft' : 'text-ink-muted hover:text-ink',
          )}
        >
          <Icon size={size === 'md' ? 16 : 14} weight="bold" />
          {label}
        </button>
      ))}
    </div>
  )
}
