import { useCallback, useRef, useState, type CSSProperties, type ImgHTMLAttributes, type Ref } from 'react'
import clsx from 'clsx'
import { attachmentFileName } from '../lib/attachmentUrl'

/* A picture that fails to load says so in
 * words: "Image unavailable: <name>". The browser's broken-image glyph read
 * as "every image is broken".
 *
 * The first fix only covered Markdown's <img>, and it did not hold on live
 * prod. Markdown rebuilt its react-markdown `components` map on every render,
 * so every re-render remounted every image (9 mounts per image in 30s on an earlier task).
 * Each remount reset the `failed` state, and a lazy <img> remounted
 * off-screen never retried. Three guards so that cannot happen again:
 *   1. a CONFIRMED missing file (404/410) is remembered per src for the
 *      page's life (below), so a remounted image starts as the note instead
 *      of a blank slot;
 *   2. on mount, an <img> whose load ALREADY failed (the error fired before
 *      React was listening) is caught via complete && naturalWidth === 0 and
 *      decode(), then confirmed by the probe below;
 *   3. every surface that shows a task attachment image uses this hook. */
/* Second follow-up: the note must NEVER stand over a
 * picture that exists. A load error alone is not proof: a request can be
 * cancelled during a remount or a fast scroll, a 401 can land before the
 * session is ready, a network blip can drop one image. So an error is only
 * an ATTEMPT:
 *   - the src is probed (HEAD). Only 404 / 410 is a confirmed "missing", and
 *     only that is remembered for the page's life;
 *   - anything else (200, 401, 5xx, network error) retries the image once;
 *     a second error shows the note for this mount but is NOT remembered, so
 *     the next mount tries again;
 *   - the mount-time check (complete && naturalWidth === 0, decode() rejects)
 *     never shows the note by itself: it only asks the probe, so a deferred
 *     lazy image that some engine reports as complete is left alone. */
const missingSrcs = new Set<string>()

export type ProbeResult = 'missing' | 'ok' | 'unknown'
async function defaultProbe(src: string): Promise<ProbeResult> {
  try {
    const r = await fetch(src, { method: 'HEAD', credentials: 'same-origin', cache: 'no-store' })
    if (r.status === 404 || r.status === 410) return 'missing'
    return r.ok ? 'ok' : 'unknown'
  } catch {
    return 'unknown'
  }
}
let probe: (src: string) => Promise<ProbeResult> = defaultProbe

/** Test hook: forget remembered failures between cases. */
export function _resetImageFailures() {
  missingSrcs.clear()
  probe = defaultProbe
}
/** Test hook: answer the existence probe without a network. */
export function _setImageProbe(fn: (src: string) => Promise<ProbeResult>) {
  probe = fn
}

/** True when this image has finished trying and has no pixels. */
function looksBroken(el: HTMLImageElement): boolean {
  return !!el.getAttribute('src') && el.complete && el.naturalWidth === 0
}

export function useImageFailure(src: string | undefined) {
  const [state, setState] = useState(() => ({ src, failed: !!src && missingSrcs.has(src) }))
  let failed = state.failed
  if (state.src !== src) {
    // A new src gets a fresh answer (remembered missing or not).
    failed = !!src && missingSrcs.has(src)
    setState({ src, failed })
  }
  const elRef = useRef<HTMLImageElement | null>(null)
  const retried = useRef<string | undefined>(undefined)
  const checking = useRef(false)
  const showNote = useCallback(() => setState({ src, failed: true }), [src])
  // A real load error (onError). Probe; 404/410 is missing for good, anything
  // else gets one retry before the note shows (unremembered).
  const markFailed = useCallback((ev?: unknown) => {
    if (!src || checking.current) return
    if (missingSrcs.has(src)) { showNote(); return }
    const target = (ev as { currentTarget?: unknown } | undefined)?.currentTarget
    const el = target instanceof HTMLImageElement ? target : elRef.current
    checking.current = true
    void probe(src).then(result => {
      checking.current = false
      if (result === 'missing') { missingSrcs.add(src); showNote(); return }
      if (retried.current !== src && el && el.isConnected) {
        retried.current = src
        el.setAttribute('src', src) // re-runs the browser's image load
        return
      }
      showNote()
    })
  }, [src, showNote])
  const markLoaded = useCallback(() => {
    if (src) missingSrcs.delete(src)
  }, [src])
  // Callback ref: catches a load that failed before onError was attached.
  // Only a confirmed 404/410 turns it into the note.
  const ref = useCallback((el: HTMLImageElement | null) => {
    elRef.current = el
    if (!el || !src || !looksBroken(el)) return
    const confirm = () => {
      if (!el.isConnected || !looksBroken(el)) return
      void probe(src).then(result => {
        if (result === 'missing' && el.isConnected && looksBroken(el)) { missingSrcs.add(src); showNote() }
      })
    }
    if (typeof el.decode !== 'function') { confirm(); return }
    el.decode().then(() => { /* it has pixels after all */ }, confirm)
  }, [src, showNote])
  return { failed, markFailed, markLoaded, ref }
}

/** "lead_phone_top.png", or "lead_phone_top.png" when the link
 *  points at a DIFFERENT task than the page you are on: the wrong-task link
 *  is the commonest real cause, and without the number the note reads as a
 *  false alarm next to a file that exists in this task. */
function unavailableName(src: string | undefined, alt: string | undefined): string {
  const name = (src && attachmentFileName(src)) || alt || 'image'
  const linked = /\/api\/tasks\/(\d+)\/attachments\//.exec(src ?? '')?.[1]
  const here = typeof window !== 'undefined' ? /\/tasks\/(\d+)(?:[/?#]|$)/.exec(window.location.pathname)?.[1] : undefined
  return linked && here && linked !== here ? `${name} (task ${linked})` : name
}

/** The words that replace a picture that did not load. */
export function ImageUnavailable({ src, alt, compact, className, style, testId = 'image-unavailable' }: {
  src?: string; alt?: string; compact?: boolean; className?: string; style?: CSSProperties; testId?: string
}) {
  const label = `Image unavailable: ${unavailableName(src, alt)}`
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      data-testid={testId}
      style={style}
      className={clsx(
        'inline-block rounded-card border border-dashed border-line italic text-ink-muted',
        compact ? 'overflow-hidden break-all p-0.5 text-[9px] leading-tight' : 'px-2 py-1 text-xs',
        className,
      )}
    >
      {label}
    </span>
  )
}

type ImgProps = Omit<ImgHTMLAttributes<HTMLImageElement>, 'src' | 'ref'> & {
  src: string
  /** Classes for the note, sized to stand where the picture would. */
  fallbackClassName?: string
  compact?: boolean
  imgRef?: Ref<HTMLImageElement>
}

/** An <img> for a task attachment that turns into "Image unavailable: name"
 *  when it cannot load. */
export function AttachmentImage({ src, alt, onError, onLoad, fallbackClassName, compact, imgRef, ...rest }: ImgProps) {
  const { failed, markFailed, markLoaded, ref } = useImageFailure(src)
  const setRef = useCallback((el: HTMLImageElement | null) => {
    ref(el)
    if (typeof imgRef === 'function') imgRef(el)
    else if (imgRef) (imgRef as { current: HTMLImageElement | null }).current = el
  }, [ref, imgRef])
  if (failed) {
    return <ImageUnavailable src={src} alt={alt} compact={compact} className={fallbackClassName} />
  }
  return (
    <img
      {...rest}
      ref={setRef}
      src={src}
      alt={alt}
      onLoad={e => { markLoaded(); onLoad?.(e) }}
      onError={e => { markFailed(e); onError?.(e) }}
    />
  )
}
