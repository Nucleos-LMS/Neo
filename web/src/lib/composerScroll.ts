/**
 * Keep the composer's NEWEST words in view while voice text streams in.
 *
 * The live guess (the words still being heard) is drawn by an overlay behind
 * the textarea, not by the textarea itself, so the textarea can't scroll to
 * it: its scrollHeight only knows the committed text. In hands-free the whole
 * utterance stays in that guess until the speaker pauses, so a long utterance
 * overflowed the box and froze there (Avery: "it just fills up the
 * screen and stops"). Dictation looked fine only because its finals land in
 * the textarea every few words.
 *
 * Fix: pad the textarea's bottom by however far the overlay runs past it, so
 * both scroll the same distance and stay aligned line for line.
 */
export const COMPOSER_MAX_PX = 176

export function fitComposer(
  el: HTMLTextAreaElement,
  ghost: HTMLElement | null,
  opts: { follow: boolean },
): void {
  el.style.paddingBottom = ''
  el.style.height = 'auto'
  const natural = el.scrollHeight
  const ghostH = ghost?.scrollHeight ?? 0
  const extra = Math.max(0, ghostH - natural)
  if (extra > 0) {
    const base = parseFloat(getComputedStyle(el).paddingBottom) || 0
    el.style.paddingBottom = `${base + extra}px`
  }
  el.style.height = `${Math.min(natural + extra, COMPOSER_MAX_PX)}px`
  if (opts.follow) el.scrollTop = el.scrollHeight
  if (ghost) ghost.scrollTop = el.scrollTop
}

/**
 * STACKED COMPOSER (Avery, the Ask Neo sheet on an
 * iPhone). The composer is one flex row: paperclip | text | hands-free, mic,
 * send. On a phone-width composer the controls take ~170px of a ~358px row,
 * so a message that wraps is set in a ~174px strip with an empty column above
 * the bottom-aligned paperclip. It reads as text "indented far right". (The
 * main thread composer has the same row, so it isn't the sheet's fault.)
 * Once the text wraps on a narrow composer, the textarea takes a full-width
 * row of its own and the controls drop to a row under it, paperclip on the
 * left and send on the right, the same arrangement the mic mode already uses.
 *
 * Sticky until the text is cleared: un-stacking the moment the (now wider)
 * text fits one line would narrow it again and re-wrap it, so the layout
 * would flip on every keystroke. Pure; the caller measures.
 */
export const STACK_MAX_ROW_PX = 640

export function shouldStack(
  prev: boolean,
  v: {
    /** The draft has any non-blank text. */
    hasText: boolean
    /** Width of the composer row (the bordered box), px. */
    rowW: number
    /** The textarea's natural height (scrollHeight with height:auto), px. */
    naturalH: number
    /** Its vertical padding, px. */
    padY: number
    /** Its line height, px. */
    lineH: number
  },
): boolean {
  if (!v.hasText) return false
  if (!(v.rowW > 0) || v.rowW >= STACK_MAX_ROW_PX) return false
  if (prev) return true
  return v.naturalH - v.padY > v.lineH * 1.5
}
