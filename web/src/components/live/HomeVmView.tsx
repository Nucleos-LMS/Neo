// The home VM as a pane tab. Streams the VM's screen by long-
// polling /vm/frame and forwards clicks, drags, the wheel, keys and typed
// text to /vm/input. Typed text lives only in a ref until the next flush,
// is never put in React state and never reaches the console.
//
// Keyboard + clipboard (Avery: "Also need keyboard and copy and
// paste bi directionally with vm"; "All controllable by browser session
// pane"). The pane's own toolbar drives this view through `ctlRef`: its
// Keyboard button raises the phone keyboard (a tap on the screen no longer
// does), Back/Forward/Reload/the address bar act on the VM's Chromium, and
// Paste to VM / Copy from VM move text through the VM's real clipboard
// (clip_set / clip_get). A strip of keys a phone keyboard lacks (Esc, Tab,
// sticky Ctrl/Alt, arrows, Enter) sits under the screen.

import { useCallback, useEffect, useImperativeHandle, useRef, useState } from 'react'
import { ArrowClockwise, ArrowDown, ArrowLeft, ArrowRight, ArrowUp, Monitor } from '@phosphor-icons/react'
import clsx from 'clsx'
import {
  leaseText,
  useVmLease,
  sendVmInput,
  stickyChord,
  toVmPoint,
  vmInput,
  vmKey,
  writeDeviceClipboard,
  VM_CLIP_MAX,
  wheelSteps,
  VM_DOUBLE_MS,
  VM_DRAG_PX,
  VM_HOLD_MS,
  VM_HOLD_MOVE_MS,
  type HomeVm,
} from '../../lib/homeVm'
import { fetchWithin, vmStreamState, VM_FRAME_TIMEOUT_MS, VM_STALE_MS, type VmStreamState } from '../../lib/vmStream'

const TYPE_FLUSH_MS = 250

function blobToDataUrl(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const fr = new FileReader()
    fr.onload = () => resolve(String(fr.result))
    fr.onerror = () => reject(fr.error)
    fr.readAsDataURL(blob)
  })
}
const WHEEL_FLUSH_MS = 250
// Something for a phone keyboard's backspace to delete: an EMPTY input sends
// no deleteContentBackward on some keyboards. Never sent to the VM.
const SENTINEL = '\u200b'

/** What the pane's toolbar can do to the VM tab. */
export type VmCtl = {
  /** Raise the keyboard (must run inside the tap: iOS). */
  focusKeyboard: () => void
  key: (key: string, mods?: string[]) => void
  open: (url: string) => void
  /** The VM's clipboard := text, then ctrl+v unless setOnly. */
  paste: (text: string, setOnly?: boolean) => Promise<string>
  /** ctrl+c in the VM (unless just=true), then its clipboard → this device. */
  copy: (opts?: { cut?: boolean; just?: boolean }) => void
}

type Mod = 'ctrl' | 'alt'

export function HomeVmView({
  vm,
  expanded = false,
  ctlRef,
  onCopyFallback,
}: {
  vm: HomeVm
  expanded?: boolean
  ctlRef?: React.Ref<VmCtl>
  /** The device clipboard refused the VM's text: offer it some other way. */
  onCopyFallback?: (text: string) => void
}) {
  const [frame, setFrame] = useState('')
  const [err, setErr] = useState('')
  const [note, setNote] = useState('')
  const [fps, setFps] = useState(0)
  const [busy, setBusy] = useState(false)
  // Sticky Ctrl/Alt from the strip: they ride the NEXT key, character or tap.
  const [sticky, setSticky] = useState<Mod[]>([])
  const stickyRef = useRef<Mod[]>([])
  const composing = useRef(false)
  const lease = useVmLease(vm.device_id)
  const inUse = leaseText(lease)
  const imgRef = useRef<HTMLImageElement>(null)
  const kbRef = useRef<HTMLInputElement>(null)
  const down = useRef<{
    x: number
    y: number
    cx: number
    cy: number
    button: number
    pointerId: number
    touch: boolean
  } | null>(null)
  // A long press: the VM's left button is held from the moment
  // the press passes VM_HOLD_MS until the finger/button lets go.
  const holdTimer = useRef<number | null>(null)
  const held = useRef<{ x: number; y: number } | null>(null)
  const lastMoveAt = useRef(0)
  const nextMove = useRef<{ x: number; y: number } | null>(null)
  const [holdAt, setHoldAt] = useState<{ left: number; top: number } | null>(null)
  const frameRef = useRef<HTMLDivElement>(null)
  const pendingText = useRef('')
  const typeTimer = useRef<number | null>(null)
  const wheelAcc = useRef(0)
  const wheelTimer = useRef<number | null>(null)
  const clickTimer = useRef<number | null>(null)
  const queue = useRef<Promise<void>>(Promise.resolve())
  const id = vm.device_id

  // ── is the picture live? (a still frame must never pass for
  // a live one). `epoch` is one connection: bumping it aborts the request
  // in flight and starts over from seq 0, which also re-reads a server or
  // VM that restarted under us. lastFrameAt is the newest frame's arrival.
  const [epoch, setEpoch] = useState(0)
  const [stream, setStream] = useState<VmStreamState>('connecting')
  const lastFrameAt = useRef(0)
  const connSince = useRef(Date.now())
  const reconnectAt = useRef(0)
  const reconnect = useCallback(() => {
    const now = Date.now()
    connSince.current = now
    reconnectAt.current = now
    setEpoch(e => e + 1)
  }, [])

  // ── frame loop: one long-poll at a time; paused while the tab is hidden ──
  useEffect(() => {
    let stopped = false
    let seq = 0
    const outer = new AbortController()
    const stamps: number[] = []
    const loop = async () => {
      while (!stopped) {
        if (document.hidden) {
          await new Promise(r => setTimeout(r, 500))
          continue
        }
        try {
          // A dead connection never settles on its own: give each poll a deadline.
          const r = await fetchWithin(
            `/api/devices/${encodeURIComponent(id)}/vm/frame?after=${seq}`,
            { credentials: 'include', cache: 'no-store' },
            VM_FRAME_TIMEOUT_MS,
            outer.signal,
          )
          if (stopped) break
          const s = Number(r.headers.get('X-Frame-Seq') || '0')
          if (r.status === 200) {
            const blob = await r.blob()
            if (stopped) break
            seq = s || seq + 1
            // data: not blob: -- prod's /app CSP is img-src 'self' data:.
            const next = await blobToDataUrl(blob)
            if (stopped) break
            setFrame(next)
            setErr('')
            lastFrameAt.current = Date.now()
            setStream('live')
            const now = Date.now()
            stamps.push(now)
            while (stamps.length && now - stamps[0] > 5000) stamps.shift()
            setFps(stamps.length > 1 ? Math.round(((stamps.length - 1) * 10000) / (now - stamps[0])) / 10 : 0)
          } else if (r.status === 204) {
            if (s) seq = s
          } else {
            const j = (await r.json().catch(() => ({}))) as { error?: string; seq?: number }
            if (j.seq) seq = j.seq
            setErr(j.error || `The VM screen is unavailable (HTTP ${r.status}).`)
            await new Promise(res => setTimeout(res, r.status >= 500 ? 1500 : 4000))
          }
        } catch {
          if (stopped) break
          setErr('Lost the connection to Neo. Retrying…')
          await new Promise(res => setTimeout(res, 2000))
        }
      }
    }
    void loop()
    return () => {
      stopped = true
      outer.abort()
    }
  }, [id, epoch])

  // ── the stall watch: the newest frame's AGE decides, whatever the
  // transport says (204s with no new frame are a stall too). Stale → a fresh
  // connection every VM_STALE_MS until frames flow; the banner says so.
  useEffect(() => {
    const check = () => {
      if (document.hidden) return // the loop is paused on purpose
      const now = Date.now()
      const st = vmStreamState(lastFrameAt.current, connSince.current, now)
      setStream(prev => (prev === st ? prev : st))
      if ((st === 'stale' || st === 'lost') && now - reconnectAt.current >= VM_STALE_MS) reconnect()
    }
    const t = window.setInterval(check, 1000)
    // Back on the tab, or back online: a picture more than 2s old is not
    // trusted; reconnect now instead of waiting for the watch.
    const wake = () => {
      if (document.hidden) return
      if (Date.now() - (lastFrameAt.current || connSince.current) > 2000) reconnect()
    }
    document.addEventListener('visibilitychange', wake)
    window.addEventListener('online', wake)
    window.addEventListener('focus', wake)
    return () => {
      window.clearInterval(t)
      document.removeEventListener('visibilitychange', wake)
      window.removeEventListener('online', wake)
      window.removeEventListener('focus', wake)
    }
  }, [reconnect])

  // ── input: serialized, so a click never overtakes the text typed before it ──
  const call = useCallback(
    (body: Record<string, unknown> | (() => Record<string, unknown> | null)) => {
      const done = queue.current.then(async () => {
        const b = typeof body === 'function' ? body() : body
        if (!b) return { error: '' }
        setBusy(true)
        const r = await vmInput(id, b)
        setBusy(false)
        if (r.error) setErr(r.error)
        return r
      })
      queue.current = done.then(() => {})
      return done
    },
    [id],
  )
  const post = useCallback(
    (body: Record<string, unknown> | (() => Record<string, unknown> | null)) => call(body).then(() => {}),
    [call],
  )

  useEffect(() => {
    if (!note) return
    const t = window.setTimeout(() => setNote(''), 5000)
    return () => window.clearTimeout(t)
  }, [note])

  const takeSticky = (): Mod[] => {
    const m = stickyRef.current
    if (m.length) {
      stickyRef.current = []
      setSticky([])
    }
    return m
  }
  const toggleSticky = (m: Mod) => {
    const cur = stickyRef.current
    const next = cur.includes(m) ? cur.filter(x => x !== m) : [...cur, m]
    stickyRef.current = next
    setSticky(next)
  }

  const flushText = useCallback(() => {
    if (typeTimer.current) {
      window.clearTimeout(typeTimer.current)
      typeTimer.current = null
    }
    const text = pendingText.current
    pendingText.current = ''
    if (text) void post({ kind: 'type', text })
  }, [post])

  const queueText = useCallback(
    (text: string) => {
      const mods = stickyRef.current
      if (mods.length) {
        // a sticky Ctrl/Alt turns the next character into a chord
        const c = stickyChord(text[0], mods)
        stickyRef.current = []
        setSticky([])
        if (c) {
          flushText()
          void post({ kind: 'key', key: c.key, mods: c.mods })
          text = text.slice(1)
          if (!text) return
        }
      }
      pendingText.current += text
      if (typeTimer.current) window.clearTimeout(typeTimer.current)
      typeTimer.current = window.setTimeout(flushText, TYPE_FLUSH_MS)
    },
    [flushText, post],
  )

  useEffect(
    () => () => {
      // Leaving the tab sends what was typed rather than dropping it.
      if (typeTimer.current) window.clearTimeout(typeTimer.current)
      if (wheelTimer.current) window.clearTimeout(wheelTimer.current)
      if (clickTimer.current) window.clearTimeout(clickTimer.current)
      const text = pendingText.current
      pendingText.current = ''
      if (text) void sendVmInput(id, { kind: 'type', text })
    },
    [id],
  )

  const point = (cx: number, cy: number) => {
    const img = imgRef.current
    if (!img) return null
    return toVmPoint(cx, cy, img.getBoundingClientRect(), vm.screen)
  }

  const clearHoldTimer = () => {
    if (holdTimer.current) {
      window.clearTimeout(holdTimer.current)
      holdTimer.current = null
    }
  }

  // Let go of a held button. Every way a press can end routes here, so the
  // VM's button is never left down (the server also lets go after 30s).
  const releaseHold = useCallback(
    (at?: { x: number; y: number } | null) => {
      const h = held.current
      if (!h) return
      held.current = null
      nextMove.current = null
      setHoldAt(null)
      const p = at || h
      void post({ kind: 'up', x: p.x, y: p.y })
    },
    [post],
  )

  // A hidden tab or an unmount mid-hold still lets go.
  useEffect(() => {
    const onHide = () => {
      if (document.hidden) {
        clearHoldTimer()
        down.current = null
        releaseHold()
      }
    }
    document.addEventListener('visibilitychange', onHide)
    return () => {
      document.removeEventListener('visibilitychange', onHide)
      clearHoldTimer()
      const h = held.current
      held.current = null
      if (h) void sendVmInput(id, { kind: 'up', x: h.x, y: h.y })
    }
  }, [id, releaseHold])

  const startHold = () => {
    holdTimer.current = null
    const d = down.current
    if (!d || d.button !== 0) return
    flushText()
    held.current = { x: d.x, y: d.y }
    void post({ kind: 'down', x: d.x, y: d.y })
    const box = frameRef.current?.getBoundingClientRect()
    setHoldAt({ left: d.cx - (box?.left || 0), top: d.cy - (box?.top || 0) })
    try {
      navigator.vibrate?.(10)
    } catch {
      /* not on this device */
    }
  }

  const onPointerDown = (e: React.PointerEvent) => {
    if (!e.isPrimary || down.current) return
    e.preventDefault()
    const touch = e.pointerType === 'touch' || e.pointerType === 'pen'
    if (!touch) kbRef.current?.focus({ preventScroll: true })
    const p = point(e.clientX, e.clientY)
    if (!p) return
    down.current = { ...p, cx: e.clientX, cy: e.clientY, button: e.button, pointerId: e.pointerId, touch }
    try {
      ;(e.currentTarget as Element).setPointerCapture?.(e.pointerId)
    } catch {
      /* jsdom / an already-gone pointer */
    }
    clearHoldTimer()
    if (e.button === 0) holdTimer.current = window.setTimeout(startHold, VM_HOLD_MS)
  }

  const onPointerMove = (e: React.PointerEvent) => {
    const d = down.current
    if (!d || e.pointerId !== d.pointerId) return
    if (!held.current) {
      // moved before the hold fired: this is a drag (sent on release)
      if (holdTimer.current && Math.hypot(e.clientX - d.cx, e.clientY - d.cy) > VM_DRAG_PX) clearHoldTimer()
      return
    }
    const p = point(e.clientX, e.clientY)
    if (!p) return
    const box = frameRef.current?.getBoundingClientRect()
    setHoldAt({ left: e.clientX - (box?.left || 0), top: e.clientY - (box?.top || 0) })
    const now = Date.now()
    if (now - lastMoveAt.current < VM_HOLD_MOVE_MS) {
      if (nextMove.current) nextMove.current = p
      return
    }
    lastMoveAt.current = now
    // Queued moves coalesce: whatever point is newest when the queue gets
    // here is the one sent, so a slow VM never replays a backlog.
    const queued = nextMove.current
    nextMove.current = p
    if (!queued) {
      void post(() => {
        const m = nextMove.current
        nextMove.current = null
        return m && held.current ? { kind: 'move', x: m.x, y: m.y } : null
      })
    }
  }

  const endPress = (e: React.PointerEvent, cancelled: boolean) => {
    const d = down.current
    if (!d || e.pointerId !== d.pointerId) return
    down.current = null
    clearHoldTimer()
    if (held.current) {
      releaseHold(point(e.clientX, e.clientY))
      return
    }
    if (cancelled) return
    onRelease(d, e)
  }

  const onRelease = (d: NonNullable<typeof down.current>, e: React.PointerEvent) => {
    const p = point(e.clientX, e.clientY)
    if (!p) return
    // A tap does NOT raise the phone keyboard: that is the toolbar's
    // Keyboard button. Text typed so far goes before the click.
    flushText()
    const moved = Math.hypot(e.clientX - d.cx, e.clientY - d.cy)
    if (moved > VM_DRAG_PX && d.button === 0) {
      void post({ kind: 'drag', x1: d.x, y1: d.y, x2: p.x, y2: p.y })
      return
    }
    const stuck = takeSticky()
    const mods = [
      (e.ctrlKey || stuck.includes('ctrl')) && 'ctrl',
      e.shiftKey && 'shift',
      (e.altKey || stuck.includes('alt')) && 'alt',
      e.metaKey && 'meta',
    ].filter(Boolean)
    if (d.button !== 0) {
      void post({ kind: 'click', x: d.x, y: d.y, count: 1, button: d.button === 2 ? 3 : 2, mods })
      return
    }
    // A left click waits VM_DOUBLE_MS for a second one, so a double-click
    // reaches the VM as ONE double-click (xdotool count 2), not 1 + 2.
    if (clickTimer.current) {
      // a second release inside VM_DOUBLE_MS of the first: ONE double-click
      window.clearTimeout(clickTimer.current)
      clickTimer.current = null
      void post({ kind: 'click', x: d.x, y: d.y, count: 2, button: 1, mods })
      return
    }
    clickTimer.current = window.setTimeout(() => {
      clickTimer.current = null
      void post({ kind: 'click', x: d.x, y: d.y, count: 1, button: 1, mods })
    }, VM_DOUBLE_MS)
  }

  const onWheel = (e: React.WheelEvent) => {
    wheelAcc.current += e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY
    if (wheelTimer.current) return
    const p = point(e.clientX, e.clientY)
    wheelTimer.current = window.setTimeout(() => {
      wheelTimer.current = null
      const step = wheelSteps(wheelAcc.current)
      wheelAcc.current = 0
      if (!step) return
      flushText()
      if (p) void post({ kind: 'move', x: p.x, y: p.y })
      void post({ kind: 'scroll', ...step })
    }, WHEEL_FLUSH_MS)
  }

  // ── clipboard ──
  const paste = useCallback(
    async (raw: string, setOnly = false): Promise<string> => {
      const text = raw.replace(/\r?\n$/, '')
      if (!text) return ''
      if (text.length > VM_CLIP_MAX) {
        const e = `That is ${text.length.toLocaleString()} characters; the VM clipboard takes ${VM_CLIP_MAX.toLocaleString()} at most.`
        setErr(e)
        return e
      }
      flushText()
      const r = await call({ kind: 'clip_set', text, paste: !setOnly })
      if (!r.error) setNote(setOnly ? 'On the VM clipboard. Ctrl+V in the VM pastes it.' : 'Pasted into the VM.')
      return r.error
    },
    [call, flushText],
  )

  // The device write starts NOW (inside the tap / keypress), with the VM's
  // text as a promise: iOS only allows that shape.
  const copy = useCallback(
    (opts: { cut?: boolean; just?: boolean } = {}) => {
      flushText()
      const text = call({ kind: 'clip_get', copy: !opts.just, cut: !!opts.cut }).then(r =>
        r.error || r.text == null ? null : r.text,
      )
      void writeDeviceClipboard(text).then(async ok => {
        const t = await text
        if (t == null) return
        if (!t) {
          setNote("The VM's clipboard is empty. Select something in the VM first.")
          return
        }
        if (ok) setNote(`Copied ${t.length} character${t.length === 1 ? '' : 's'} from the VM to this device.`)
        else onCopyFallback?.(t)
      })
    },
    [call, flushText, onCopyFallback],
  )

  const sendKey = useCallback(
    (key: string, mods: string[] = []) => {
      flushText()
      const stuck = takeSticky()
      const all = [...mods, ...stuck.filter(m => !mods.includes(m))]
      void post({ kind: 'key', key, mods: all })
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [flushText, post],
  )

  const resetKb = (el: HTMLInputElement) => {
    el.value = SENTINEL
    try {
      el.setSelectionRange(1, 1)
    } catch {
      /* not focusable yet */
    }
  }

  useImperativeHandle(
    ctlRef,
    () => ({
      focusKeyboard: () => {
        const el = kbRef.current
        if (!el) return
        el.focus({ preventScroll: true })
        resetKb(el)
      },
      key: sendKey,
      open: (u: string) => {
        const v = u.trim()
        if (!v) return
        flushText()
        void post({ kind: 'open', url: /^[a-z]+:/i.test(v) ? v : `https://${v}` })
      },
      paste,
      copy,
    }),
    [sendKey, flushText, post, paste, copy],
  )

  // beforeinput is where a phone keyboard's typing really arrives (keydown
  // says "Unidentified"). React has no faithful synthetic for it: native.
  useEffect(() => {
    const el = kbRef.current
    if (!el) return
    const onBefore = (e: Event) => {
      const ie = e as InputEvent
      if (composing.current || ie.isComposing) return // compositionend sends it
      switch (ie.inputType) {
        case 'insertText':
        case 'insertReplacementText':
          if (ie.data) queueText(ie.data)
          break
        case 'deleteContentBackward':
          sendKey('Backspace')
          break
        case 'deleteContentForward':
          sendKey('Delete')
          break
        case 'insertLineBreak':
        case 'insertParagraph':
          sendKey('Enter')
          break
        default:
          return // paste etc.: their own handlers
      }
      e.preventDefault()
    }
    const onStart = () => {
      composing.current = true
    }
    const onEnd = (e: Event) => {
      composing.current = false
      const data = (e as CompositionEvent).data || el.value.replace(new RegExp(SENTINEL, 'g'), '')
      resetKb(el)
      if (data) queueText(data)
    }
    el.addEventListener('beforeinput', onBefore)
    el.addEventListener('compositionstart', onStart)
    el.addEventListener('compositionend', onEnd)
    return () => {
      el.removeEventListener('beforeinput', onBefore)
      el.removeEventListener('compositionstart', onStart)
      el.removeEventListener('compositionend', onEnd)
    }
  }, [queueText, sendKey])

  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (composing.current || e.nativeEvent.isComposing) return
    const k = vmKey(e)
    if (!k) return // plain text: arrives through beforeinput / input
    if (k.kind === 'paste') return // the browser fires onPaste
    e.preventDefault()
    if (k.kind === 'copy') {
      copy({ cut: k.cut })
      return
    }
    sendKey(k.key, k.mods)
  }

  // The fallback when no beforeinput came: whatever reached the input.
  const onInput = (e: React.FormEvent<HTMLInputElement>) => {
    if (composing.current) return
    const el = e.currentTarget
    const raw = el.value
    const text = raw.replace(new RegExp(SENTINEL, 'g'), '')
    resetKb(el)
    if (text) queueText(text)
    else if (!raw) sendKey('Backspace') // the sentinel itself was deleted
  }

  const onPaste = (e: React.ClipboardEvent<HTMLInputElement>) => {
    e.preventDefault()
    const text = e.clipboardData.getData('text/plain') || e.clipboardData.getData('text')
    if (text) void paste(text)
  }

  const stripKey = (key: string) => () => sendKey(key)
  const keepFocus = (e: React.SyntheticEvent) => e.preventDefault()
  const stripBtn =
    'shrink-0 rounded-pill border border-line bg-paper px-2.5 py-1 text-2xs font-medium text-ink hover:bg-bubble ' +
    'focus:outline-none focus-visible:ring-2 focus-visible:ring-blue'

  const host = (vm.label || '').split(' · ')[0]

  return (
    <div data-testid="home-vm" className={clsx('flex min-h-0 flex-col', expanded && 'flex-1')}>
      {inUse && lease?.lease && (
        <div data-testid="home-vm-lease" className="mb-1.5 truncate rounded-pill bg-bubble px-3 py-1 text-2xs text-ink-soft">
          <a href={`${(import.meta.env.BASE_URL || '/').replace(/\/$/, '')}/tasks/${lease.lease.task}`} className="underline">
            {inUse}
          </a>
        </div>
      )}
      <div
        data-no-dock-swipe
        data-testid="home-vm-frame"
        ref={frameRef}
        className={clsx(
          'pin-card-solid relative overflow-hidden rounded-card border border-line bg-paper',
          expanded && 'flex min-h-0 flex-1 items-center justify-center',
        )}
      >
        {frame ? (
          <img
            ref={imgRef}
            src={frame}
            alt={`Home VM on ${host}`}
            draggable={false}
            onPointerDown={onPointerDown}
            onPointerMove={onPointerMove}
            onPointerUp={e => endPress(e, false)}
            onPointerCancel={e => endPress(e, true)}
            onLostPointerCapture={e => endPress(e, true)}
            onWheel={onWheel}
            onContextMenu={e => e.preventDefault()}
            style={{ touchAction: 'none', WebkitTouchCallout: 'none', WebkitUserSelect: 'none', userSelect: 'none' }}
            className={clsx(
              'block cursor-pointer select-none transition-opacity',
              expanded ? 'max-h-full max-w-full' : 'w-full',
              (stream === 'stale' || stream === 'lost') && 'opacity-50',
            )}
          />
        ) : (
          <div className="flex aspect-[16/10] flex-col items-center justify-center gap-2 text-2xs text-ink-muted">
            <span className="flex items-center gap-2">
              <Monitor size={16} className="animate-pulse" />
              {err || 'Connecting to the home VM…'}
            </span>
            {stream === 'lost' && (
              <button
                type="button"
                onClick={reconnect}
                data-testid="home-vm-reconnect"
                className="inline-flex items-center gap-1 rounded-pill bg-blue px-3 py-1 text-2xs font-semibold text-on-blue hover:opacity-90"
              >
                <ArrowClockwise size={12} weight="bold" />
                Reconnect
              </button>
            )}
          </div>
        )}
        {frame && (stream === 'stale' || stream === 'lost') && (
          // A still picture must not pass for a live one.
          <div
            data-testid="home-vm-stream-state"
            role="status"
            className="absolute inset-x-0 top-0 flex items-center justify-center gap-2 bg-amber-50/95 px-3 py-1.5 text-2xs font-medium text-amber-900 shadow-soft"
          >
            {stream === 'stale' ? (
              <>
                <ArrowClockwise size={12} className="animate-spin" />
                <span>The VM screen stopped updating. Reconnecting…</span>
              </>
            ) : (
              <>
                <span className="truncate">
                  Connection to the home VM lost{err ? `: ${err}` : ''}. Still retrying; this picture is old.
                </span>
                <button
                  type="button"
                  onClick={reconnect}
                  data-testid="home-vm-reconnect"
                  className="inline-flex shrink-0 items-center gap-1 rounded-pill bg-blue px-2.5 py-0.5 text-2xs font-semibold text-on-blue hover:opacity-90"
                >
                  <ArrowClockwise size={12} weight="bold" />
                  Reconnect
                </button>
              </>
            )}
          </div>
        )}
        {holdAt && (
          <span
            data-testid="home-vm-hold"
            aria-hidden
            className="pointer-events-none absolute h-12 w-12 -translate-x-1/2 -translate-y-1/2 animate-pulse rounded-full border-2 border-teal-400 bg-teal-400/20"
            style={{ left: holdAt.left, top: holdAt.top }}
          />
        )}
        <input
          ref={kbRef}
          data-testid="home-vm-kb"
          data-pane-kb
          aria-label="Type into the home VM"
          onKeyDown={onKeyDown}
          onInput={onInput}
          onPaste={onPaste}
          onFocus={e => resetKb(e.currentTarget)}
          inputMode="text"
          enterKeyHint="send"
          autoCapitalize="off"
          autoCorrect="off"
          autoComplete="off"
          spellCheck={false}
          className="absolute -left-[9999px] top-0 h-px w-px opacity-0"
        />
      </div>
      <div
        role="toolbar"
        aria-label="Keys for the home VM"
        data-testid="home-vm-keys"
        className="flex gap-1 overflow-x-auto pt-1.5"
      >
        <button type="button" onPointerDown={keepFocus} onMouseDown={keepFocus} onClick={stripKey('Escape')} className={stripBtn}>
          Esc
        </button>
        <button type="button" onPointerDown={keepFocus} onMouseDown={keepFocus} onClick={stripKey('Tab')} className={stripBtn}>
          Tab
        </button>
        {(['ctrl', 'alt'] as Mod[]).map(m => (
          <button
            key={m}
            type="button"
            aria-pressed={sticky.includes(m)}
            title={`${m === 'ctrl' ? 'Ctrl' : 'Alt'} for the next key or tap`}
            onPointerDown={keepFocus}
            onMouseDown={keepFocus}
            onClick={() => toggleSticky(m)}
            className={clsx(stripBtn, sticky.includes(m) && 'border-blue bg-blue text-on-blue hover:bg-blue')}
          >
            {m === 'ctrl' ? 'Ctrl' : 'Alt'}
          </button>
        ))}
        {(
          [
            ['ArrowLeft', ArrowLeft, 'Left'],
            ['ArrowUp', ArrowUp, 'Up'],
            ['ArrowDown', ArrowDown, 'Down'],
            ['ArrowRight', ArrowRight, 'Right'],
          ] as const
        ).map(([k, Icon, label]) => (
          <button
            key={k}
            type="button"
            aria-label={label}
            onPointerDown={keepFocus}
            onMouseDown={keepFocus}
            onClick={stripKey(k)}
            className={stripBtn}
          >
            <Icon size={12} />
          </button>
        ))}
        <button type="button" onPointerDown={keepFocus} onMouseDown={keepFocus} onClick={stripKey('Enter')} className={stripBtn}>
          Enter
        </button>
      </div>
      <p className={clsx('pt-1.5 text-2xs', err ? 'text-amber-700' : 'text-ink-muted')} aria-live="polite">
        {err && frame
          ? err
          : note ||
            `Home VM on ${host}${fps ? ` · ${fps} fps` : ''}${busy ? ' · sending…' : ''}. Click it and type, or tap the keyboard button; press and hold to hold the VM's mouse. What you type or paste is never logged.`}
      </p>
    </div>
  )
}
