import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  ArrowSquareOut, Copy, PencilSimple, Trash, LinkSimple,
  TextB, TextItalic, ListBullets, ListNumbers,
} from '@phosphor-icons/react'
import { useKeepOnScreen } from '../../lib/visibleArea'
import { useEditor, EditorContent, type Editor } from '@tiptap/react'
import StarterKit from '@tiptap/starter-kit'

/**
 * WYSIWYG email/message body editor (TipTap).
 *
 * The body is STILL stored as plain markdown-ish text — the draft PATCH
 * endpoints, the send pipeline, and Neo's own draft emissions all speak that
 * format, and the blank-line-between-blocks spacing contract lives there. The
 * editor round-trips it: text → rich doc on mount, doc → text on every edit
 * (`docToText`), so what leaves this component is byte-stable markdown with
 * \n\n between every block (the "Thanks,\n\nOwner" rule survives editing).
 *
 * Links keep the Superhuman-style chip menu (Open / Copy / Edit / Remove,
 * image thumbnail for attachment previews) — portaled to <body> so the card
 * never crops it — but now formatting (bold, italic, lists) is direct
 * manipulation instead of markdown syntax in a textarea.
 */

// Markdown link [label](url) or a bare URL (trailing sentence punctuation
// kept out). Used by the read-only renderer and the text→doc parser.
// mailto: is accepted ONLY with a well-formed address (an Outlook @mention is
// <a href="mailto:…">@Name</a>; without this it showed as literal markdown and
// was saved back to Outlook that way). Never javascript: etc.
// Keep in lockstep with neo/domain/ms_graph.plain_to_html + draft_send._text_to_html.
const MAILTO = 'mailto:[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\\.[A-Za-z0-9-]+)*\\.[A-Za-z]{2,}'
const LINK_RE = new RegExp(
  '\\[([^\\]\\n]+)\\]\\(((?:https?:\\/\\/|\\/)[^)\\s]+|' + MAILTO + ')\\)' +
    '|(https?:\\/\\/[^\\s<>]+?)(?=[.,;:!?)\\]]*(?:\\s|$))',
  'g',
)

/** Image-ish URL → show a thumbnail preview in the link menu. */
function isImageUrl(url: string): boolean {
  return /\.(png|jpe?g|gif|webp|svg)(\?|$)/i.test(url)
}

type Seg = { text: string; url?: string; md?: boolean; start: number; end: number }

function segment(text: string): Seg[] {
  const segs: Seg[] = []
  let last = 0
  for (const m of text.matchAll(LINK_RE)) {
    const s = m.index ?? 0
    const e = s + m[0].length
    if (s > last) segs.push({ text: text.slice(last, s), start: last, end: s })
    if (m[1] != null) segs.push({ text: m[1], url: m[2], md: true, start: s, end: e })
    else segs.push({ text: m[3], url: m[3], start: s, end: e })
    last = e
  }
  if (last < text.length) segs.push({ text: text.slice(last), start: last, end: text.length })
  if (segs.length === 0) segs.push({ text, start: 0, end: text.length })
  return segs
}

// ---------------------------------------------------------------------------
// text (markdown-ish) → HTML for the editor's initial content
// ---------------------------------------------------------------------------

function esc(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')
}

/** Inline markdown → HTML: links first (their labels/URLs must not be
 *  re-processed for emphasis), then **bold**, then *italic*. */
function inlineToHtml(text: string): string {
  let out = ''
  let last = 0
  for (const m of text.matchAll(LINK_RE)) {
    const s = m.index ?? 0
    out += emphasisToHtml(text.slice(last, s))
    const label = m[1] != null ? m[1] : m[3]
    const url = m[1] != null ? m[2] : m[3]
    out += `<a href="${esc(url)}">${esc(label)}</a>`
    last = s + m[0].length
  }
  out += emphasisToHtml(text.slice(last))
  return out
}

function emphasisToHtml(text: string): string {
  return esc(text)
    .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,;:!?]|$)/g, '$1<em>$2</em>')
}

export function textToHtml(text: string): string {
  const blocks = text.replace(/\r\n/g, '\n').split(/\n{2,}/)
  const html: string[] = []
  for (const block of blocks) {
    if (!block.trim()) continue
    const lines = block.split('\n')
    if (lines.every(l => /^\s*[-*]\s+/.test(l))) {
      html.push(
        '<ul>' + lines.map(l => `<li><p>${inlineToHtml(l.replace(/^\s*[-*]\s+/, ''))}</p></li>`).join('') + '</ul>',
      )
    } else if (lines.every(l => /^\s*\d+[.)]\s+/.test(l))) {
      // Carry the literal source numbers via <ol start> — email bodies put a
      // blank line between items, so each lands here as its OWN block and a
      // bare <ol> restarts every one at 1 ("1. 1. 1. 1." in the card; worse,
      // the editor round-trip then writes the broken numbers back onto the
      // draft). Runs of consecutive numbers share one <ol start=N>; a jump
      // starts a new <ol> so no item is silently renumbered.
      const nums = lines.map(l => Number(/^\s*(\d+)[.)]/.exec(l)![1]))
      const item = (l: string) => `<li><p>${inlineToHtml(l.replace(/^\s*\d+[.)]\s+/, ''))}</p></li>`
      let run: string[] = []
      let runStart = nums[0]
      const flush = () => {
        if (run.length) html.push(`<ol start="${runStart}">` + run.join('') + '</ol>')
        run = []
      }
      lines.forEach((l, i) => {
        if (i > 0 && nums[i] !== nums[i - 1] + 1) {
          flush()
          runStart = nums[i]
        }
        run.push(item(l))
      })
      flush()
    } else {
      // Paragraph; single newlines inside it are hard breaks.
      html.push(`<p>${lines.map(inlineToHtml).join('<br>')}</p>`)
    }
  }
  return html.length ? html.join('') : '<p></p>'
}

// ---------------------------------------------------------------------------
// editor doc (ProseMirror JSON) → text (markdown-ish)
// ---------------------------------------------------------------------------

type PMNode = {
  type: string
  text?: string
  content?: PMNode[]
  attrs?: Record<string, unknown>
  marks?: { type: string; attrs?: Record<string, unknown> }[]
}

function inlineText(nodes: PMNode[] | undefined): string {
  if (!nodes) return ''
  let out = ''
  for (const n of nodes) {
    if (n.type === 'hardBreak') {
      out += '\n'
      continue
    }
    let t = n.text ?? ''
    const marks = n.marks ?? []
    const link = marks.find(m => m.type === 'link')
    if (marks.some(m => m.type === 'bold' || m.type === 'strong')) t = `**${t}**`
    else if (marks.some(m => m.type === 'italic' || m.type === 'em')) t = `*${t}*`
    if (link) {
      const href = String(link.attrs?.href ?? '')
      // Label === URL → keep it a bare URL (how Neo writes them).
      t = n.text === href ? href : `[${t}](${href})`
    }
    out += t
  }
  return out
}

function listItemText(item: PMNode, prefix: string): string {
  // A list item wraps paragraph(s); continuation paragraphs get indented.
  const paras = (item.content ?? []).map(p => inlineText(p.content))
  return prefix + paras.filter(p => p !== '').join('\n  ')
}

export function docToText(doc: PMNode): string {
  const blocks: string[] = []
  for (const node of doc.content ?? []) {
    switch (node.type) {
      case 'paragraph': {
        const t = inlineText(node.content)
        if (t.trim() !== '') blocks.push(t)
        break
      }
      case 'bulletList':
        blocks.push((node.content ?? []).map(li => listItemText(li, '- ')).join('\n'))
        break
      case 'orderedList': {
        const start = Number(node.attrs?.start ?? 1)
        blocks.push((node.content ?? []).map((li, i) => listItemText(li, `${start + i}. `)).join('\n'))
        break
      }
      case 'heading':
        blocks.push(`**${inlineText(node.content)}**`)
        break
      case 'blockquote':
        blocks.push(
          (node.content ?? [])
            .map(p => inlineText(p.content).split('\n').map(l => `> ${l}`).join('\n'))
            .join('\n'),
        )
        break
      default: {
        const t = inlineText(node.content)
        if (t.trim() !== '') blocks.push(t)
      }
    }
  }
  // The spacing contract: a blank line between EVERY block.
  return blocks.join('\n\n')
}

// ---------------------------------------------------------------------------

export function EmailBodyEditor({
  value,
  disabled,
  id,
  onBody,
}: {
  value: string
  disabled?: boolean
  id?: string
  /** Update the body. `immediate` flushes the save now (structural edits like
   *  remove/edit-link); omitted = debounced (free typing). */
  onBody: (next: string, immediate?: boolean) => void
}) {
  // Read-only (sent / thread trail): no editor mounted, but links keep the
  // chip menu — tapping shows Open / Copy instead of navigating away blind.
  if (disabled) return <PlainBody value={value} />
  return <RichBody value={value} id={id} onBody={onBody} />
}

function PlainBody({ value }: { value: string }) {
  const [menu, setMenu] = useState<{ url: string; at: { top: number; left: number } } | null>(null)
  const segs = segment(value)
  const openMenu = (e: React.MouseEvent, url: string) => {
    e.preventDefault()
    const r = (e.currentTarget as HTMLElement).getBoundingClientRect()
    setMenu({
      url,
      at: { top: r.bottom + 6, left: Math.max(8, Math.min(r.left, window.innerWidth - 248)) },
    })
  }
  return (
    <div className="min-h-[6rem] whitespace-pre-wrap font-serif text-[15px] leading-[1.55] text-ink">
      {segs.map((s, i) =>
        s.url ? (
          <a key={i} href={s.url} target="_blank" rel="noopener noreferrer"
             onClick={e => openMenu(e, s.url!)}
             className="text-blue underline decoration-blue/40 underline-offset-2">
            {s.text}
          </a>
        ) : (
          <span key={i}>{s.text}</span>
        ),
      )}
      {menu && (
        <LinkMenu
          url={menu.url}
          at={menu.at}
          onOpen={() => {
            window.open(menu.url, '_blank', 'noopener,noreferrer')
            setMenu(null)
          }}
          onCopy={() => {
            navigator.clipboard?.writeText(menu.url).catch(() => {})
            setMenu(null)
          }}
          onClose={() => setMenu(null)}
        />
      )}
    </div>
  )
}

function RichBody({
  value,
  id,
  onBody,
}: {
  value: string
  id?: string
  onBody: (next: string, immediate?: boolean) => void
}) {
  const [menu, setMenu] = useState<{ url: string; at: { top: number; left: number } } | null>(null)
  const touchStartRef = useRef<{ x: number; y: number; at: number } | null>(null)
  const openLinkMenuAt = (target: HTMLElement) => {
    const r = target.getBoundingClientRect()
    setMenu({
      url: target.getAttribute('href') ?? '',
      at: {
        top: r.bottom + 6,
        left: Math.max(8, Math.min(r.left, window.innerWidth - 248)),
      },
    })
  }
  // The last text WE emitted — external `value` changes are only pushed into
  // the editor when they didn't originate here (avoids cursor-stomping the
  // user's own keystrokes echoed back through the debounced save).
  const lastEmitted = useRef(value)

  const editor = useEditor({
    // v3 defaults to NOT re-rendering per transaction; the toolbar's
    // isActive() states and the empty-placeholder need live state.
    shouldRerenderOnTransaction: true,
    extensions: [
      StarterKit.configure({
        heading: false,
        codeBlock: false,
        horizontalRule: false,
        link: {
          openOnClick: false,
          autolink: true,
          defaultProtocol: 'https',
        },
      }),
    ],
    content: textToHtml(value),
    editorProps: {
      attributes: {
        class: 'echo-rte min-h-[8rem] font-serif text-[15px] leading-[1.55] text-ink focus:outline-none',
        ...(id ? { id } : {}),
      },
      // Chip behavior: clicking a link opens the action menu AT the link.
      handleClick(_view, _pos, event) {
        const target = (event.target as HTMLElement | null)?.closest('a')
        if (!target) return false
        openLinkMenuAt(target)
        return true
      },
      // iOS: taps inside a (focused) contenteditable place the caret natively
      // and ProseMirror's click pipeline never runs — handleClick alone left
      // links dead on mobile. Catch the touch directly;
      // preventDefault stops both the caret grab and the ghost click.
      handleDOMEvents: {
        touchstart(_view, event) {
          const t = event.touches[0]
          if (t) touchStartRef.current = { x: t.clientX, y: t.clientY, at: Date.now() }
          return false
        },
        touchend(_view, event) {
          const target = (event.target as HTMLElement | null)?.closest('a')
          if (!target) return false
          // Only a TAP opens the menu — a scroll that happens to end on a
          // link (moved >10px or held >500ms) must fall through untouched.
          const start = touchStartRef.current
          const end = event.changedTouches[0]
          if (!start || !end) return false
          if (
            Math.abs(end.clientX - start.x) > 10 ||
            Math.abs(end.clientY - start.y) > 10 ||
            Date.now() - start.at > 500
          ) return false
          event.preventDefault()
          openLinkMenuAt(target)
          return true
        },
      },
    },
    onUpdate({ editor }) {
      const text = docToText(editor.getJSON() as PMNode)
      lastEmitted.current = text
      onBody(text)
    },
    onBlur({ editor }) {
      const text = docToText(editor.getJSON() as PMNode)
      lastEmitted.current = text
      onBody(text, true)
    },
  })

  // External body change (Neo revised the draft, another window saved) →
  // replace content, but never while the user is mid-edit here.
  useEffect(() => {
    if (!editor) return
    if (value === lastEmitted.current) return
    if (editor.isFocused) return
    lastEmitted.current = value
    editor.commands.setContent(textToHtml(value))
  }, [value, editor])

  if (!editor) return null

  const setLinkAtMenu = (mutate: (chain: ReturnType<Editor['chain']>) => void) => {
    if (!menu) return
    // Select the whole link whose href matches the menu, then mutate it.
    const { state } = editor
    let from = -1
    let to = -1
    state.doc.descendants((node, pos) => {
      if (from !== -1) return false
      const mark = node.marks?.find(m => m.type.name === 'link' && m.attrs.href === menu.url)
      if (mark) {
        from = pos
        to = pos + node.nodeSize
      }
      return undefined
    })
    if (from === -1) return
    const chain = editor.chain().focus().setTextSelection({ from, to })
    mutate(chain)
    chain.run()
  }

  const addLink = () => {
    const url = window.prompt('Link URL', 'https://')
    if (!url || url.trim() === '' || url.trim() === 'https://') return
    const clean = url.trim()
    if (editor.state.selection.empty) {
      const label = window.prompt('Link text', clean) || clean
      editor
        .chain()
        .focus()
        .insertContent({ type: 'text', text: label, marks: [{ type: 'link', attrs: { href: clean } }] })
        .run()
    } else {
      editor.chain().focus().setLink({ href: clean }).run()
    }
  }

  const Btn = ({ active, onClick, title, children }: {
    active?: boolean
    onClick: () => void
    title: string
    children: React.ReactNode
  }) => (
    <button
      type="button"
      title={title}
      onMouseDown={e => e.preventDefault()} // keep the editor selection
      onClick={onClick}
      className={
        'inline-flex h-6 w-6 items-center justify-center rounded transition-colors ' +
        (active ? 'bg-bubble text-ink' : 'text-ink-soft hover:bg-bubble hover:text-ink')
      }
    >
      {children}
    </button>
  )

  return (
    <div className="relative">
      <div className="mb-1.5 flex items-center gap-1">
        <Btn title="Bold (⌘B)" active={editor.isActive('bold')} onClick={() => editor.chain().focus().toggleBold().run()}>
          <TextB size={14} weight="bold" />
        </Btn>
        <Btn title="Italic (⌘I)" active={editor.isActive('italic')} onClick={() => editor.chain().focus().toggleItalic().run()}>
          <TextItalic size={14} weight="bold" />
        </Btn>
        <Btn title="Bulleted list" active={editor.isActive('bulletList')} onClick={() => editor.chain().focus().toggleBulletList().run()}>
          <ListBullets size={14} weight="bold" />
        </Btn>
        <Btn title="Numbered list" active={editor.isActive('orderedList')} onClick={() => editor.chain().focus().toggleOrderedList().run()}>
          <ListNumbers size={14} weight="bold" />
        </Btn>
        <Btn title="Add link" onClick={addLink}>
          <LinkSimple size={14} weight="bold" />
        </Btn>
      </div>

      <div className="relative">
        {editor.isEmpty && (
          <span className="pointer-events-none absolute left-0 top-0 font-serif text-[15px] text-ink-muted">
            Write your message…
          </span>
        )}
        <EditorContent editor={editor} />
      </div>

      {menu && (
        <LinkMenu
          url={menu.url}
          at={menu.at}
          onClose={() => setMenu(null)}
          onOpen={() => {
            window.open(menu.url, '_blank', 'noopener,noreferrer')
            setMenu(null)
          }}
          onCopy={() => {
            navigator.clipboard?.writeText(menu.url)
            setMenu(null)
          }}
          onEdit={() => {
            const nu = window.prompt('Edit link URL', menu.url)
            if (nu != null && nu.trim() !== '') {
              setLinkAtMenu(chain => chain.setLink({ href: nu.trim() }))
            }
            setMenu(null)
          }}
          onRemove={() => {
            setLinkAtMenu(chain => chain.unsetLink())
            setMenu(null)
          }}
        />
      )}
    </div>
  )
}

export function LinkMenu({
  url,
  at,
  onOpen,
  onCopy,
  onEdit,
  onRemove,
  onClose,
}: {
  url: string
  at: { top: number; left: number }
  onOpen: () => void
  onCopy: () => void
  onEdit?: () => void
  onRemove?: () => void
  onClose: () => void
}) {
  const ref = useRef<HTMLDivElement>(null)
  useKeepOnScreen(ref, true)
  useEffect(() => {
    const away = (e: Event) => {
      if (ref.current && !ref.current.contains(e.target as Node)) onClose()
    }
    document.addEventListener('mousedown', away)
    // iOS: scroll/tap sequences don't always synthesize mousedown — close on
    // touch too, or the menu sticks open under a scrolling thumb.
    document.addEventListener('touchstart', away)
    return () => {
      document.removeEventListener('mousedown', away)
      document.removeEventListener('touchstart', away)
    }
  }, [onClose])

  const Item = ({ icon, label, onClick, danger }: { icon: React.ReactNode; label: string; onClick: () => void; danger?: boolean }) => (
    <button
      type="button"
      onClick={onClick}
      className={
        'flex w-full items-center gap-2 px-3 py-1.5 text-left text-[13px] transition-colors hover:bg-bubble ' +
        (danger ? 'text-red' : 'text-ink')
      }
    >
      {icon}
      {label}
    </button>
  )

  // Portal + fixed positioning: renders next to the CLICKED link and floats
  // above the card (the card's overflow-hidden used to crop it at the edge).
  return createPortal(
    <div
      ref={ref}
      style={{ position: 'fixed', top: at.top, left: at.left }}
      className="z-[95] w-56 overflow-hidden rounded-card border border-line bg-paper shadow-lift"
    >
      {isImageUrl(url) && (
        <img
          src={url}
          alt=""
          loading="lazy"
          decoding="async"
          className="max-h-40 w-full border-b border-line object-contain"
        />
      )}
      <div className="truncate border-b border-line px-3 py-1.5 text-2xs text-ink-muted" title={url}>
        {url}
      </div>
      <Item icon={<ArrowSquareOut size={14} weight="bold" />} label="Open" onClick={onOpen} />
      <Item icon={<Copy size={14} weight="bold" />} label="Copy link" onClick={onCopy} />
      {onEdit && <Item icon={<PencilSimple size={14} weight="bold" />} label="Edit link" onClick={onEdit} />}
      {onRemove && <Item icon={<Trash size={14} weight="bold" />} label="Remove" onClick={onRemove} danger />}
    </div>,
    document.body,
  )
}
