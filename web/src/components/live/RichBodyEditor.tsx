import { useEffect, useRef } from 'react'
import clsx from 'clsx'
import { TextB, TextItalic, ListBullets, LinkSimple } from '@phosphor-icons/react'

import { sanitizeEmailHtml } from '../../lib/emailHtml'

/**
 * In-place WYSIWYG editor for an email card's RICH body (`body_html`:
 * "I can't edit it, it needs html editing too").
 *
 * A plain contentEditable over the sanitized HTML, so tables stay tables and
 * every cell is editable (TipTap's StarterKit has no table model, and the
 * table extension is a heavy dependency for what is "type in a cell").
 *
 * Safety: what leaves this component is ALWAYS re-sanitized with the same
 * allowlist the server uses (emailHtml.ts); pastes and drops are intercepted
 * and sanitized BEFORE they reach the live DOM (a pasted `<img onerror>` would
 * otherwise run the moment the browser inserted it). The server sanitizes the
 * edit again before storing or pushing it to Outlook/Gmail.
 *
 * Uncontrolled on purpose: the DOM is the source of truth while typing. The
 * `html` prop is written into the DOM only when it changes to something this
 * editor did not just emit AND the person is not in the editor — re-setting
 * innerHTML mid-typing would throw the caret to the start.
 */
export function RichBodyEditor({
  id,
  html,
  disabled,
  onHtml,
  onLinkClick,
}: {
  id: string
  html: string
  disabled?: boolean
  /** A new sanitized body. `immediate` = flush now (blur) vs debounce. */
  onHtml: (next: string, immediate?: boolean) => void
  /** A tap on an <a> inside the body (incl. mailto: @mentions):
   *  the card shows its Open / Copy link menu instead of navigating. */
  onLinkClick?: (a: HTMLAnchorElement) => void
}) {
  const ref = useRef<HTMLDivElement>(null)
  const lastRef = useRef<string | null>(null)

  useEffect(() => {
    const el = ref.current
    if (!el) return
    if (lastRef.current === html) return
    const focused = typeof document !== 'undefined' && el.contains(document.activeElement)
    if (focused && lastRef.current !== null) return
    el.innerHTML = html
    lastRef.current = html
  }, [html])

  const emit = (immediate?: boolean) => {
    const el = ref.current
    if (!el) return
    const clean = sanitizeEmailHtml(el.innerHTML)
    if (immediate && el.innerHTML !== clean) {
      // Normalise the live DOM to exactly what will be saved and sent.
      el.innerHTML = clean
    }
    if (clean === lastRef.current && !immediate) return
    lastRef.current = clean
    onHtml(clean, immediate)
  }

  const insertClean = (raw: string, asText: boolean) => {
    const clean = asText
      ? raw.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\n/g, '<br>')
      : sanitizeEmailHtml(raw)
    if (!clean) return
    if (typeof document.execCommand === 'function') {
      document.execCommand('insertHTML', false, clean)
    }
    emit()
  }

  const exec = (cmd: string, arg?: string) => {
    if (disabled || typeof document.execCommand !== 'function') return
    ref.current?.focus()
    document.execCommand(cmd, false, arg)
    emit()
  }

  const addLink = () => {
    const url = window.prompt('Link URL (https:// or mailto:)')?.trim()
    if (!url) return
    if (!/^(https?:|mailto:)/i.test(url)) return
    exec('createLink', url)
  }

  const btn =
    'rounded p-1 text-ink-muted hover:bg-canvas hover:text-ink disabled:opacity-40'

  return (
    <div>
      {!disabled && (
        <div className="mb-1 flex items-center gap-0.5" role="toolbar" aria-label="Formatting">
          {/* onMouseDown preventDefault keeps the text selection the command acts on. */}
          <button type="button" className={btn} title="Bold" aria-label="Bold"
            onMouseDown={e => e.preventDefault()} onClick={() => exec('bold')}>
            <TextB size={14} />
          </button>
          <button type="button" className={btn} title="Italic" aria-label="Italic"
            onMouseDown={e => e.preventDefault()} onClick={() => exec('italic')}>
            <TextItalic size={14} />
          </button>
          <button type="button" className={btn} title="Bulleted list" aria-label="Bulleted list"
            onMouseDown={e => e.preventDefault()} onClick={() => exec('insertUnorderedList')}>
            <ListBullets size={14} />
          </button>
          <button type="button" className={btn} title="Link" aria-label="Link"
            onMouseDown={e => e.preventDefault()} onClick={addLink}>
            <LinkSimple size={14} />
          </button>
        </div>
      )}
      <div
        ref={ref}
        id={id}
        data-testid="email-rich-body"
        role="textbox"
        aria-multiline="true"
        aria-label="Email body"
        contentEditable={!disabled}
        suppressContentEditableWarning
        onInput={() => emit()}
        onClick={e => {
          const a = (e.target as HTMLElement | null)?.closest('a')
          if (!a || !ref.current?.contains(a)) return
          e.preventDefault()
          onLinkClick?.(a)
        }}
        onBlur={() => emit(true)}
        onPaste={e => {
          e.preventDefault()
          const h = e.clipboardData.getData('text/html')
          insertClean(h || e.clipboardData.getData('text/plain'), !h)
        }}
        onDrop={e => {
          e.preventDefault()
          const h = e.dataTransfer.getData('text/html')
          insertClean(h || e.dataTransfer.getData('text/plain'), !h)
        }}
        className={clsx(
          // Horizontal scroll keeps a wide table usable at phone width; cells
          // keep a minimum width so each one is a tappable target.
          'max-w-full overflow-x-auto rounded-md px-1 py-1 text-sm leading-relaxed text-ink outline-none',
          !disabled && 'ring-1 ring-transparent focus:ring-line',
          '[&_table]:my-2 [&_table]:border-collapse [&_table]:text-left',
          '[&_th]:border [&_th]:border-line [&_th]:bg-canvas [&_th]:px-2 [&_th]:py-1 [&_th]:font-semibold [&_th]:min-w-[3rem]',
          '[&_td]:border [&_td]:border-line [&_td]:px-2 [&_td]:py-1 [&_td]:align-top [&_td]:min-w-[3rem]',
          '[&_p]:my-2 [&_ul]:my-2 [&_ul]:list-disc [&_ul]:pl-5 [&_ol]:my-2 [&_ol]:list-decimal [&_ol]:pl-5',
          '[&_a]:text-blue [&_a]:underline',
        )}
      />
    </div>
  )
}
