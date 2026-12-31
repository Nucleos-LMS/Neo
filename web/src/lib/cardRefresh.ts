/** A widget card's frame URL with a refresh nonce, so re-setting `src` makes
 *  the browser NAVIGATE the existing frame (the old view stays on screen
 *  until the new document paints) instead of remounting it to blank.
 *  nonce 0 = the URL as minted: the first load is unchanged. */
export function withRefreshNonce(url: string, nonce: number): string {
  if (!nonce) return url
  const hashAt = url.indexOf('#')
  const hash = hashAt >= 0 ? url.slice(hashAt) : ''
  const base = hashAt >= 0 ? url.slice(0, hashAt) : url
  const qAt = base.indexOf('?')
  const path = qAt >= 0 ? base.slice(0, qAt) : base
  const params = qAt >= 0 ? base.slice(qAt + 1).split('&').filter(p => p && !p.startsWith('r=')) : []
  params.push(`r=${nonce}`)
  return `${path}?${params.join('&')}${hash}`
}
