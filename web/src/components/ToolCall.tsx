import { useState, Children, type ReactNode, type ReactElement } from 'react'
import clsx from 'clsx'
import { CaretRight, Wrench } from '@phosphor-icons/react'

/**
 * Single tool-call row — rendered only when its parent ToolCallGroup is expanded.
 */
export function ToolCall({
  name,
  summary,
  detail,
}: {
  name: string
  summary: string
  detail?: string
}) {
  const [open, setOpen] = useState(false)
  return (
    <div>
      <button
        type="button"
        onClick={() => setOpen(o => !o)}
        aria-expanded={open}
        className={clsx(
          'flex w-full items-center gap-2 rounded-[8px] px-2 py-1 -mx-2 text-left',
          'transition-colors duration-[var(--duration-base)] ease-humanist',
          'hover:bg-line/40 focus:outline-none focus-visible:bg-line/40',
        )}
      >
        <CaretRight
          size={11}
          weight="bold"
          className={clsx(
            'text-ink-muted transition-transform duration-[var(--duration-base)] ease-humanist',
            open && 'rotate-90',
          )}
        />
        <Wrench size={11} weight="duotone" className="text-purple" />
        <span className="font-mono text-[11px] text-ink-soft">{name}</span>
        <span className="text-2xs text-ink-muted">— {summary}</span>
      </button>
      {open && detail && (
        <pre className="mt-1 ml-5 max-h-64 overflow-auto rounded-[8px] border border-line bg-canvas/60 px-3 py-2 text-2xs leading-relaxed text-ink-soft font-mono">
          {detail}
        </pre>
      )}
    </div>
  )
}

/**
 * Hidden-by-default wrapper. Renders a single "Show 3 tool activities" toggle
 * that expands the group; collapsed by default to keep the thread quiet.
 */
export function ToolCallGroup({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState(false)
  const calls = Children.toArray(children) as ReactElement[]
  if (calls.length === 0) return null
  return (
    <div className="px-4 sm:px-8">
      <div className="ml-12 max-w-[40rem]">
        <button
          type="button"
          onClick={() => setOpen(o => !o)}
          aria-expanded={open}
          className={clsx(
            'inline-flex items-center gap-1.5 rounded-pill px-2 py-1 -mx-2',
            'text-2xs font-medium text-ink-muted',
            'transition-colors duration-[var(--duration-base)] ease-humanist',
            'hover:bg-line/40 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
          )}
        >
          <CaretRight
            size={10}
            weight="bold"
            className={clsx(
              'transition-transform duration-[var(--duration-base)] ease-humanist',
              open && 'rotate-90',
            )}
          />
          {open ? 'Hide' : 'Show'} {calls.length} tool {calls.length === 1 ? 'activity' : 'activities'}
        </button>
        {open && (
          <div className="mt-1 space-y-0.5">
            {children}
          </div>
        )}
      </div>
    </div>
  )
}
