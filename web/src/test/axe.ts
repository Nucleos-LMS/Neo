import axe from 'axe-core'
import { expect } from 'vitest'

/* axe-core directly, rather than one of the vitest wrappers: the wrappers
 * lag axe by major versions and add an assertion style on top of an API that
 * is already one call.
 *
 * `color-contrast` is OFF and must stay off. jsdom does no layout and
 * resolves no CSS custom properties, so the rule cannot read the colour it
 * is judging — it would report either nothing or a false positive on every
 * token-coloured element. Contrast is covered properly, with real arithmetic
 * over tokens.css, in neo/web/tests/test_home_a11y.py. This suite is for the
 * things contrast maths cannot see: names, roles, labels, structure.
 */
export async function expectNoAxeViolations(
  container: HTMLElement,
  { rules = {} }: { rules?: Record<string, { enabled: boolean }> } = {},
): Promise<void> {
  // A rule set run against nothing passes. Make the empty case loud.
  expect(container.innerHTML.trim()).not.toBe('')

  const results = await axe.run(container, {
    rules: { 'color-contrast': { enabled: false }, ...rules },
    resultTypes: ['violations'],
  })

  const summary = results.violations.map(
    v => `${v.id} (${v.impact}): ${v.help}\n    ` +
      v.nodes.map(n => n.html).join('\n    '),
  )
  expect(summary, summary.join('\n  ')).toEqual([])
}
