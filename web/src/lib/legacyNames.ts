// Compatibility names from before the owner rename. This is the ONE place the
// old spellings live on the client: a server that is already installed (or a
// client talking to an older server) may still send or expect them, so the
// client accepts either. Everything else uses `is_owner` / `isOwnerMsg`.

/** Message flag: the message is the thread owner's own. Older servers send
 *  only the old field; current servers send both. */
export type OwnerFlags = {
  is_owner?: boolean
  /** @deprecated old servers only; read through `isOwnerMsg`. */
  is_noah?: boolean
}

/** Old message field name and old `send_as` literal, exported so tests can
 *  drive the compatibility path without spelling them again. */
export const LEGACY_OWNER_FIELD = 'is_noah'
export const LEGACY_SEND_AS_AUTHOR = 'noah'

/** True when a message is the owner's own, under either field name. The new
 *  field wins whenever it is present. */
export function isOwnerMsg(m: OwnerFlags | null | undefined): boolean {
  if (!m) return false
  if (m.is_owner !== undefined && m.is_owner !== null) return Boolean(m.is_owner)
  return Boolean((m as Record<string, unknown>)[LEGACY_OWNER_FIELD])
}

/** `send_as` values that mean "from the person's own account". The old
 *  legacy author literal is still accepted from drafts stored by older versions. */
export function isUserSendAs(v: unknown): boolean {
  return v === 'user' || v === LEGACY_SEND_AS_AUTHOR || v === 'me'
}
