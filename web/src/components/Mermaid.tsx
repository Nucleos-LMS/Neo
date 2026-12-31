import { useEffect, useId, useRef, useState } from 'react'

/**
 * Renders a Mermaid diagram from its source text. Neo writes architecture
 * explanations as ```mermaid fenced blocks; without this they'd show as raw
 * code. Markdown.tsx routes any `language-mermaid` fence here.
 *
 * Why it's safe under the /app CSP (`script-src 'self'`, `style-src 'self'
 * 'unsafe-inline'`):
 *   - mermaid is BUNDLED (dynamic import from node_modules), never a CDN, so
 *     'self' scripts cover it and it needs no 'unsafe-eval' for the diagram
 *     types Neo produces (flowchart / sequence / class / state).
 *   - the SVG it emits carries an inline <style> + style="" attributes, which
 *     'unsafe-inline' in style-src permits. securityLevel:'strict' runs the
 *     output through DOMPurify, so injecting it via innerHTML is XSS-safe.
 *
 * The diagram is themed from the app's own CSS tokens (light + dark), read at
 * render time, and re-renders when the color scheme flips.
 */

// mermaid is heavy (~half a MB); load it lazily so it code-splits into its own
// chunk and only downloads the first time a diagram actually appears.
let mermaidPromise: Promise<typeof import('mermaid').default> | null = null
function loadMermaid() {
  if (!mermaidPromise) {
    mermaidPromise = import('mermaid').then(m => m.default)
  }
  return mermaidPromise
}

function cssVar(name: string, fallback: string): string {
  if (typeof window === 'undefined') return fallback
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return v || fallback
}

/** Map the app's design tokens onto mermaid's `base` theme so diagrams read as
 *  part of the UI in both light and dark. */
function themeVariables() {
  const ink = cssVar('--color-ink', '#102E50')
  const inkSoft = cssVar('--color-ink-soft', '#334155')
  const inkMuted = cssVar('--color-ink-muted', '#64748B')
  const line = cssVar('--color-line', '#E2E8F0')
  const line2 = cssVar('--color-line2', '#CBD5E1')
  const surface = cssVar('--color-surface', '#FFFFFF')
  const echoSoft = cssVar('--color-echo-soft', '#E0F7FB')
  const teal = cssVar('--color-teal', '#0099B8')
  return {
    fontFamily: '"Inter", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
    fontSize: '14px',
    // node fills / borders / text
    primaryColor: echoSoft,
    primaryBorderColor: teal,
    primaryTextColor: ink,
    secondaryColor: surface,
    secondaryBorderColor: line2,
    secondaryTextColor: ink,
    tertiaryColor: surface,
    tertiaryBorderColor: line,
    tertiaryTextColor: inkSoft,
    // edges + labels
    lineColor: inkMuted,
    textColor: ink,
    // sequence/actor bits derive from these
    actorBkg: echoSoft,
    actorBorder: teal,
    actorTextColor: ink,
    signalColor: inkSoft,
    signalTextColor: ink,
    labelBoxBkgColor: surface,
    labelBoxBorderColor: line2,
    noteBkgColor: cssVar('--color-yellow-soft', '#FEF9C3'),
    noteBorderColor: line2,
    noteTextColor: ink,
    // notes/clusters
    clusterBkg: 'transparent',
    clusterBorder: line2,
    edgeLabelBackground: surface,
    background: surface,
    mainBkg: echoSoft,
    nodeBorder: teal,
  }
}

function currentSchemeKey(): string {
  if (typeof window === 'undefined') return 'light'
  const attr = document.documentElement.getAttribute('data-theme')
  if (attr) return attr
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}

export function Mermaid({ chart }: { chart: string }) {
  const [svg, setSvg] = useState('')
  const [error, setError] = useState('')
  const [scheme, setScheme] = useState(currentSchemeKey)
  const rawId = useId()
  const domId = 'mmd-' + rawId.replace(/[^a-zA-Z0-9]/g, '')
  const containerRef = useRef<HTMLDivElement>(null)

  // Re-render when the color scheme flips (system preference OR explicit
  // [data-theme] toggle), so the diagram's palette tracks the app.
  useEffect(() => {
    const mq = window.matchMedia('(prefers-color-scheme: dark)')
    const onChange = () => setScheme(currentSchemeKey())
    mq.addEventListener('change', onChange)
    const obs = new MutationObserver(onChange)
    obs.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
    return () => {
      mq.removeEventListener('change', onChange)
      obs.disconnect()
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    loadMermaid()
      .then(async mermaid => {
        mermaid.initialize({
          startOnLoad: false,
          securityLevel: 'strict',
          theme: 'base',
          themeVariables: themeVariables(),
          flowchart: { htmlLabels: true, useMaxWidth: true, curve: 'basis' },
          sequence: { useMaxWidth: true },
        })
        const { svg } = await mermaid.render(domId, chart.trim())
        if (!cancelled) {
          setSvg(svg)
          setError('')
        }
      })
      .catch(err => {
        if (!cancelled) setError(err?.message ? String(err.message) : String(err))
      })
    return () => {
      cancelled = true
    }
    // re-run on chart edit and on theme flip
  }, [chart, domId, scheme])

  if (error) {
    // Never lose the owner's content to a syntax slip: fall back to the source,
    // with a quiet note so a broken diagram is obvious rather than silent.
    return (
      <div className="my-2 space-y-1">
        <div className="text-2xs font-medium text-ink-muted">
          diagram couldn't render — showing source
        </div>
        <pre className="overflow-x-auto rounded-card border border-line bg-bubble/60 p-3 text-[13px] leading-relaxed">
          {chart}
        </pre>
      </div>
    )
  }

  if (!svg) {
    return (
      <div className="my-2 rounded-card border border-line bg-surface/40 px-3 py-4 text-2xs text-ink-muted">
        Rendering diagram…
      </div>
    )
  }

  return (
    <div
      ref={containerRef}
      className="mermaid-diagram my-2 overflow-x-auto rounded-card border border-line bg-surface px-3 py-3"
      // SVG is DOMPurify-sanitized by mermaid (securityLevel:'strict').
      dangerouslySetInnerHTML={{ __html: svg }}
    />
  )
}
