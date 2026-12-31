/* Pure URL helpers for task attachments. A module of their own (not lib/api)
 * so the preview harness, which swaps lib/api for a stub, still gets the real
 * ones. lib/api re-exports them. */

/** The download URL for a task attachment: the same URL (signed `sig=` and
 *  any other params kept) plus `download=1`, which makes the server answer
 *  `Content-Disposition: attachment` instead of an inline preview. Null for
 *  anything that is not `/api/tasks/<N>/attachments/<file>` (Avery:
 *  a previewed image had no way to be saved). */
export function attachmentDownloadHref(url: string | null | undefined): string | null {
  if (!url) return null
  const m = /^((?:https?:\/\/[^/]+)?\/api\/tasks\/\d+\/attachments\/[^?#]+)(?:\?([^#]*))?(#.*)?$/.exec(url)
  if (!m) return null
  const params = new URLSearchParams(m[2] ?? '')
  params.set('download', '1')
  return `${m[1]}?${params.toString()}`
}

/** The decoded filename of a task-attachment URL ("IMG 1.jpeg"), or null. */
export function attachmentFileName(url: string | null | undefined): string | null {
  const m = /\/api\/tasks\/\d+\/attachments\/([^?#]+)/.exec(url ?? '')
  if (!m) return null
  const last = m[1].split('/').pop() || m[1]
  try {
    return decodeURIComponent(last)
  } catch {
    return last
  }
}

/** A thread file's URL with the mark of the file as the card was served
 *  (`_files`, set by the server). When another file is saved under the same
 *  name the mark changes, so the browser fetches that one instead of showing
 *  its cached copy of the old. Any other URL is returned unchanged. */
export function servedFileHref(url: string, meta: unknown): string {
  const files = (meta as { _files?: unknown } | null | undefined)?._files
  if (!files || typeof files !== 'object' || attachmentFileName(url) === null) return url
  const mark = Object.values(files).filter(v => typeof v === 'string').join('')
  if (!mark) return url
  const [rest, hash] = url.split('#', 2)
  return `${rest}${rest.includes('?') ? '&' : '?'}v=${mark}${hash === undefined ? '' : `#${hash}`}`
}
