// The home VM as a tab in the right-pane browser.
// Avery: "give me a way to control the vm in the same browser panes we already
// use like another tab". The VM is a Chromium in a small Linux VM on the
// owner's own Mac; the server relays screenshots and xdotool input over Neo
// Desktop's terminal (neo/domain/home_vm.py says why not VNC). These are the
// pure pieces: where a click lands on the VM's screen, which keys go as
// chords, how far a wheel scrolls. Typed text is never kept in state, logged
// or stored; it lives in a ref until the next flush and then it is gone.

import { useEffect, useState } from 'react'
import { fetchWithin, VM_INPUT_TIMEOUT_MS } from './vmStream'

export type HomeVm = { device_id: string; label: string; screen: [number, number] }

/** The requester's own devices that run a home VM (owner + terminal on). */
export function useHomeVms(enabled = true): HomeVm[] {
  const [vms, setVms] = useState<HomeVm[]>([])
  useEffect(() => {
    if (!enabled) return
    let stopped = false
    fetch('/api/devices/home-vm/list', { credentials: 'include' })
      .then(r => (r.ok ? r.json() : { vms: [] }))
      .then((d: { vms?: HomeVm[] }) => {
        if (!stopped) setVms(Array.isArray(d?.vms) ? d.vms : [])
      })
      .catch(() => {})
    return () => {
      stopped = true
    }
  }, [enabled])
  return vms
}

/** The short tab label: "Home VM", or "Home VM · Air" when there are several. */
export function vmTabLabel(vm: HomeVm, many: boolean): string {
  if (!many) return 'Home VM'
  const host = (vm.label || '').split(' · ')[0].replace(/\.local$/, '').replace(/s-/g, "'s ")
  return `Home VM · ${host.slice(0, 18)}`
}

/** A point on the drawn frame → the VM screen's pixel. */
export function toVmPoint(
  clientX: number,
  clientY: number,
  rect: { left: number; top: number; width: number; height: number },
  screen: [number, number],
): { x: number; y: number } {
  const fx = rect.width > 0 ? (clientX - rect.left) / rect.width : 0
  const fy = rect.height > 0 ? (clientY - rect.top) / rect.height : 0
  const clamp = (v: number, hi: number) => Math.max(0, Math.min(hi - 1, Math.round(v)))
  return { x: clamp(fx * screen[0], screen[0]), y: clamp(fy * screen[1], screen[1]) }
}

/** Keys the VM gets as a key press, not as typed text. */
export const VM_SPECIAL = new Set([
  'Enter', 'Backspace', 'Tab', 'Escape', 'Delete', 'Insert',
  'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown',
  'Home', 'End', 'PageUp', 'PageDown',
  'F1', 'F2', 'F3', 'F4', 'F5', 'F6', 'F7', 'F8', 'F9', 'F10', 'F11', 'F12',
])

/** Printable characters the server takes as a chord's key (it maps them to
 *  fixed keysyms: home_vm.PANE_KEYS). Anything else is typed, never chorded. */
export const VM_CHORD_CHARS = /^[a-z0-9/\\.,;'`\-=[\]?!@#$%^&*()_+{}|:"<>~]$/i

type KeyLike = { key: string; ctrlKey: boolean; metaKey: boolean; altKey: boolean; shiftKey: boolean }

export type VmKeyAction =
  | { kind: 'key'; key: string; mods: string[] }
  | { kind: 'paste' }
  | { kind: 'copy'; cut: boolean }

/** What a keydown means for the VM: a chord/special key to send now, a
 *  paste to let the browser deliver (onPaste sends it through the VM's
 *  clipboard), a copy/cut that reads the VM's clipboard back, or nothing
 *  (plain text arrives through beforeinput/input and is typed in batches).
 *  Cmd maps to ctrl on the server: the VM is Linux. */
export function vmKey(e: KeyLike): VmKeyAction | null {
  const chord = e.ctrlKey || e.metaKey || e.altKey
  const mods: string[] = []
  if (e.ctrlKey) mods.push('ctrl')
  if (e.metaKey) mods.push('meta')
  if (e.altKey) mods.push('alt')
  if (VM_SPECIAL.has(e.key)) {
    if (e.shiftKey) mods.push('shift')
    return { kind: 'key', key: e.key, mods }
  }
  if (chord && e.key.length === 1 && VM_CHORD_CHARS.test(e.key)) {
    const k = e.key.toLowerCase()
    if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey) {
      if (k === 'v') return { kind: 'paste' }
      if (k === 'c' || k === 'x') return { kind: 'copy', cut: k === 'x' }
    }
    if (e.shiftKey && /[a-z]/i.test(e.key)) mods.push('shift')
    return { kind: 'key', key: /[a-z]/i.test(e.key) ? k : e.key, mods }
  }
  return null
}

/** One chord for a single typed character under sticky modifiers, or null
 *  when the server could not take it as a key (it is then typed plainly). */
export function stickyChord(ch: string, mods: string[]): { key: string; mods: string[] } | null {
  if (!mods.length || ch.length !== 1 || !VM_CHORD_CHARS.test(ch)) return null
  const upper = /[A-Z]/.test(ch)
  return { key: upper ? ch.toLowerCase() : ch, mods: upper ? [...mods, 'shift'] : [...mods] }
}

/** Wheel pixels → xdotool scroll clicks (one click ≈ 50px), 1..10. */
export function wheelSteps(deltaPx: number): { direction: 'up' | 'down'; amount: number } | null {
  if (Math.abs(deltaPx) < 4) return null
  return {
    direction: deltaPx < 0 ? 'up' : 'down',
    amount: Math.max(1, Math.min(10, Math.round(Math.abs(deltaPx) / 50))),
  }
}

export const VM_DOUBLE_MS = 350
export const VM_DRAG_PX = 8
/** A press held this long (within VM_DRAG_PX) holds the VM's left button. */
export const VM_HOLD_MS = 450
/** While a press is held, pointer moves go to the VM at most this often. */
export const VM_HOLD_MOVE_MS = 70

/** The VM clipboard's cap, both ways (home_vm.CLIP_MAX_BYTES). */
export const VM_CLIP_MAX = 100_000

/** POST one input. Resolves to {error} ('' when it landed) and, for
 *  clip_get, the VM clipboard's text. Neither is ever logged. */
export async function vmInput(
  deviceId: string,
  body: Record<string, unknown>,
): Promise<{ error: string; text?: string }> {
  try {
    // A deadline: inputs are serialized, so one request that never settles
    // (a dead connection) would otherwise swallow every click after it.
    const r = await fetchWithin(
      `/api/devices/${encodeURIComponent(deviceId)}/vm/input`,
      {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      },
      VM_INPUT_TIMEOUT_MS,
    )
    const j = (await r.json().catch(() => ({}))) as { error?: string; text?: unknown }
    if (r.ok) return { error: '', text: typeof j.text === 'string' ? j.text : undefined }
    return { error: j.error || `The VM refused that (HTTP ${r.status}).` }
  } catch (e) {
    if ((e as { name?: string } | null)?.name === 'AbortError')
      return { error: 'The VM did not answer in time; that input may not have landed. Try again.' }
    return { error: 'Lost the connection to Neo. Try again.' }
  }
}

/** POST one input. Resolves to an error message, or '' when it landed. */
export async function sendVmInput(deviceId: string, body: Record<string, unknown>): Promise<string> {
  return (await vmInput(deviceId, body)).error
}

/**
 * Put text that is still on its way (the VM's clipboard) on this device's
 * clipboard. The write has to START inside the tap/keypress: iOS Safari only
 * honours a ClipboardItem whose data is a promise begun in the gesture, so
 * that path goes first and writeText (after the await) is the fallback.
 * Resolves true when the device clipboard took it.
 */
export async function writeDeviceClipboard(text: Promise<string | null>): Promise<boolean> {
  const clip = typeof navigator !== 'undefined' ? navigator.clipboard : undefined
  const CI = (globalThis as { ClipboardItem?: typeof ClipboardItem }).ClipboardItem
  if (clip && typeof clip.write === 'function' && CI) {
    try {
      const blob = text.then(t => {
        if (t == null) throw new Error('nothing to copy')
        return new Blob([t], { type: 'text/plain' })
      })
      await clip.write([new CI({ 'text/plain': blob })])
      return true
    } catch {
      /* not this browser, or no text: try the plain path */
    }
  }
  const t = await text
  if (t == null || !clip || typeof clip.writeText !== 'function') return false
  try {
    await clip.writeText(t)
    return true
  } catch {
    return false
  }
}

/** One VM's lease as GET /api/vm/leases reports it (neo/domain/vm_lease.py). */
export type VmLease = {
  device_id: string
  lease: { task: number; why?: string; expires_in: number } | null
  queue: { task: number; why?: string }[]
  tabs?: Record<string, number>
}

/** "In use by an earlier task (photos sign-in) · 8m left · 1 waiting", or '' when
 *  nobody holds the VM. Other threads see who has it instead of guessing. */
export function leaseText(l: VmLease | null | undefined): string {
  if (!l?.lease) return ''
  const left = Math.max(0, Math.round((l.lease.expires_in || 0) / 60))
  const why = l.lease.why ? ` (${l.lease.why})` : ''
  const q = l.queue?.length ? ` · ${l.queue.length} waiting` : ''
  return `In use by task ${l.lease.task}${why} · ${left}m left${q}`
}

/** The lease on one VM, re-read every `everyMs` while the tab is shown. */
export function useVmLease(deviceId: string, everyMs = 10000): VmLease | null {
  const [lease, setLease] = useState<VmLease | null>(null)
  useEffect(() => {
    let stopped = false
    const load = () =>
      fetch('/api/vm/leases', { credentials: 'include' })
        .then(r => (r.ok ? r.json() : { vms: [] }))
        .then((d: { vms?: VmLease[] }) => {
          if (stopped) return
          const row = Array.isArray(d?.vms) ? d.vms.find(v => v.device_id === deviceId) : undefined
          setLease(row ?? null)
        })
        .catch(() => {})
    void load()
    const t = window.setInterval(load, everyMs)
    return () => {
      stopped = true
      window.clearInterval(t)
    }
  }, [deviceId, everyMs])
  return lease
}
