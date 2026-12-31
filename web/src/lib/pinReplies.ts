/** A reply drafted from an email card's Reply button belongs UNDER that
 *  card, not at the bottom of the thread (Avery: the reply showed
 *  up "detached"). The server stamps `reply_to` = the source card's draft_id;
 *  move each such draft to sit right after its source. A reply whose source
 *  isn't on screen (older page not loaded) stays where it is. */
export function pinRepliesUnderSource<
  T extends { kind: string; draft_id?: unknown; draft_meta?: unknown },
>(rows: T[]): T[] {
  const replyTo = (m: T): string | null => {
    if (m.kind !== 'draft') return null
    const r = (m.draft_meta as { reply_to?: unknown } | undefined)?.reply_to
    return typeof r === 'string' && r && r !== String(m.draft_id) ? r : null
  }
  const sources = new Set(
    rows.filter(m => m.kind === 'draft' && m.draft_id).map(m => String(m.draft_id)),
  )
  const pinned = new Map<string, T[]>()
  for (const m of rows) {
    const r = replyTo(m)
    if (r && sources.has(r)) {
      if (!pinned.has(r)) pinned.set(r, [])
      pinned.get(r)!.push(m)
    }
  }
  if (pinned.size === 0) return rows
  const out: T[] = []
  for (const m of rows) {
    const r = replyTo(m)
    if (r && pinned.has(r)) continue
    out.push(m)
    const kids = m.kind === 'draft' && m.draft_id ? pinned.get(String(m.draft_id)) : undefined
    if (kids) out.push(...kids)
  }
  return out
}
