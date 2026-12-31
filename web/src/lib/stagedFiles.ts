/**
 * Persist STAGED (unsent) composer attachments across refresh.
 * File blobs can't live in localStorage; a tiny IndexedDB store
 * keyed by the composer's persistKey holds {name, type, blob} triples.
 * Best-effort everywhere: any failure degrades to the old lose-on-refresh
 * behavior, never breaks the composer.
 */

const DB = 'echo-staged'
const STORE = 'files'

function openDb(): Promise<IDBDatabase | null> {
  return new Promise(resolve => {
    try {
      const req = indexedDB.open(DB, 1)
      req.onupgradeneeded = () => {
        if (!req.result.objectStoreNames.contains(STORE)) req.result.createObjectStore(STORE)
      }
      req.onsuccess = () => resolve(req.result)
      req.onerror = () => resolve(null)
    } catch {
      resolve(null)
    }
  })
}

type Stored = { name: string; type: string; blob: Blob }[]

export async function saveStagedFiles(key: string, files: File[]): Promise<void> {
  const db = await openDb()
  if (!db) return
  const payload: Stored = files.map(f => ({ name: f.name, type: f.type, blob: f }))
  await new Promise<void>(resolve => {
    try {
      const tx = db.transaction(STORE, 'readwrite')
      if (payload.length) tx.objectStore(STORE).put(payload, key)
      else tx.objectStore(STORE).delete(key)
      tx.oncomplete = () => resolve()
      tx.onerror = () => resolve()
    } catch {
      resolve()
    }
  })
  db.close()
}

export async function loadStagedFiles(key: string): Promise<File[]> {
  const db = await openDb()
  if (!db) return []
  const out = await new Promise<File[]>(resolve => {
    try {
      const tx = db.transaction(STORE, 'readonly')
      const req = tx.objectStore(STORE).get(key)
      req.onsuccess = () => {
        const val = (req.result || []) as Stored
        resolve(val.map(v => new File([v.blob], v.name, { type: v.type })))
      }
      req.onerror = () => resolve([])
    } catch {
      resolve([])
    }
  })
  db.close()
  return out
}

export async function clearStagedFiles(key: string): Promise<void> {
  return saveStagedFiles(key, [])
}
