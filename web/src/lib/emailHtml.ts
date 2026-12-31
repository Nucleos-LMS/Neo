/**
 * Sanitizer for an email card's rich body (`draft_meta.body_html`).
 *
 * The server already sanitizes at ingest and only projects `body_html` when
 * Send would send it (neo/domain/email_html.py). This is the render-side copy
 * of the same allowlist — defense in depth, because the result goes through
 * dangerouslySetInnerHTML. Keep the two lists in lockstep.
 */

const ALLOWED_TAGS = new Set([
  'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'caption', 'colgroup', 'col',
  'p', 'br', 'hr', 'b', 'strong', 'i', 'em', 'u', 's', 'small', 'sub', 'sup',
  'ul', 'ol', 'li', 'a', 'span', 'div', 'blockquote', 'pre', 'code',
  'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
])
// Dropped WITH their content (a stripped <script> must not leave its source
// behind as visible text).
const DROP_CONTENT = new Set([
  'script', 'style', 'iframe', 'object', 'embed', 'noscript', 'template',
  'head', 'title', 'svg', 'math', 'textarea', 'select', 'button', 'form',
])
const ATTRS: Record<string, Set<string>> = {
  '*': new Set(['style', 'title', 'align', 'dir']),
  a: new Set(['href']),
  table: new Set(['border', 'cellpadding', 'cellspacing', 'width']),
  th: new Set(['colspan', 'rowspan', 'valign', 'width', 'scope']),
  td: new Set(['colspan', 'rowspan', 'valign', 'width']),
  col: new Set(['span', 'width']),
  colgroup: new Set(['span', 'width']),
  ol: new Set(['start', 'type']),
}
const SAFE_URL = /^(https?:|mailto:)/i
const ALLOWED_CSS = new Set([
  'border', 'border-top', 'border-right', 'border-bottom', 'border-left',
  'border-collapse', 'border-color', 'border-style', 'border-width', 'border-spacing',
  'padding', 'padding-top', 'padding-right', 'padding-bottom', 'padding-left',
  'margin', 'margin-top', 'margin-right', 'margin-bottom', 'margin-left',
  'text-align', 'vertical-align', 'font-weight', 'font-style', 'font-size',
  'text-decoration', 'color', 'background-color', 'background', 'width',
  'min-width', 'max-width', 'white-space', 'line-height',
])
const CSS_BAD = /url\s*\(|expression|javascript:|@import|behavior|\\/i

function cleanStyle(v: string): string {
  const out: string[] = []
  for (const decl of v.split(';')) {
    const i = decl.indexOf(':')
    if (i < 0) continue
    const prop = decl.slice(0, i).trim().toLowerCase()
    const val = decl.slice(i + 1).trim()
    if (ALLOWED_CSS.has(prop) && val && !CSS_BAD.test(val)) out.push(`${prop}: ${val}`)
  }
  return out.join('; ')
}

function cleanNode(src: Node, doc: Document, into: Node): void {
  for (const child of Array.from(src.childNodes)) {
    if (child.nodeType === 3) {
      into.appendChild(doc.createTextNode(child.textContent || ''))
      continue
    }
    if (child.nodeType !== 1) continue // comments, PIs: dropped
    const el = child as Element
    const tag = el.tagName.toLowerCase()
    if (DROP_CONTENT.has(tag)) continue
    if (!ALLOWED_TAGS.has(tag)) {
      cleanNode(el, doc, into) // unwrap: keep the text, lose the tag
      continue
    }
    const out = doc.createElement(tag)
    const allowed = ATTRS[tag]
    for (const attr of Array.from(el.attributes)) {
      const name = attr.name.toLowerCase()
      if (name.startsWith('on')) continue
      if (!ATTRS['*'].has(name) && !(allowed && allowed.has(name))) continue
      let value = attr.value
      if (name === 'href') {
        value = value.trim()
        if (!SAFE_URL.test(value)) continue
      } else if (name === 'style') {
        value = cleanStyle(value)
        if (!value) continue
      }
      out.setAttribute(name, value)
    }
    if (tag === 'a' && out.hasAttribute('href')) {
      out.setAttribute('target', '_blank')
      out.setAttribute('rel', 'noopener noreferrer')
    }
    cleanNode(el, doc, out)
    into.appendChild(out)
  }
}

/** Allowlist-sanitize an email HTML fragment. '' when there is nothing left
 *  or no DOM is available (the card then renders the plain body). */
export function sanitizeEmailHtml(raw: unknown): string {
  if (typeof raw !== 'string' || !raw.trim()) return ''
  if (typeof DOMParser === 'undefined' || typeof document === 'undefined') return ''
  // DOMParser documents are inert: nothing in them loads or runs while we walk.
  const parsed = new DOMParser().parseFromString(`<body>${raw}</body>`, 'text/html')
  const out = document.createElement('div')
  cleanNode(parsed.body, document, out)
  return out.innerHTML.trim()
}

/** Plain-text rendering of a rich body — the client twin of the server's
 *  `email_html.html_to_text` (rows → lines, cells joined by ' | '). Used when
 *  the person switches to plain text with a rich edit not yet saved, so that
 *  edit is carried into the plain editor instead of lost. */
export function emailHtmlToText(raw: string): string {
  let s = String(raw || '')
  s = s.replace(/<(script|style)[^>]*>[\s\S]*?<\/\1\s*>/gi, '')
  s = s.replace(/<\/t[hd]\s*>\s*<t[hd][^>]*>/gi, ' | ')
  s = s.replace(/<\s*br\s*\/?>|<\/\s*(tr|div|li|h[1-6])\s*>/gi, '\n')
  s = s.replace(/<\/\s*(p|table|ul|ol)\s*>/gi, '\n\n')
  s = s.replace(/<[^>]+>/g, '')
  if (typeof document !== 'undefined') {
    const ta = document.createElement('textarea')
    ta.innerHTML = s
    s = ta.value
  }
  return s.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim()
}
