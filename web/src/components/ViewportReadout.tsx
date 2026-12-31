import { useEffect, useState } from 'react'
import { measureViewportNow, subscribeViewport, type ViewportReadout as Readout } from '../lib/appViewport'

/**
 * Settings -> General -> Screen readout. The layout fixes in
 * lib/appViewport depend on numbers only the real phone can produce (a
 * Chromium screenshot cannot reproduce WebKit's home-screen viewport), so
 * they are shown here, collapsed, with a Copy button — instead of the red
 * overlay that was removed. Read-only; changes nothing.
 */
export function ViewportReadout() {
  const [r, setR] = useState<Readout | null>(null)
  const [copied, setCopied] = useState(false)
  useEffect(() => {
    const update = () => setR(measureViewportNow())
    update()
    window.addEventListener('resize', update)
    const off = subscribeViewport(update)
    return () => {
      window.removeEventListener('resize', update)
      off()
    }
  }, [])
  if (!r) return null
  const text = [
    `screen ${r.screenW}x${r.screenH} @${r.dpr}x`,
    `inner ${r.innerW}x${r.innerH} (full ${r.fullInner})`,
    `visualViewport h=${r.vvH ?? '-'} top=${r.vvTop ?? '-'}`,
    `safe-area top=${r.sat} bottom=${r.sab}`,
    `home-screen app=${r.standalone ? 'yes' : 'no'} keyboard=${r.keyboard ? 'up' : 'down'}`,
    `--app-sab=${r.appSab}`,
    `ua ${navigator.userAgent}`,
  ].join('\n')
  return (
    <details className="mt-6 rounded-card border border-line bg-paper p-5" data-testid="viewport-readout">
      <summary className="cursor-pointer text-[15px] font-medium text-ink">Screen readout</summary>
      <p className="mt-1 text-[12px] text-ink-muted">
        If the layout looks off on your phone, copy this and send it to Neo.
      </p>
      <pre className="mt-3 whitespace-pre-wrap break-all rounded-lg bg-canvas p-3 font-mono text-[11px] leading-relaxed text-ink">{text}</pre>
      <button
        type="button"
        className="mt-2 rounded-lg border border-line px-3 py-1.5 text-[13px] text-ink"
        onClick={() => {
          void navigator.clipboard?.writeText(text).then(() => setCopied(true), () => {})
        }}
      >
        {copied ? 'Copied' : 'Copy'}
      </button>
    </details>
  )
}
