import { ArrowsOut, X, Plus } from '@phosphor-icons/react'
import { useTabs } from '../lib/tabs'

import { assistantName } from '../lib/brand'
/**
 * ⌘L split view — tmux-style: every open tab rendered LIVE at once in a grid.
 * Each pane is an ISOLATED iframe of the app at that tab's path (?embed=1 → the
 * app renders the page alone, no nested strip). Isolated = a pane can never crash
 * the parent. (Same-origin framing is now allowed by the app's frame-ancestors
 * 'self' CSP.) Pane header focuses the tab (switch + exit split) or closes it.
 */
export function TabSplit() {
  const { tabs, switchTo, closeTab, newTab } = useTabs()
  const cols = Math.min(Math.ceil(Math.sqrt(Math.max(tabs.length, 1))), 3)

  return (
    <div
      className="h-app grid gap-2 overflow-hidden bg-canvas p-2"
      style={{ gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))`, gridAutoRows: 'minmax(0, 1fr)' }}
    >
      {tabs.map(t => {
        const sep = t.path.includes('?') ? '&' : '?'
        // tab id rides along so the pane can report its navigations back to
        // the parent's tab store (see the pane→parent bridge in lib/tabs).
        const src = `/app${t.path === '/' ? '/' : t.path}${sep}embed=1&tab=${encodeURIComponent(t.id)}`
        return (
          <section
            key={t.id}
            // No "active pane" highlight: in split view every pane is live and
            // equal — the blue ring only echoed which tab was focused BEFORE
            // entering the split, which reads as meaningless emphasis.
            className="flex min-h-0 flex-col overflow-hidden rounded-card border border-line bg-paper"
          >
            <header className="flex shrink-0 items-center gap-1 border-b border-line bg-canvas/60 px-2 py-1">
              <button
                type="button"
                onClick={() => switchTo(t.id)}
                title="Focus this tab"
                className="flex min-w-0 flex-1 items-center gap-1.5 text-left text-2xs text-ink-soft hover:text-ink"
              >
                <ArrowsOut size={12} weight="bold" className="shrink-0 opacity-70" />
                <span className="truncate">{t.title || assistantName()}</span>
              </button>
              <button
                type="button"
                onClick={() => closeTab(t.id)}
                aria-label="Close tab"
                className="shrink-0 rounded-full p-0.5 text-ink-muted hover:bg-bubble hover:text-red"
              >
                <X size={12} weight="bold" />
              </button>
            </header>
            <iframe
              src={src}
              title={t.title || `${assistantName()} tab`}
              className="min-h-0 w-full flex-1 border-0 bg-canvas"
            />
          </section>
        )
      })}
      {/* New-tab is a FLOATING pill, never a grid cell — a placeholder cell
          used to force a second half-height row in the 2-pane split, wasting
          half the page. */}
      <button
        type="button"
        onClick={newTab}
        title="New tab"
        className="glass-bar fixed bottom-4 right-4 z-40 inline-flex items-center gap-1.5 rounded-pill border border-line px-3.5 py-2 text-[13px] font-medium text-ink shadow-lift transition-transform hover:scale-[1.04]"
      >
        <Plus size={15} weight="bold" />
        New tab
      </button>
    </div>
  )
}
