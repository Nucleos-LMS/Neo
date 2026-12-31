/** Shared chrome for the draft/action cards.
 *
 *  A card footer is a flex row of pill buttons inside a card that, on a phone,
 *  is only ~308px wide. Five footers each spelled the row out by hand as
 *  `flex items-center justify-end gap-2` with nothing to stop flexbox from
 *  shrinking the pills below their own text: the px-3 collapsed, the labels
 *  overflowed their boxes, and "Discard" clipped THROUGH the card border. It
 *  got visibly worse the moment a label grew -- "Send" becoming "Sending…"
 *  took the last of the room, so the clip ate its way into the neighbour
 *  ("it gets messed up during sending status").
 *
 *  So the footer owns the row rule rather than each caller remembering it:
 *  a control never shrinks and never wraps mid-label, and the row wraps to a
 *  second line when it runs out of width. Same lesson as Shell's padding
 *  -- a rule every caller must re-type is a rule that drifts.
 *
 *  That rule is scoped to CONTROLS, and the first cut was not: it read
 *  `[&>*]:shrink-0 [&>*]:whitespace-nowrap` and hit every child. Not every
 *  footer is a row of pills -- the selfmod card's footer is a column of
 *  prose, and `white-space` INHERITS, so its sentence became one unbreakable
 *  line wider than the card. `justify-end` then spilled the overflow off the
 *  LEFT edge, carrying "Approve & ship" clean out of the card with it: a fix
 *  for a crushed button deleted a button ("No options
 *  here?"). Text must be free to wrap; only the pills must not.
 *
 *  Letting text wrap is not the same as letting it FIT, which is how the
 *  same corner broke a third time ("This is still cut off
 *  on this card"). The gate reports a refusal as a pytest node id --
 *  `neo/web/tests/test_api_reminders.py::test_a_reminder_cannot_be_pointed_at_someone_elses_thread`
 *  -- one 88-character token with nowhere to wrap. A flex item defaults to
 *  `min-width:auto`, so the footer could not shrink below that token, and
 *  `justify-end` again pushed the surplus off the LEFT edge: the first half
 *  of the sentence AND the "Ask Neo to resolve" button both left the card,
 *  so the one refusal that most needs reading was the one that could not be
 *  read. Hence `min-w-0` on the children (they may shrink) and `break-words`
 *  on the footer (`overflow-wrap` inherits, so a token with no break
 *  opportunity gets one). Buttons keep their own `shrink-0`, so the pills
 *  are still safe from the original crush. */
export function CardFooter({ children }: { children: React.ReactNode }) {
  return (
    <footer
      className={
        'flex min-w-0 flex-wrap items-center justify-end gap-2 border-t border-line bg-canvas/40 px-4 py-2 ' +
        'break-words [&_*:not(button)]:min-w-0 [&>button]:shrink-0 [&>button]:whitespace-nowrap'
      }
    >
      {children}
    </footer>
  )
}
