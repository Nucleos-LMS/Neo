import { useState, useRef, useEffect } from 'react'
import clsx from 'clsx'
import { CaretDown, Calendar, ChatCircleDots, Hash, EnvelopeSimple, FileText, UsersThree } from '@phosphor-icons/react'
import { Avatar } from './Avatar'
import type { Person } from '../lib/people'

type Base<T> = {
  value: T
  options: T[]
  onChange?: (v: T) => void
}

function Chrome({
  active,
  onClick,
  children,
  ariaLabel,
  ringColor = 'blue',
}: {
  active?: boolean
  onClick?: () => void
  children: React.ReactNode
  ariaLabel: string
  ringColor?: 'blue' | 'purple' | 'orange' | 'pink' | 'green' | 'echo'
}) {
  const ring: Record<string, string> = {
    blue:   'focus-visible:ring-blue',
    purple: 'focus-visible:ring-purple',
    orange: 'focus-visible:ring-orange',
    pink:   'focus-visible:ring-pink',
    green:  'focus-visible:ring-green',
    echo:   'focus-visible:ring-echo',
  }
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={ariaLabel}
      aria-haspopup="listbox"
      aria-expanded={active}
      className={clsx(
        'group inline-flex items-center gap-1.5 align-baseline',
        'rounded-pill border px-2 py-0.5 text-[0.95em] leading-snug',
        'transition-[background,border-color] duration-[var(--duration-base)] ease-humanist',
        active
          ? 'border-ink/40 bg-bubble text-ink'
          : 'border-line2 bg-paper text-ink hover:border-ink/40 hover:bg-bubble/60',
        'focus:outline-none focus-visible:ring-2 focus-visible:ring-offset-2 focus-visible:ring-offset-canvas',
        ring[ringColor],
      )}
    >
      {children}
    </button>
  )
}

function Menu({
  open,
  children,
  onClose,
}: {
  open: boolean
  children: React.ReactNode
  onClose: () => void
}) {
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!open) return
    function handler(e: MouseEvent) {
      if (ref.current && !ref.current.contains(e.target as Node)) onClose()
    }
    function esc(e: KeyboardEvent) {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('mousedown', handler)
    document.addEventListener('keydown', esc)
    return () => {
      document.removeEventListener('mousedown', handler)
      document.removeEventListener('keydown', esc)
    }
  }, [open, onClose])
  if (!open) return null
  return (
    <div
      ref={ref}
      role="listbox"
      className={clsx(
        'absolute left-0 top-full z-50 mt-1.5 min-w-[14rem] max-w-[20rem]',
        'rounded-card border border-line bg-paper p-1 shadow-lift',
        'origin-top-left animate-[pillOpen_var(--duration-base)_var(--ease-humanist)]',
      )}
    >
      {children}
    </div>
  )
}

/* ------- Person pill ------- */
export function PersonPill({ value, options, onChange }: Base<Person>) {
  const [open, setOpen] = useState(false)
  return (
    <span className={clsx('relative inline-block', open && 'z-50')}>
      <Chrome active={open} onClick={() => setOpen(o => !o)} ariaLabel={`Swap person: ${value.name}`} ringColor="echo">
        <Avatar person={value} size="xs" />
        <span className="font-medium">{value.name}</span>
        <CaretDown size={12} weight="bold" className="text-ink-muted" />
      </Chrome>
      <Menu open={open} onClose={() => setOpen(false)}>
        {options.map(p => (
          <button
            type="button"
            key={p.id}
            onClick={() => {
              onChange?.(p)
              setOpen(false)
            }}
            className={clsx(
              'flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left text-sm',
              'hover:bg-bubble focus:bg-bubble focus:outline-none',
              p.id === value.id && 'bg-bubble',
            )}
            role="option"
            aria-selected={p.id === value.id}
          >
            <Avatar person={p} size="sm" />
            <span className="flex-1 min-w-0">
              <span className="block truncate text-ink">{p.name}</span>
              <span className="block truncate text-xs text-ink-muted">{p.email}</span>
            </span>
          </button>
        ))}
      </Menu>
    </span>
  )
}

/* ------- Date pill ------- */
export function DatePill({ value, options, onChange }: Base<string>) {
  const [open, setOpen] = useState(false)
  return (
    <span className={clsx('relative inline-block', open && 'z-50')}>
      <Chrome active={open} onClick={() => setOpen(o => !o)} ariaLabel={`Swap date: ${value}`} ringColor="blue">
        <Calendar size={13} weight="duotone" className="text-blue" />
        <span className="font-medium tnum">{value}</span>
        <CaretDown size={12} weight="bold" className="text-ink-muted" />
      </Chrome>
      <Menu open={open} onClose={() => setOpen(false)}>
        {options.map(d => (
          <button
            type="button"
            key={d}
            onClick={() => {
              onChange?.(d)
              setOpen(false)
            }}
            className={clsx(
              'flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left text-sm',
              'hover:bg-bubble focus:bg-bubble focus:outline-none tnum',
              d === value && 'bg-bubble',
            )}
            role="option"
            aria-selected={d === value}
          >
            <Calendar size={14} weight="duotone" className="text-blue" />
            <span>{d}</span>
          </button>
        ))}
      </Menu>
    </span>
  )
}

/* ------- Channel/App pill ------- */
type Channel = { id: 'slack' | 'email' | 'teams'; label: string }
const CHANNEL_ICON: Record<Channel['id'], React.ComponentType<{ size?: number; weight?: 'regular' | 'duotone' | 'fill'; className?: string }>> = {
  slack: Hash,
  email: EnvelopeSimple,
  teams: ChatCircleDots,
}

export function ChannelPill({ value, options, onChange }: Base<Channel>) {
  const [open, setOpen] = useState(false)
  const Icon = CHANNEL_ICON[value.id]
  return (
    <span className={clsx('relative inline-block', open && 'z-50')}>
      <Chrome active={open} onClick={() => setOpen(o => !o)} ariaLabel={`Swap channel: ${value.label}`} ringColor="purple">
        <Icon size={13} weight="duotone" className="text-purple" />
        <span className="font-medium">{value.label}</span>
        <CaretDown size={12} weight="bold" className="text-ink-muted" />
      </Chrome>
      <Menu open={open} onClose={() => setOpen(false)}>
        {options.map(c => {
          const I = CHANNEL_ICON[c.id]
          return (
            <button
              type="button"
              key={c.id}
              onClick={() => {
                onChange?.(c)
                setOpen(false)
              }}
              className={clsx(
                'flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left text-sm',
                'hover:bg-bubble focus:bg-bubble focus:outline-none',
                c.id === value.id && 'bg-bubble',
              )}
              role="option"
              aria-selected={c.id === value.id}
            >
              <I size={14} weight="duotone" className="text-purple" />
              <span>{c.label}</span>
            </button>
          )
        })}
      </Menu>
    </span>
  )
}

/* ------- Group pill (channel/team) ------- */
export function GroupPill({ value, options, onChange }: Base<string>) {
  const [open, setOpen] = useState(false)
  return (
    <span className={clsx('relative inline-block', open && 'z-50')}>
      <Chrome active={open} onClick={() => setOpen(o => !o)} ariaLabel={`Swap group: ${value}`} ringColor="pink">
        <UsersThree size={13} weight="duotone" className="text-pink" />
        <span className="font-medium">{value}</span>
        <CaretDown size={12} weight="bold" className="text-ink-muted" />
      </Chrome>
      <Menu open={open} onClose={() => setOpen(false)}>
        {options.map(g => (
          <button
            type="button"
            key={g}
            onClick={() => {
              onChange?.(g)
              setOpen(false)
            }}
            className={clsx(
              'flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left text-sm',
              'hover:bg-bubble focus:bg-bubble focus:outline-none',
              g === value && 'bg-bubble',
            )}
            role="option"
            aria-selected={g === value}
          >
            <UsersThree size={14} weight="duotone" className="text-pink" />
            <span>{g}</span>
          </button>
        ))}
      </Menu>
    </span>
  )
}

/* ------- File pill ------- */
export function FilePill({ value, options, onChange }: Base<string>) {
  const [open, setOpen] = useState(false)
  return (
    <span className={clsx('relative inline-block', open && 'z-50')}>
      <Chrome active={open} onClick={() => setOpen(o => !o)} ariaLabel={`Swap file: ${value}`} ringColor="orange">
        <FileText size={13} weight="duotone" className="text-orange" />
        <span className="font-medium">{value}</span>
        <CaretDown size={12} weight="bold" className="text-ink-muted" />
      </Chrome>
      <Menu open={open} onClose={() => setOpen(false)}>
        {options.map(f => (
          <button
            type="button"
            key={f}
            onClick={() => {
              onChange?.(f)
              setOpen(false)
            }}
            className={clsx(
              'flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left text-sm',
              'hover:bg-bubble focus:bg-bubble focus:outline-none',
              f === value && 'bg-bubble',
            )}
            role="option"
            aria-selected={f === value}
          >
            <FileText size={14} weight="duotone" className="text-orange" />
            <span className="truncate">{f}</span>
          </button>
        ))}
      </Menu>
    </span>
  )
}
