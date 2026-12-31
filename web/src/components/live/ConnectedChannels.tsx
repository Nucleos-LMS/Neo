import { useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { Globe, SlackLogo, MicrosoftTeamsLogo, Plus, X } from '@phosphor-icons/react'
import {
  getTaskChannels,
  connectChannel,
  disconnectChannel,
  type TaskChannel,
} from '../../lib/api'

/**
 * Compact row of chips showing which channels a thread spans (Neo web, Slack,
 * Teams). Messages fan out to every connected channel. Each removable chip has
 * an × to disconnect; a "+ Connect" menu adds a channel not yet connected.
 *
 * Self-hides on error (a thread with no channel data is just the web channel,
 * which the app already implies) so a backend hiccup never breaks the header.
 */

/** The channels a user can connect from the UI (web is implicit + unremovable). */
const CONNECTABLE: { kind: string; label: string }[] = [
  { kind: 'slack', label: 'Slack' },
  { kind: 'teams', label: 'Teams' },
]

const ICONS: Record<string, typeof Globe> = {
  web: Globe,
  slack: SlackLogo,
  teams: MicrosoftTeamsLogo,
}

function ChannelIcon({ kind }: { kind: string }) {
  const Icon = ICONS[kind] ?? Globe
  return <Icon size={12} weight="fill" className="shrink-0" aria-hidden="true" />
}

export function ConnectedChannels({ taskNumber }: { taskNumber: number | string }) {
  const [channels, setChannels] = useState<TaskChannel[] | null>(null)
  const [hidden, setHidden] = useState(false)
  const [busy, setBusy] = useState(false)
  const [menuOpen, setMenuOpen] = useState(false)
  const menuRef = useRef<HTMLDivElement>(null)

  const load = (signal?: AbortSignal) =>
    getTaskChannels(taskNumber, signal)
      .then(r => {
        if (signal?.aborted) return
        setChannels(r.channels ?? [])
      })
      .catch(() => {
        if (!signal?.aborted) setHidden(true)
      })

  useEffect(() => {
    const ctrl = new AbortController()
    setHidden(false)
    setChannels(null)
    void load(ctrl.signal)
    return () => ctrl.abort()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskNumber])

  // Close the connect menu on an outside click.
  useEffect(() => {
    if (!menuOpen) return
    const onDown = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [menuOpen])

  const remove = async (kind: string) => {
    if (busy) return
    setBusy(true)
    try {
      await disconnectChannel(taskNumber, kind)
      await load()
    } catch {
      /* leave the chip; a transient failure shouldn't drop UI state */
    } finally {
      setBusy(false)
    }
  }

  const add = async (kind: string) => {
    if (busy) return
    setMenuOpen(false)
    setBusy(true)
    try {
      await connectChannel(taskNumber, kind)
      await load()
    } catch {
      /* no-op — the menu closed; the row stays as-is */
    } finally {
      setBusy(false)
    }
  }

  if (hidden || !channels) return null

  const connectedKinds = new Set(channels.map(c => c.kind))
  const addable = CONNECTABLE.filter(c => !connectedKinds.has(c.kind))

  return (
    <div className="flex flex-nowrap shrink-0 items-center gap-1.5">
      {channels.map(c => (
        <span
          key={c.kind}
          className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-pill bg-bubble px-2 py-0.5 text-[11px] font-medium text-ink-soft"
        >
          <ChannelIcon kind={c.kind} />
          {c.label}
          {c.removable && (
            <button
              type="button"
              onClick={() => remove(c.kind)}
              disabled={busy}
              aria-label={`Disconnect ${c.label}`}
              className={clsx(
                '-mr-0.5 ml-0.5 rounded-full p-0.5 text-ink-muted hover:bg-line hover:text-ink',
                busy && 'opacity-50',
              )}
            >
              <X size={10} weight="bold" />
            </button>
          )}
        </span>
      ))}

      {addable.length > 0 && (
        <div className="relative" ref={menuRef}>
          <button
            type="button"
            onClick={() => setMenuOpen(o => !o)}
            disabled={busy}
            aria-haspopup="menu"
            aria-expanded={menuOpen}
            aria-label="Connect a channel"
            title="Connect a channel"
            className={clsx(
              'inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-pill border border-line px-2 py-0.5 text-[11px] font-medium text-ink-muted hover:bg-bubble hover:text-ink',
              busy && 'opacity-50',
            )}
          >
            <Plus size={10} weight="bold" />
            {/* Phones: icon-only. With "Connect" spelled out, the channels +
                participants row (one line, never wraps) ran
                ~20px past a 390px screen and clipped to "+ Conr". */}
            <span className="hidden sm:inline">Connect</span>
          </button>
          {menuOpen && (
            <div
              role="menu"
              className="absolute left-0 top-full z-30 mt-1 min-w-[8rem] overflow-hidden rounded-card border border-line bg-paper py-1 shadow-lg"
            >
              {addable.map(c => (
                <button
                  key={c.kind}
                  type="button"
                  role="menuitem"
                  onClick={() => add(c.kind)}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] text-ink hover:bg-bubble"
                >
                  <ChannelIcon kind={c.kind} />
                  {c.label}
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
