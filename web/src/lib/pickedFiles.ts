// Picked phone photos must survive until Send.
//
// iOS Safari hands the page a File backed by a temporary copy of the photo.
// That copy can be purged (app switch, memory pressure, an iCloud original
// that never finished downloading) before the upload reads it, and WebKit
// then sends the part with ZERO bytes. In one task several photos went out
// in one message and only two arrived. Reading each file into memory the
// moment it is picked removes that window, and a file that cannot be read
// (or reads as empty) is flagged on its tile instead of vanishing on Send.

/** Files up to this size are copied into memory at pick time. Bigger ones
 * (long videos) stay as picked so a phone does not hold a GB in RAM. */
export const SNAPSHOT_MAX_BYTES = 32 * 1024 * 1024

export type PickedFile = { file: File; error?: string }

/** De-dupe key for staged files. name+size, NOT lastModified: iOS stamps a
 * fresh lastModified on every pick of the same photo, and files restored
 * from IndexedDB lose theirs, so including it let true duplicates stack. */
export function fileKey(f: File): string {
  return `${f.name}:${f.size}`
}

/** Read picks ONE AT A TIME: twenty 30 MB photos read in parallel can blow
 * Safari's per-tab memory and reload the page mid-pick. */
export async function snapshotPickedFiles(
  list: File[],
  maxBytes = SNAPSHOT_MAX_BYTES,
): Promise<PickedFile[]> {
  const out: PickedFile[] = []
  for (const f of list) out.push(await snapshotPickedFile(f, maxBytes))
  return out
}

/** Merge a pick into the staged list. Files picked TOGETHER are all kept
 * (two different photos can share "image.jpg" and a size); a later pick of a
 * file already staged is skipped; a good pick named like a staged file that
 * FAILED replaces that failed tile ("pick it again" must clear the red). */
export function mergePicked(
  prev: File[],
  picked: PickedFile[],
  isBad: (f: File) => boolean,
): { files: File[]; replaced: File[] } {
  const merged = [...prev]
  const replaced: File[] = []
  const staged = new Set(prev.map(fileKey))
  for (const p of picked) {
    if (!p.error) {
      const at = merged.findIndex(f => isBad(f) && !replaced.includes(f) && f.name === p.file.name)
      if (at !== -1) {
        replaced.push(merged[at])
        merged[at] = p.file
        continue
      }
    }
    if (staged.has(fileKey(p.file))) continue
    merged.push(p.file)
  }
  return { files: merged, replaced }
}

export async function snapshotPickedFile(
  f: File,
  maxBytes = SNAPSHOT_MAX_BYTES,
): Promise<PickedFile> {
  if (f.size === 0) return { file: f, error: 'empty (0 bytes), pick it again' }
  if (f.size > maxBytes) return { file: f }
  try {
    const buf = await f.arrayBuffer()
    if (buf.byteLength === 0) return { file: f, error: 'could not be read, pick it again' }
    return {
      file: new File([buf], f.name, { type: f.type, lastModified: f.lastModified }),
    }
  } catch {
    return { file: f, error: 'could not be read, pick it again' }
  }
}

/** The banner line when the server stored fewer attachments than were sent,
 * or null when every file arrived (or the server did not say). */
export function describeDroppedUploads(
  sent: number,
  res: { attachments_saved?: number; attachments_skipped?: { name: string; reason: string }[] },
): string | null {
  if (!sent || typeof res.attachments_saved !== 'number') return null
  const missing = sent - res.attachments_saved
  if (missing <= 0) return null
  const named = (res.attachments_skipped ?? []).map(s => `${s.name} (${s.reason})`)
  const which = named.length ? `: ${named.join(', ')}` : ''
  return `${missing} of ${sent} attached files did not arrive${which}. Attach ${
    missing === 1 ? 'it' : 'them'
  } again and resend.`
}
