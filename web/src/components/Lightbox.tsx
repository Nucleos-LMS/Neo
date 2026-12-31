import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { X, MagnifyingGlassPlus, MagnifyingGlassMinus, ArrowsOut, DownloadSimple } from '@phosphor-icons/react'
import { attachmentDownloadHref, attachmentFileName } from '../lib/attachmentUrl'
import { ImageUnavailable, useImageFailure } from './AttachmentImage'

/**
 * Full-size image viewer: fixed overlay portaled to <body> so no card
 * overflow can crop it. Esc or a tap on the backdrop closes.
 *
 * The image opens fit-to-viewport and is ZOOMABLE from there — a dense
 * screenshot is unreadable at fit-width on a phone, which is the whole
 * reason someone opens it. Pinch, double-tap, wheel/trackpad and the
 * on-screen buttons all drive the same transform; drag pans once zoomed.
 *
 * DOWNLOAD: the viewer is where someone looks
 * at a file they then want on another machine, and it had no way out. A task
 * attachment gets a Download link to its `?download=1` URL (the server then
 * sends Content-Disposition: attachment). `downloadUrl` is the ORIGINAL url
 * (with its sig=) when the caller shows a sig-stripped `src`; any other
 * same-origin image downloads straight from `src`.
 */

const MIN_SCALE = 1
const MAX_SCALE = 8
const DOUBLE_TAP_MS = 300
const DOUBLE_TAP_SLOP = 24

type View = { scale: number; x: number; y: number }

const FIT: View = { scale: 1, x: 0, y: 0 }

export function lightboxDownload(src: string, downloadUrl?: string): { href: string; name: string } | null {
  const from = downloadUrl || src
  const href = attachmentDownloadHref(from)
  if (href) return { href, name: attachmentFileName(from) || 'download' }
  // A same-origin file that is not a task attachment (a data: or blob: image,
  // /static/...): the download attribute is honoured there. Cross-origin
  // images are skipped — the browser would only navigate to them.
  try {
    const u = new URL(from, window.location.href)
    if (u.protocol === 'data:' || u.protocol === 'blob:' || u.origin === window.location.origin) {
      const last = u.pathname.split('/').filter(Boolean).pop()
      return { href: from, name: (last && !u.protocol.startsWith('data') ? decodeURIComponent(last) : '') || 'image' }
    }
  } catch {
    /* not a URL */
  }
  return null
}

export function Lightbox({
  src,
  alt,
  onClose,
  downloadUrl,
}: {
  src: string
  alt?: string
  onClose: () => void
  /** The file's own URL (keeps sig=) when `src` is a cache-stable variant. */
  downloadUrl?: string
}) {
  const download = lightboxDownload(src, downloadUrl)
  const [view, setView] = useState<View>(FIT)
  // Buttons and keys animate; a live pinch must not, or the image lags the fingers.
  const [animate, setAnimate] = useState(false)
  const imgRef = useRef<HTMLImageElement | null>(null)
  // The viewer of a file that cannot load says so, rather than
  // a broken glyph on black.
  const { failed: imgFailed, markFailed, markLoaded, ref: failRef } = useImageFailure(src)
  const setImg = useCallback((el: HTMLImageElement | null) => {
    imgRef.current = el
    failRef(el)
  }, [failRef])
  const overlayRef = useRef<HTMLDivElement | null>(null)
  const viewRef = useRef<View>(FIT)
  viewRef.current = view

  // Zooming past the image's own pixels shows no new detail and the
  // composited layer grows as scale x devicePixelRatio — on a full-res
  // phone photo that blows past mobile WebKit's texture budget and the
  // browser kills the page. Capped per-image once it loads.
  const maxScale = useRef(MAX_SCALE)

  // Live pointers, so pinch works with the same handlers as drag.
  const pointers = useRef(new Map<number, { x: number; y: number }>())
  const pinch = useRef<{ dist: number; scale: number } | null>(null)
  const drag = useRef<{ x: number; y: number; ox: number; oy: number } | null>(null)
  const lastTap = useRef<{ t: number; x: number; y: number } | null>(null)
  // A pan must not be read as "tapped the backdrop to close".
  const moved = useRef(false)

  /**
   * Keep the image overlapping the viewport. The bounds come from the
   * element's LAID-OUT size (object-contain already fit it), so they stay
   * right for portrait screenshots and wide charts alike.
   */
  const clamp = useCallback((v: View): View => {
    const el = imgRef.current
    const scale = Math.min(maxScale.current, Math.max(MIN_SCALE, v.scale))
    if (!el) return { scale, x: 0, y: 0 }
    const maxX = Math.max(0, (el.clientWidth * scale - window.innerWidth) / 2)
    const maxY = Math.max(0, (el.clientHeight * scale - window.innerHeight) / 2)
    return {
      scale,
      x: Math.min(maxX, Math.max(-maxX, v.x)),
      y: Math.min(maxY, Math.max(-maxY, v.y)),
    }
  }, [])

  /** Zoom to `next`, holding the point under (cx, cy) still on screen. */
  const zoomAt = useCallback(
    (next: number, cx: number, cy: number) => {
      setView(prev => {
        const scale = Math.min(maxScale.current, Math.max(MIN_SCALE, next))
        // Focal point relative to the overlay centre, which is the
        // transform-origin.
        const fx = cx - window.innerWidth / 2
        const fy = cy - window.innerHeight / 2
        const k = scale / prev.scale
        return clamp({ scale, x: fx - k * (fx - prev.x), y: fy - k * (fy - prev.y) })
      })
    },
    [clamp],
  )

  const zoomBy = useCallback(
    (factor: number) => {
      setAnimate(true)
      zoomAt(viewRef.current.scale * factor, window.innerWidth / 2, window.innerHeight / 2)
    },
    [zoomAt],
  )

  const fit = useCallback(() => {
    setAnimate(true)
    setView(FIT)
  }, [])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
      else if (e.key === '+' || e.key === '=') zoomBy(1.4)
      else if (e.key === '-' || e.key === '_') zoomBy(1 / 1.4)
      else if (e.key === '0') fit()
    }
    document.addEventListener('keydown', onKey)
    // Freeze the page behind the overlay.
    const prev = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      document.removeEventListener('keydown', onKey)
      document.body.style.overflow = prev
    }
  }, [onClose, zoomBy, fit])

  // Non-passive, because zooming has to preventDefault the page pinch.
  // React's onWheel is passive, so this one is attached by hand.
  useEffect(() => {
    const el = overlayRef.current
    if (!el) return
    const onWheel = (e: WheelEvent) => {
      e.preventDefault()
      setAnimate(false)
      // ctrlKey is how browsers report a trackpad pinch.
      const factor = Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.0025))
      zoomAt(viewRef.current.scale * factor, e.clientX, e.clientY)
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [zoomAt])

  const onPointerDown = (e: React.PointerEvent) => {
    ;(e.target as Element).setPointerCapture?.(e.pointerId)
    pointers.current.set(e.pointerId, { x: e.clientX, y: e.clientY })
    moved.current = false
    setAnimate(false)
    if (pointers.current.size === 2) {
      const [a, b] = [...pointers.current.values()]
      pinch.current = { dist: Math.hypot(a.x - b.x, a.y - b.y), scale: viewRef.current.scale }
      drag.current = null
    } else if (pointers.current.size === 1) {
      drag.current = { x: e.clientX, y: e.clientY, ox: viewRef.current.x, oy: viewRef.current.y }
    }
  }

  const onPointerMove = (e: React.PointerEvent) => {
    if (!pointers.current.has(e.pointerId)) return
    pointers.current.set(e.pointerId, { x: e.clientX, y: e.clientY })

    if (pointers.current.size >= 2 && pinch.current) {
      const [a, b] = [...pointers.current.values()]
      const dist = Math.hypot(a.x - b.x, a.y - b.y)
      if (pinch.current.dist > 0) {
        moved.current = true
        zoomAt(
          pinch.current.scale * (dist / pinch.current.dist),
          (a.x + b.x) / 2,
          (a.y + b.y) / 2,
        )
      }
      return
    }

    if (drag.current && viewRef.current.scale > 1) {
      // Read the drag origin NOW: the updater runs later, and a pointerup
      // can null drag.current in between — that deref crashed the app.
      const { x, y, ox, oy } = drag.current
      const dx = e.clientX - x
      const dy = e.clientY - y
      if (Math.abs(dx) > 3 || Math.abs(dy) > 3) moved.current = true
      setView(v => clamp({ ...v, x: ox + dx, y: oy + dy }))
    }
  }

  const endPointer = (e: React.PointerEvent) => {
    pointers.current.delete(e.pointerId)
    if (pointers.current.size < 2) pinch.current = null
    if (pointers.current.size === 0) drag.current = null
    else {
      const [p] = [...pointers.current.values()]
      drag.current = { x: p.x, y: p.y, ox: viewRef.current.x, oy: viewRef.current.y }
    }
  }

  /** Double-tap / double-click toggles between fit and a readable 2.5x. */
  const onImageClick = (e: React.MouseEvent) => {
    e.stopPropagation()
    const now = Date.now()
    const last = lastTap.current
    lastTap.current = { t: now, x: e.clientX, y: e.clientY }
    if (
      last &&
      now - last.t < DOUBLE_TAP_MS &&
      Math.hypot(e.clientX - last.x, e.clientY - last.y) < DOUBLE_TAP_SLOP
    ) {
      lastTap.current = null
      setAnimate(true)
      if (viewRef.current.scale > 1.05) setView(FIT)
      else zoomAt(2.5, e.clientX, e.clientY)
    }
  }

  const zoomed = view.scale > 1.01
  const pct = Math.round(view.scale * 100)

  return createPortal(
    <div
      ref={overlayRef}
      onClick={() => {
        // Swallow the click that ended a pan or pinch.
        if (moved.current) {
          moved.current = false
          return
        }
        onClose()
      }}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={endPointer}
      onPointerCancel={endPointer}
      role="dialog"
      aria-modal="true"
      className="fixed inset-0 z-[120] flex touch-none items-center justify-center overflow-hidden bg-black/80 backdrop-blur-sm"
      style={{ touchAction: 'none' }}
    >
      {download && (
        <a
          href={download.href}
          download={download.name}
          onClick={e => e.stopPropagation()}
          onPointerDown={e => e.stopPropagation()}
          aria-label={`Download ${download.name}`}
          title={`Download ${download.name}`}
          data-testid="lightbox-download"
          className="absolute right-16 z-10 inline-flex h-9 items-center gap-1.5 rounded-pill bg-white/10 px-3.5 text-sm font-medium text-white transition-colors hover:bg-white/20 focus:outline-none focus-visible:ring-2 focus-visible:ring-white"
          style={{ top: 'calc(env(safe-area-inset-top, 0px) + 1rem)' }}
        >
          <DownloadSimple size={18} weight="bold" />
          <span>Download</span>
        </a>
      )}

      <button
        type="button"
        onClick={onClose}
        aria-label="Close"
        className="absolute right-4 z-10 inline-flex h-9 w-9 items-center justify-center rounded-pill bg-white/10 text-white transition-colors hover:bg-white/20"
        // Clear of the notch / status bar on a phone.
        style={{ top: 'calc(env(safe-area-inset-top, 0px) + 1rem)' }}
      >
        <X size={18} weight="bold" />
      </button>

      {imgFailed ? (
        <ImageUnavailable
          src={downloadUrl ?? src}
          alt={alt}
          testId="lightbox-image-unavailable"
          className="!border-white/40 !text-white/80 text-sm"
        />
      ) : (
      <img
        ref={setImg}
        src={src}
        alt={alt ?? ''}
        draggable={false}
        onClick={onImageClick}
        onDoubleClick={e => e.stopPropagation()}
        onError={markFailed}
        onLoad={() => {
          markLoaded()
          const el = imgRef.current
          if (el && el.naturalWidth > 0 && el.clientWidth > 0) {
            const native = el.naturalWidth / (el.clientWidth * (window.devicePixelRatio || 1))
            maxScale.current = Math.min(MAX_SCALE, Math.max(2.5, native * 1.25))
          }
          setView(FIT)
        }}
        className="max-h-full max-w-full select-none rounded-card object-contain p-4 shadow-lift"
        style={{
          transform: `translate3d(${view.x}px, ${view.y}px, 0) scale(${view.scale})`,
          transition: animate ? 'transform 140ms ease-out' : 'none',
          cursor: zoomed ? 'grab' : 'zoom-in',
          touchAction: 'none',
        }}
      />
      )}

      <div
        onClick={e => e.stopPropagation()}
        className="absolute left-1/2 z-10 flex -translate-x-1/2 items-center gap-1 rounded-pill bg-black/60 px-1.5 py-1 text-white backdrop-blur"
        style={{ bottom: 'calc(env(safe-area-inset-bottom, 0px) + 1rem)' }}
      >
        <button
          type="button"
          onClick={() => zoomBy(1 / 1.5)}
          disabled={view.scale <= MIN_SCALE}
          aria-label="Zoom out"
          className="inline-flex h-8 w-8 items-center justify-center rounded-pill transition-colors hover:bg-white/15 disabled:opacity-35"
        >
          <MagnifyingGlassMinus size={16} weight="bold" />
        </button>
        <span className="min-w-[3.25rem] text-center text-xs tabular-nums">{pct}%</span>
        <button
          type="button"
          onClick={() => zoomBy(1.5)}
          disabled={view.scale >= maxScale.current}
          aria-label="Zoom in"
          className="inline-flex h-8 w-8 items-center justify-center rounded-pill transition-colors hover:bg-white/15 disabled:opacity-35"
        >
          <MagnifyingGlassPlus size={16} weight="bold" />
        </button>
        <button
          type="button"
          onClick={fit}
          disabled={!zoomed}
          aria-label="Fit to screen"
          className="inline-flex h-8 w-8 items-center justify-center rounded-pill transition-colors hover:bg-white/15 disabled:opacity-35"
        >
          <ArrowsOut size={16} weight="bold" />
        </button>
      </div>
    </div>,
    document.body,
  )
}
