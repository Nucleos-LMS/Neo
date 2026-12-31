import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { Smiley } from '@phosphor-icons/react'
import { HeaderPopover, usePopoverAnchor } from './HeaderPopover'
// Data-only import: emoji-picker-react ships a headless `searchEmojis`
// lookup over its full multi-keyword dataset with zero React and zero
// runtime style injection (see the commit that added this dependency for
// why the package's own <EmojiPicker/> component is NOT used — it needs a
// CSP nonce this app's statically-served SPA shell has no way to mint).
import { searchEmojis } from 'emoji-picker-react/data'
import { fetchRecentEmojis, type ReactionSummary } from '../lib/api'
import { CATEGORY_ICONS, loadEmojiCatalog, type CatalogCategory } from '../lib/emojiCatalog'

/** Slack's classic six — shown before an account has reacted with anything
 *  of its own yet. */
const DEFAULT_QUICK_EMOJIS = ['👍', '❤️', '😂', '😮', '😢', '🙏']

const SEARCH_RESULTS_CAP = 48

/** Browse-grid paging: how many emoji render on open, and how many more each
 *  time the bottom of the list scrolls into view. ~1,850 buttons at once is
 *  a visible stall on a phone; 200 at a time is not. */
const BROWSE_INITIAL = 200
const BROWSE_STEP = 200

/**
 * Phones get no autofocus. Focusing the search box raises the on-screen
 * keyboard, which halves the visual viewport the instant the picker opens —
 * the panel was being measured against a viewport that then vanished under
 * the keyboard. The quick row is the common case on touch anyway; tapping
 * the field still opens the keyboard when someone actually wants to search.
 */
const IS_TOUCH =
  typeof window !== 'undefined' && window.matchMedia?.('(pointer: coarse)').matches === true

function EmojiButton({
  emoji,
  title,
  onClick,
}: {
  emoji: string
  title?: string
  onClick: () => void
}) {
  return (
    <button
      type="button"
      title={title}
      aria-label={title ?? emoji}
      onClick={onClick}
      className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-xl leading-none transition-colors hover:bg-sage-soft"
    >
      {emoji}
    </button>
  )
}

/**
 * The full catalog, by category, in a scrolling grid. Rendered in pages:
 * the first BROWSE_INITIAL emoji paint on open and a sentinel at the foot of
 * the list pulls in the next page as it scrolls into view. The jump tabs
 * extend the page far enough to include their category, then scroll to it.
 */
function BrowseGrid({ onPick }: { onPick: (emoji: string) => void }) {
  const [catalog, setCatalog] = useState<CatalogCategory[] | null>(null)
  const [failed, setFailed] = useState(false)
  const [limit, setLimit] = useState(BROWSE_INITIAL)
  const [active, setActive] = useState<string | null>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  const sentinelRef = useRef<HTMLDivElement>(null)
  const sectionRefs = useRef<Record<string, HTMLElement | null>>({})
  const jumpTo = useRef<string | null>(null)

  useEffect(() => {
    let live = true
    loadEmojiCatalog()
      .then(c => live && setCatalog(c))
      .catch(() => live && setFailed(true))
    return () => {
      live = false
    }
  }, [])

  const total = catalog?.reduce((n, c) => n + c.emojis.length, 0) ?? 0

  useEffect(() => {
    const root = scrollRef.current
    const el = sentinelRef.current
    if (!root || !el || limit >= total) return
    const io = new IntersectionObserver(
      entries => {
        if (entries.some(e => e.isIntersecting)) setLimit(l => l + BROWSE_STEP)
      },
      { root, rootMargin: '0px 0px 160px 0px' },
    )
    io.observe(el)
    return () => io.disconnect()
  }, [catalog, limit, total])

  // A tab click may have just grown the page; scroll once its section exists.
  useLayoutEffect(() => {
    const key = jumpTo.current
    if (!key) return
    const section = sectionRefs.current[key]
    const root = scrollRef.current
    if (section && root) {
      root.scrollTop = section.offsetTop // container is `relative`, so offsetTop is relative to it
      jumpTo.current = null
    }
  })

  if (failed) {
    return <p className="py-3 text-center text-2xs text-ink-muted">Couldn't load emoji. Try searching.</p>
  }
  if (!catalog) {
    return <p className="py-3 text-center text-2xs text-ink-muted">Loading emoji…</p>
  }

  // Cumulative start offset of each category in the flattened list.
  const starts: Record<string, number> = {}
  let acc = 0
  for (const c of catalog) {
    starts[c.key] = acc
    acc += c.emojis.length
  }

  const onScroll = () => {
    const root = scrollRef.current
    if (!root) return
    let current: string | null = catalog[0]?.key ?? null
    for (const c of catalog) {
      const el = sectionRefs.current[c.key]
      if (el && el.offsetTop <= root.scrollTop + 8) current = c.key
    }
    if (current !== active) setActive(current)
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div role="tablist" aria-label="Emoji categories" className="flex justify-between border-b border-line pb-1">
        {catalog.map(c => (
          <button
            key={c.key}
            type="button"
            role="tab"
            aria-selected={(active ?? catalog[0].key) === c.key}
            title={c.name}
            aria-label={c.name}
            onClick={() => {
              jumpTo.current = c.key
              setActive(c.key)
              setLimit(l => Math.max(l, starts[c.key] + BROWSE_STEP))
            }}
            className={clsx(
              'flex h-7 w-7 items-center justify-center rounded-md text-base leading-none transition-colors hover:bg-sage-soft',
              (active ?? catalog[0].key) === c.key ? 'bg-sage-soft' : 'opacity-70',
            )}
          >
            {CATEGORY_ICONS[c.key] ?? c.emojis[0]?.emoji}
          </button>
        ))}
      </div>
      <div
        ref={scrollRef}
        onScroll={onScroll}
        data-testid="emoji-browse"
        className="relative mt-1 h-72 max-h-72 min-h-0 flex-1 overflow-y-auto overscroll-contain"
      >
        {catalog.map(c => {
          const shown = Math.max(0, Math.min(c.emojis.length, limit - starts[c.key]))
          if (shown === 0) return null
          return (
            <section
              key={c.key}
              ref={el => {
                sectionRefs.current[c.key] = el
              }}
              aria-label={c.name}
            >
              <h3 className="sticky top-0 z-10 bg-paper/95 px-1 py-1 text-2xs font-medium text-ink-muted backdrop-blur">
                {c.name}
              </h3>
              <div className="grid grid-cols-8 justify-items-center gap-0.5">
                {c.emojis.slice(0, shown).map(e => (
                  <EmojiButton key={e.emoji} emoji={e.emoji} title={e.name} onClick={() => onPick(e.emoji)} />
                ))}
              </div>
            </section>
          )
        })}
        {limit < total && <div ref={sentinelRef} aria-hidden="true" className="h-8" />}
      </div>
    </div>
  )
}

/** The popover's content: a "frequently used" row, type-to-search over the
 *  full dataset, and — when the search box is empty — the whole catalog as a
 *  scrollable, category-tabbed grid (loaded lazily; see BrowseGrid). */
function EmojiPanel({
  frequently,
  onPick,
}: {
  frequently: string[]
  onPick: (emoji: string) => void
}) {
  const [query, setQuery] = useState('')
  const trimmed = query.trim()
  const results = trimmed ? searchEmojis(trimmed).slice(0, SEARCH_RESULTS_CAP) : []
  const quick = frequently.length > 0 ? frequently : DEFAULT_QUICK_EMOJIS

  return (
    <div className="flex min-h-0 flex-1 flex-col p-2">
      <div className="flex flex-wrap gap-0.5 border-b border-line pb-2">
        {quick.slice(0, 10).map(e => (
          <EmojiButton key={e} emoji={e} onClick={() => onPick(e)} />
        ))}
      </div>
      <input
        type="text"
        value={query}
        onChange={e => setQuery(e.target.value)}
        placeholder="Search emoji"
        aria-label="Search emoji"
        autoFocus={!IS_TOUCH}
        className="mt-2 w-full rounded-md border border-line bg-canvas px-2 py-1 text-sm text-ink outline-none focus-visible:ring-2 focus-visible:ring-sage"
      />
      {trimmed ? (
        <div className="mt-2 grid max-h-56 min-h-0 flex-1 grid-cols-8 content-start justify-items-center gap-0.5 overflow-y-auto">
          {results.length > 0 ? (
            results.map(r => (
              <EmojiButton key={r.unified} emoji={r.emoji} title={r.name} onClick={() => onPick(r.emoji)} />
            ))
          ) : (
            <span className="col-span-8 py-3 text-center text-2xs text-ink-muted">No matches</span>
          )}
        </div>
      ) : (
        <div className="mt-2 flex min-h-0 flex-1 flex-col">
          <BrowseGrid onPick={onPick} />
        </div>
      )}
    </div>
  )
}

/**
 * The "add a reaction" affordance: an always-visible icon button in the
 * message's meta row, on every surface — phone included. There is no
 * long-press alternative any more (it "conflicts with
 * selecting text"); holding a bubble selects text, the way it does in every
 * other app, and reacting is this button.
 *
 * The panel is PORTALLED via HeaderPopover rather than absolutely positioned
 * inside the bubble. A message sits deep inside a scrolling, clipping column,
 * so an in-flow panel was cut off by the first `overflow` ancestor and could
 * run off the bottom of a phone screen. Portalling escapes the clipping;
 * `placement="auto"` flips it above the trigger near the foot of the thread
 * and caps its height to the room that exists.
 */
export function ReactionTrigger({
  onPick,
  className,
}: {
  onPick: (emoji: string) => void
  className?: string
}) {
  const [open, setOpen] = useState(false)
  const [frequently, setFrequently] = useState<string[] | null>(null)
  const { btnRef, rect } = usePopoverAnchor(open)

  useEffect(() => {
    if (!open || frequently !== null) return
    fetchRecentEmojis()
      .then(r => setFrequently(r.emojis))
      .catch(() => setFrequently(DEFAULT_QUICK_EMOJIS))
  }, [open, frequently])

  return (
    <>
      <button
        ref={btnRef}
        type="button"
        aria-label="Add reaction"
        title="React"
        onClick={() => setOpen(o => !o)}
        aria-expanded={open}
        aria-haspopup="dialog"
        className={clsx(
          'inline-flex items-center justify-center rounded-full p-1 text-ink-muted transition-colors hover:bg-sage-soft hover:text-ink-soft focus:outline-none focus-visible:ring-2 focus-visible:ring-sage',
          className,
        )}
      >
        <Smiley size={14} weight="duotone" />
      </button>
      <HeaderPopover
        open={open}
        rect={rect}
        onClose={() => setOpen(false)}
        align={rect && rect.left > window.innerWidth / 2 ? 'right' : 'left'}
        placement="auto"
        role="dialog"
        label="Add reaction"
        className="sm:w-72"
      >
        <EmojiPanel
          frequently={frequently ?? DEFAULT_QUICK_EMOJIS}
          onPick={e => {
            onPick(e)
            setOpen(false)
          }}
        />
      </HeaderPopover>
    </>
  )
}

/** "echo" is Neo's reserved reactor id (neo/core/quick_react.REACTOR). */
export function reactorLabel(reactor: string): string {
  return reactor === 'echo' ? 'Neo' : reactor
}

/** The little emoji+count badges under a message, Slack-style — click one
 *  you're already part of to remove it, or a new one to add yours too. */
export function ReactionPills({
  reactions,
  onToggle,
  className = 'mt-1.5',
}: {
  reactions?: ReactionSummary[]
  onToggle: (emoji: string) => void
  /** Spacing override: a message footer row supplies its own margin. */
  className?: string
}) {
  if (!reactions || reactions.length === 0) return null
  return (
    <div className={clsx('flex flex-wrap gap-1', className)}>
      {reactions.map(r => (
        <button
          key={r.emoji}
          type="button"
          onClick={() => onToggle(r.emoji)}
          title={r.reactors.map(reactorLabel).join(', ')}
          className={clsx(
            'inline-flex items-center gap-1 rounded-pill border px-1.5 py-0.5 text-xs transition-colors',
            r.mine
              ? 'border-sage bg-sage-soft text-sage-deep'
              : 'border-line bg-paper text-ink-soft hover:bg-sage-soft/60',
          )}
        >
          <span className="leading-none">{r.emoji}</span>
          <span className="tnum leading-none">{r.count}</span>
        </button>
      ))}
    </div>
  )
}
