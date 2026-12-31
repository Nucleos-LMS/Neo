/* Home card chrome that lives INSIDE a card's own header.
 *
 * Previously, every control (Ask Neo, expand, grip, remove) floated in
 * one absolute cluster at the tile's top-right. Two bugs came out of that
 * (seen on a tablet):
 *   1. The cluster was `z-10`, the same as the sticky top bar, and later in
 *      the DOM, so scrolled-up cards painted their ✕ / grip / expand OVER the
 *      nav bar and took its taps (and covered the bar's own menus). CardGrid
 *      now isolates itself, so nothing inside a card can outrank the bar.
 *   2. Four buttons wide, the cluster sat on top of the cards' header text
 *      ("5 live · as of 10m ago", "5 sites…", the app card's badges).
 *      Ask Neo now sits beside the card's TITLE (TileAsk below), and every
 *      header row reserves the real width of what is left via TILE_HEAD_PAD.
 *
 * A card that renders <TileAsk/> claims the button; a card that doesn't
 * (or a card rendered outside the grid) leaves it in the frame's cluster,
 * so no card silently loses Ask Neo.
 */
import { createContext, useContext, useEffect } from 'react'
import { Sparkle } from '@phosphor-icons/react'

export type TileChrome = {
  label: string
  ask: () => void
  busy: boolean
  error?: string | null
  /** Called by TileAsk on mount: the frame then drops its own copy. */
  claim: () => () => void
}

export const TileChromeCtx = createContext<TileChrome | null>(null)

/** Right padding a card header row needs so the frame's expand/grip/✕
 *  cluster never sits on its text. The value is set per tile by CardGrid
 *  (it knows how many buttons it draws); outside the grid it falls back to
 *  room for one ✕. */
export const TILE_HEAD_PAD = 'pr-[var(--tile-chrome,2.25rem)]'

/** The card's Ask Neo button, drawn inline right after its title. */
export function TileAsk({ className = '' }: { className?: string }) {
  const ctx = useContext(TileChromeCtx)
  const claim = ctx?.claim
  useEffect(() => (claim ? claim() : undefined), [claim])
  if (!ctx) return null
  return (
    <button
      type="button"
      onClick={ctx.ask}
      disabled={ctx.busy}
      aria-busy={ctx.busy}
      aria-label={`Ask Neo about ${ctx.label}`}
      title={ctx.error ? `Ask Neo: ${ctx.error}` : 'Ask Neo about this card'}
      data-testid="card-ask-neo"
      className={
        'inline-grid size-6 shrink-0 place-items-center rounded-md align-middle normal-case tracking-normal text-orange hover:bg-bubble disabled:opacity-60 ' +
        className
      }
    >
      <Sparkle size={14} weight="duotone" />
    </button>
  )
}
