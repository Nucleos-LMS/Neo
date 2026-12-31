/** A pane device that isn't drawing frames.
 *
 *  GET /api/browser-pane/<task> says `frames_stalled` when the device the
 *  pane streams from has a compositor that stopped ticking (its display is
 *  asleep), with `frames_msg` to show and `frames_alt`, another of the
 *  requester's devices that IS drawing, for a one-tap switch. The pane used
 *  to ignore all three and sat on "Opening <host>..." forever. */
export type PaneStall = { msg: string; alt?: { device_id: string; label: string } | null }

export function stallFromStatus(s: unknown): PaneStall | null {
  if (!s || typeof s !== 'object') return null
  const o = s as Record<string, unknown>
  if (!o.frames_stalled) return null
  const alt = o.frames_alt as Record<string, unknown> | undefined
  return {
    msg: String(o.frames_msg || "This device isn't drawing any frames."),
    alt: alt && alt.label ? { device_id: String(alt.device_id || ''), label: String(alt.label) } : null,
  }
}

/** One status read; null when not stalled or unreadable (never throws). */
export async function fetchPaneStall(task: number, signal?: AbortSignal): Promise<PaneStall | null> {
  try {
    const r = await fetch(`/api/browser-pane/${task}`, { credentials: 'same-origin', signal })
    if (!r.ok) return null
    return stallFromStatus(await r.json())
  } catch {
    return null
  }
}

/** The host part of a device label ("Owners-Mac-mini.local · owner"). */
export function stallHost(label: string): string {
  return (label || '').split(' · ')[0].trim() || label
}

export const STALL_POLL_MS = 5000
