/* The accent vocabulary, in one place.
 *
 * Every solid accent fill in the app has exactly ONE label colour that
 * clears WCAG AA against it, and that colour differs per family AND per
 * theme (see tokens.css and neo/web/tests/test_home_a11y.py). Hardcoding
 * `text-white` beside a fill is the bug that reached 51 call sites; the
 * point of this module is that a call site never gets to choose the pair.
 *
 * Tailwind's scanner reads these literals, so the classes must stay written
 * out in full — never build one by interpolating a family name.
 */

export const ACCENTS = [
  'blue', 'echo', 'echo-deep', 'red', 'teal',
  'green', 'amber', 'purple', 'molten', 'orange',
] as const

export type Accent = (typeof ACCENTS)[number]

/** Solid fill + its AA-safe label. The only sanctioned pairing. */
export const ACCENT_FILL: Record<Accent, string> = {
  'blue':      'bg-blue text-on-blue',
  'echo':      'bg-echo text-on-echo',
  'echo-deep': 'bg-echo-deep text-on-echo-deep',
  'red':       'bg-red text-on-red',
  'teal':      'bg-teal text-on-teal',
  'green':     'bg-green text-on-green',
  'amber':     'bg-amber text-on-amber',
  'purple':    'bg-purple text-on-purple',
  'molten':    'bg-molten text-on-molten',
  'orange':    'bg-orange text-on-orange',
}

/* ------------------------------------------------------------------ *
 * Tinted (soft) fills — the state-pill family.
 *
 * `bg-<fam>-soft text-<fam>` was the pattern in the tree and it fails AA
 * in the LIGHT theme on every family but purple (yellow 1.93:1, green
 * 2.24:1, orange 2.51:1, blue 3.00:1, red 3.91:1). The dark theme already
 * passes at 6-8:1 because the dark fills are light-on-dark. So the fix is
 * a `-deep` label token that darkens in light and stays put in dark —
 * NOT a new fill, which would change every pill's appearance.
 * ------------------------------------------------------------------ */

export const PILL_TONES = [
  'blue', 'green', 'orange', 'amber', 'red', 'purple', 'teal', 'neutral',
] as const

export type PillTone = (typeof PILL_TONES)[number]

export const PILL_TINT: Record<PillTone, string> = {
  'blue':    'bg-blue-soft text-blue-deep',
  'green':   'bg-green-soft text-green-deep',
  'orange':  'bg-orange-soft text-orange-deep',
  'amber':   'bg-yellow-soft text-amber-deep',
  'red':     'bg-red-soft text-red-deep',
  'purple':  'bg-purple-soft text-purple-deep',
  'teal':    'bg-teal-tint text-teal-deep',
  'neutral': 'bg-canvas text-ink-soft',
}
