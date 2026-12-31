/* Strip a component's own props off before spreading the remainder onto a
 * DOM node.
 *
 * The idiomatic alternative — destructuring every own prop into an unused
 * `_name` binding purely for its omission side effect — produces one lint
 * error per prop and reads as a mistake. This says what it means.
 */
export function omitProps<T extends object>(props: T, own: readonly string[]): Record<string, unknown> {
  const rest: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(props)) {
    if (!own.includes(k)) rest[k] = v
  }
  return rest
}
