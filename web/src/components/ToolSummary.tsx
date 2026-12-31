import { useState } from 'react'
import clsx from 'clsx'
import {
  CaretRight,
  Terminal,
  FileText,
  PencilSimple,
  MagnifyingGlass,
  PlusCircle,
  CheckCircle,
  Globe,
  Wrench,
} from '@phosphor-icons/react'

/**
 * Neo's tool-call runs are mirrored as a one-line summary like
 * "(5 tool calls — Bash, Read, ToolSearch)". Render that as a compact,
 * clickable pill with per-tool icons; expand to list the tools used.
 *
 * parseToolSummary() returns null for any body that isn't a tool summary, so
 * MessageList can fall back to normal Markdown rendering.
 */
const TOOL_ICON: Record<string, typeof Wrench> = {
  bash: Terminal,
  read: FileText,
  write: PencilSimple,
  edit: PencilSimple,
  notebookedit: PencilSimple,
  toolsearch: MagnifyingGlass,
  grep: MagnifyingGlass,
  glob: MagnifyingGlass,
  webfetch: Globe,
  websearch: Globe,
  taskcreate: PlusCircle,
  taskupdate: CheckCircle,
  task: CheckCircle,
}

function iconFor(name: string) {
  return TOOL_ICON[name.toLowerCase().replace(/[^a-z]/g, '')] ?? Wrench
}

export function parseToolSummary(body: string): { count: number; tools: string[] } | null {
  // Strip Markdown emphasis/parens wrappers the mirror may add: _(...)_ * ( )
  const s = (body || '').trim().replace(/^[_*(]+/, '').replace(/[_*)]+$/, '').trim()
  const m = s.match(/^(\d+)\s+tool calls?\s*[—–-]\s*(.+)$/i)
  if (!m) return null
  const count = Number(m[1])
  const tools = m[2]
    .split(',')
    .map(t => t.trim())
    .filter(Boolean)
  if (!Number.isFinite(count) || tools.length === 0) return null
  return { count, tools }
}

export function ToolSummary({ count, tools }: { count: number; tools: string[] }) {
  const [open, setOpen] = useState(false)
  // De-dupe for the icon strip (a tool used N times shows one icon).
  const distinct = Array.from(new Set(tools))
  return (
    <div className="px-4 sm:px-8">
      <div className="mx-auto max-w-[40rem]">
        <button
          type="button"
          onClick={() => setOpen(o => !o)}
          aria-expanded={open}
          className={clsx(
            'inline-flex items-center gap-1.5 rounded-pill border border-line bg-paper/70 px-2.5 py-1',
            'text-2xs text-ink-muted transition hover:text-ink hover:border-line2',
          )}
        >
          <CaretRight
            size={10}
            weight="bold"
            className={clsx('transition-transform', open && 'rotate-90')}
          />
          <span className="flex items-center gap-1 text-ink-soft">
            {distinct.slice(0, 6).map((t, i) => {
              const Icon = iconFor(t)
              return <Icon key={i} size={12} weight="duotone" className="text-purple" />
            })}
          </span>
          <span className="tnum">
            {count} {count === 1 ? 'tool call' : 'tool calls'}
          </span>
        </button>
        {open && (
          <ul className="mt-1.5 flex flex-col gap-1 pl-1">
            {tools.map((t, i) => {
              const Icon = iconFor(t)
              return (
                <li key={i} className="flex items-center gap-2 text-2xs text-ink-soft">
                  <Icon size={12} weight="duotone" className="text-purple" />
                  <span className="font-mono">{t}</span>
                </li>
              )
            })}
          </ul>
        )}
      </div>
    </div>
  )
}
