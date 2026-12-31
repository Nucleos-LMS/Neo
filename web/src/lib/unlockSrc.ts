/**
 * Which src the hands-free audio element must load before the unlock play()
 * at session start, or null to keep what it has.
 *
 * The element outlives a session: stop() pauses it, but it keeps the last
 * reply loaded. Turning hands-free back on calls play() inside the tap to
 * unlock iOS audio, and on a reused element that RESUMED the old reply while
 * nothing was armed to let you interrupt it. Anything that
 * isn't already the silent clip is swapped for it.
 */
export function unlockSrc(current: string, silentSrc: string): string | null {
  if (current && silentSrc && current.endsWith(silentSrc.replace(/^\.?\/*/, '/'))) return null
  return silentSrc
}
