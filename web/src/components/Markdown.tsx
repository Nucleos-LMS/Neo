import { createContext, useContext, useState, isValidElement, type ReactNode } from 'react'
import type { Components } from 'react-markdown'
import { useInRouterContext, useNavigate } from 'react-router-dom'
import { handleMessageLinkClick } from '../lib/browserPane'
import { canonicalOwnHref } from '../lib/ownOrigins'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { DownloadSimple } from '@phosphor-icons/react'
import { stableAttachmentSrc } from '../lib/api'
import { attachmentDownloadHref, attachmentFileName } from '../lib/attachmentUrl'
import { Lightbox } from './Lightbox'
import { Mermaid } from './Mermaid'
import { ImageUnavailable, useImageFailure } from './AttachmentImage'

/** Flatten a react-markdown code node's children back to its raw text
 *  (fenced block content arrives as strings, sometimes split across nodes). */
function nodeText(children: ReactNode): string {
  if (typeof children === 'string') return children
  if (Array.isArray(children)) return children.map(nodeText).join('')
  if (isValidElement(children)) {
    return nodeText((children.props as { children?: ReactNode }).children)
  }
  return children == null || children === false ? '' : String(children)
}

/** Natural dimensions per image src, remembered after the first load
 *  (module-level — survives unmount/remount when cycling tabs). On later
 *  mounts the exact box is reserved BEFORE the image decodes, so re-entering
 *  a tab doesn't reflow the thread and wreck the reading position. The style
 *  reproduces default replaced-element sizing (natural width, capped at the
 *  container) so the loaded rendering is pixel-identical. */
const knownDims = new Map<string, { w: number; h: number }>()

/** True under a message link: an image there is already inside an <a>, and
 *  anchors cannot nest, so it skips its own link + download button (the
 *  enclosing link carries the download affordance instead). */
const InLink = createContext(false)

/** Small download button for a task attachment (hover affordance on images,
 *  trailing icon on file links). A real <a href download> to the
 *  `?download=1` URL, so it works without JS and the browser names the file. */
export function DownloadLink({ url, className, label }: {
  url: string; className?: string; label?: boolean
}) {
  const href = attachmentDownloadHref(url)
  if (!href) return null
  const name = attachmentFileName(url) || 'download'
  return (
    <a
      href={href}
      download={name}
      aria-label={`Download ${name}`}
      title={`Download ${name}`}
      data-testid="attachment-download"
      // Not a "link" for the long-press menu: it IS the download action.
      data-no-link-menu=""
      onClick={e => e.stopPropagation()}
      className={className}
    >
      <DownloadSimple size={14} weight="bold" />
      {label && <span>Download</span>}
    </a>
  )
}

function MdImage({ src, alt }: { src?: unknown; alt?: string }) {
  const stable = typeof src === 'string' ? stableAttachmentSrc(src) : undefined
  const dims = stable ? knownDims.get(stable) : undefined
  // Attachment images can take a while server-side; an invisible slot reads
  // as "nothing there". Show the rainbow motif while the bytes arrive
  // (90s image loads with zero feedback).
  const [loaded, setLoaded] = useState(false)
  // A picture that failed to load (a link to a file that was never saved, a
  // revoked share) says so in words. The hook remembers the
  // failure per src across remounts and catches a load that failed before
  // onError was attached.
  const resolvedSrc = stable ?? (typeof src === 'string' ? src : undefined)
  const { failed, markFailed, markLoaded, ref: failRef } = useImageFailure(resolvedSrc)
  const [zoomed, setZoomed] = useState(false)
  const resolved = resolvedSrc
  // The ORIGINAL url (sig= kept) is what a link / download must point at.
  const original = typeof src === 'string' ? src : undefined
  const inLink = useContext(InLink)
  // A task attachment is a FILE: it sits in a real <a href> so right-click /
  // long-press offer the file (and the link menu's Download), and gets a
  // hover Download button. Plain click still opens the viewer.
  const fileHref = !inLink && original && attachmentDownloadHref(original) ? original : undefined
  const img = (
      <img
        ref={failRef}
        src={resolved}
        alt={alt ?? ''}
        loading="lazy"
        decoding="async"
        onClick={fileHref ? undefined : () => loaded && resolved && setZoomed(true)}
        style={{
          ...(dims
            ? { width: dims.w, maxWidth: '100%', aspectRatio: `${dims.w} / ${dims.h}` }
            : {}),
          ...(loaded ? {} : dims ? {} : { minHeight: '5rem', minWidth: '12rem' }),
        }}
        onLoad={e => {
          markLoaded()
          setLoaded(true)
          const el = e.currentTarget
          if (stable && el.naturalWidth && el.naturalHeight) {
            knownDims.set(stable, { w: el.naturalWidth, h: el.naturalHeight })
          }
        }}
        onError={() => { markFailed(); setLoaded(true) }}
        className={
          'max-w-full cursor-zoom-in rounded-card border border-line transition-opacity duration-300 ' +
          (loaded ? 'opacity-100' : 'opacity-0')
        }
      />
  )
  if (failed) {
    return <ImageUnavailable src={original} alt={alt} testId="md-image-missing" />
  }
  return (
    <span className="group/mdimg relative inline-block max-w-full">
      {!loaded && (
        <span
          aria-hidden
          className="rainbow-img-loading absolute inset-x-0 top-0 block rounded-card"
        />
      )}
      {fileHref ? (
        <a
          href={fileHref}
          target="_blank"
          rel="noopener noreferrer"
          className="block max-w-full"
          onClick={e => {
            // Modifier / middle click keeps the browser default (new tab).
            if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
            e.preventDefault()
            if (loaded) setZoomed(true)
          }}
        >
          {img}
        </a>
      ) : (
        img
      )}
      {fileHref && loaded && (
        <DownloadLink
          url={fileHref}
          label
          className={
            'absolute right-2 top-2 inline-flex items-center gap-1 rounded-pill bg-black/60 px-2.5 py-1 text-xs font-medium text-white shadow-soft backdrop-blur transition-opacity ' +
            'opacity-0 focus:outline-none focus-visible:opacity-100 focus-visible:ring-2 focus-visible:ring-white group-hover/mdimg:opacity-100 ' +
            // Touch has no hover: the viewer's Download button is the path
            // there, and an invisible tap target over the photo would steal taps.
            '[@media(hover:none)]:hidden'
          }
        />
      )}
      {zoomed && resolved && (
        <Lightbox src={resolved} alt={alt} downloadUrl={original} onClose={() => setZoomed(false)} />
      )}
    </span>
  )
}

/**
 * Some message bodies arrive in Slack's "mrkdwn" link syntax —
 * `<mailto:a@b.com|a@b.com>`, `<https://x|label>`, `<#C123|chan>`,
 * `<@U123|name>` — which standard Markdown renders as raw `<…>` text (and the
 * stray angle brackets also trip up nearby `**bold**`). Convert those to
 * normal Markdown links before rendering.
 */
function slackToMarkdown(src: string): string {
  return src
    .replace(/<mailto:([^|>]+)\|([^>]+)>/g, '[$2](mailto:$1)')
    .replace(/<mailto:([^>]+)>/g, '[$1](mailto:$1)')
    .replace(/<tel:([^|>]+)\|([^>]+)>/g, '[$2](tel:$1)')
    .replace(/<(https?:\/\/[^|>]+)\|([^>]+)>/g, '[$2]($1)')
    .replace(/<(https?:\/\/[^>]+)>/g, '$1')
    .replace(/<#[^|>]+\|([^>]+)>/g, '#$1')
    .replace(/<@[^|>]+\|([^>]+)>/g, '@$1')
    .replace(/<@([A-Z0-9]+)>/g, '@$1')
}

/**
 * Renders a message body as Markdown (GitHub-flavored: bold, italics, lists,
 * links, code, tables, etc.). Neo writes Markdown, so the chat needs to
 * render it instead of showing raw `**stars**` and `- dashes`.
 *
 * react-markdown produces React elements (no dangerouslySetInnerHTML), so
 * it's CSP-safe. The component map below styles each node with the app's
 * design tokens and keeps spacing tight for a chat bubble.
 */
const LINK_CLASS =
  'font-medium text-echo-deep underline decoration-echo/40 underline-offset-2 hover:decoration-echo-deep'
const APP_BASE = (import.meta.env.BASE_URL || '/').replace(/\/$/, '')

/** A link in a message. A page of THIS app navigates in-app; an
 *  outside link opens the right-hand browser pane in a thread;
 *  modifier-click still opens a normal tab. target=_blank stays on the
 *  element so the browser default for files and modifier-clicks is a new
 *  tab — the click handler is what keeps own-app links in this window. */
function LinkAnchor({ href: raw, children, navigate }: {
  href?: string; children?: ReactNode; navigate: (path: string) => void
}) {
  // A link to this instance's OLD hostname goes to the current one instead.
  const href = canonicalOwnHref(raw)
  return (
    <>
      <a
        href={href}
        target="_blank"
        rel="noopener noreferrer"
        onClick={e => handleMessageLinkClick(e, href, navigate)}
        className={LINK_CLASS}
      >
        <InLink.Provider value={true}>{children}</InLink.Provider>
      </a>
      {/* A link to a task attachment also gets a one-click download:
          opening it only ever previewed the file. */}
      {href && attachmentDownloadHref(href) && (
        <DownloadLink
          url={href}
          className="ml-1 inline-flex translate-y-[2px] items-center rounded p-0.5 text-ink-muted hover:bg-bubble hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sage"
        />
      )}
    </>
  )
}

function RouterLink(props: { href?: string; children?: ReactNode }) {
  const navigate = useNavigate()
  return <LinkAnchor {...props} navigate={p => navigate(p)} />
}

/** Outside a router (previews, isolated tests) an own-app link is a plain
 *  same-window load of the page. */
const loadInWindow = (path: string) => window.location.assign(APP_BASE + path)

function MessageLink(props: { href?: string; children?: ReactNode }) {
  return useInRouterContext() ? <RouterLink {...props} /> : <LinkAnchor {...props} navigate={loadInWindow} />
}

/** The exact string react-markdown parsed, for list items to read their
 *  literal ordinal from (see OrderedItem). */
const MdSource = createContext('')

/** Markdown parsing discards per-item ordinals (mdast keeps only the list's
 *  `start`, then auto-increments), so "1. / 2. / 5." would render "1,2,3".
 *  To preserve the model's EXACT numbers (sequential or not), each list item
 *  recovers its literal number from the source at its parsed offset and pins
 *  it with <li value=N> (no-op for bullet items: no leading digit). */
function OrderedItem({ node, children }: { node?: unknown; children?: ReactNode }) {
  const src = useContext(MdSource)
  const off = (node as { position?: { start?: { offset?: number } } })?.position?.start?.offset
  const m = off == null ? null : /^\s*(\d+)[.)]/.exec(src.slice(off))
  return <li value={m ? Number(m[1]) : undefined} className="leading-relaxed">{children}</li>
}

const REMARK_PLUGINS = [remarkGfm]

/** The component map is built ONCE, at module scope. Built inline in render,
 *  every re-render handed react-markdown new component types, so React
 *  remounted every node of every message on every re-render: images
 *  reloaded, and a failed image's "Image unavailable" note was reset to a
 *  blank lazy <img> (9 remounts per image in 30s on live). */
const MD_COMPONENTS: Components = {
  p: ({ children }) => <p className="leading-relaxed break-words">{children}</p>,
  strong: ({ children }) => (
    <strong className="font-semibold text-ink">{children}</strong>
  ),
  em: ({ children }) => <em className="italic">{children}</em>,
  a: ({ children, href }) => <MessageLink href={href}>{children}</MessageLink>,
  ul: ({ children }) => (
    <ul className="list-disc space-y-1 pl-5 marker:text-ink-muted">{children}</ul>
  ),
  // Forward `start` (and `type`) so the model's ACTUAL numbering
  // survives — a list written "2. …/3. …" renders 2, 3, and a lone
  // "2." stays "2." instead of the browser resetting every ordered
  // list to 1 (which silently destroyed "pick option N" semantics).
  ol: ({ children, start, type }) => (
    <ol
      start={start ?? undefined}
      type={type ?? undefined}
      className="list-decimal space-y-1 pl-5 marker:text-ink-muted"
    >
      {children}
    </ol>
  ),
  // Pin each ordered item to its literal source number (no-op for
  // bullet items, whose source has no leading digit → undefined).
  li: ({ children, node }) => <OrderedItem node={node}>{children}</OrderedItem>,
  h1: ({ children }) => (
    <h1 className="text-[17px] font-semibold text-ink">{children}</h1>
  ),
  h2: ({ children }) => (
    <h2 className="text-[16px] font-semibold text-ink">{children}</h2>
  ),
  h3: ({ children }) => (
    <h3 className="text-[15px] font-semibold text-ink">{children}</h3>
  ),
  blockquote: ({ children }) => (
    <blockquote className="border-l-2 border-line2 pl-3 text-ink-soft">
      {children}
    </blockquote>
  ),
  code: ({ className, children }) => {
    // Block code carries a language- class via the fenced wrapper;
    // inline code has none. Style them differently.
    const isBlock = /language-/.test(className ?? '')
    if (isBlock) {
      return (
        <code className={`font-mono text-[13px] ${className ?? ''}`}>{children}</code>
      )
    }
    return (
      <code className="break-all rounded bg-bubble px-1.5 py-0.5 font-mono text-[13px] text-ink">
        {children}
      </code>
    )
  },
  pre: ({ children }) => {
    // A fenced ```mermaid block parses to <pre><code class=
    // "language-mermaid">…</code></pre>. Render it as an actual diagram
    // (no <pre> chrome) instead of raw source. Any other fence keeps
    // the styled code block.
    const child = Array.isArray(children) ? children[0] : children
    if (isValidElement(child)) {
      const p = child.props as { className?: string; children?: ReactNode }
      if (/language-mermaid/.test(p.className ?? '')) {
        return <Mermaid chart={nodeText(p.children)} />
      }
    }
    return (
      <pre className="overflow-x-auto rounded-card border border-line bg-bubble/60 p-3 text-[13px] leading-relaxed">
        {children}
      </pre>
    )
  },
  // Inline images: stable (sig-stripped) src for cache hits + a
  // pre-reserved box from remembered natural dims (no reflow on
  // remount). Links via `a:` above keep the signed URL for click-out.
  img: ({ src, alt }) => <MdImage src={src} alt={alt} />,
  hr: () => <hr className="border-line" />,
  table: ({ children }) => (
    <div className="max-w-full overflow-x-auto">
      <table className="w-max min-w-full border-collapse text-[14px]">{children}</table>
    </div>
  ),
  th: ({ children }) => (
    <th className="border border-line px-2 py-1 text-left font-semibold">{children}</th>
  ),
  td: ({ children }) => (
    <td className="border border-line px-2 py-1">{children}</td>
  ),
}

export function Markdown({ text }: { text: string }) {
  const src = slackToMarkdown(text)
  return (
    <div className="min-w-0 space-y-2 break-words [overflow-wrap:anywhere] [&>*:first-child]:mt-0 [&>*:last-child]:mb-0">
      <MdSource.Provider value={src}>
        <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={MD_COMPONENTS}>
          {src}
        </ReactMarkdown>
      </MdSource.Provider>
    </div>
  )
}
