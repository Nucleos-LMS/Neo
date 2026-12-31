/** This server's attachment upload limit.
 *
 *  Each self-hosted Neo picks its own (`NEO_MAX_UPLOAD_MB` on the server);
 *  /api/me reports it as `limits.max_upload_mb` and getMe() records it here.
 *  No number is baked into the bundle: until /api/me answers the limit is
 *  unknown and nothing is refused client-side (the server still enforces). */
let _maxMb: number | null = null

export function setMaxUploadMb(mb: unknown): void {
  const n = typeof mb === 'number' ? mb : Number(mb)
  _maxMb = Number.isFinite(n) && n > 0 ? Math.floor(n) : null
}

export function maxUploadMb(): number | null {
  return _maxMb
}

/** Sentence naming this server's limit, for the 413 / too-large copy. */
export function uploadTooLargeCopy(): string {
  return _maxMb
    ? `That upload is too large — this server accepts files up to ${_maxMb} MB. Try a smaller file, or fewer at once.`
    : 'That upload is too large. Try a smaller file, or fewer at once.'
}

/** The first file over the limit, as a sentence, or null when all fit. */
export function oversizeUploadError(files: readonly { name: string; size: number }[]): string | null {
  if (!_maxMb) return null
  const cap = _maxMb * 1024 * 1024
  const big = files.filter(f => f.size > cap)
  if (!big.length) return null
  const names = big.map(f => `"${f.name}" (${Math.ceil(f.size / (1024 * 1024))} MB)`).join(', ')
  return `${names} ${big.length === 1 ? 'is' : 'are'} over this server's ${_maxMb} MB upload limit. Your message was NOT sent.`
}
