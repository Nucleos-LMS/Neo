// App Store client. Server: neo/web/routes/app_store.py.
// Every sentence the user reads about access comes from the server's
// permission_diff; this file never invents or paraphrases one.

export type StoreDiff = { added: string[]; removed: string[]; needs_grant: boolean }
export type StoreApp = {
  slug: string
  name: string
  category: string
  icon: string
  description: string
  publisher: string
  provenance: string | null
  latest: { version: string; notes: string }
  access: string[]
  installed: string | null
  update: { release: { version: string; notes: string }; diff: StoreDiff } | null
  /** Why the version this person is pinned to does not run, in plain words. */
  problem?: string | null
}

async function call<T>(url: string, init?: RequestInit): Promise<T> {
  const r = await fetch(url, { credentials: 'include', ...init })
  const body = await r.json().catch(() => ({}))
  if (!r.ok) throw new Error(errorText(body?.error) || `HTTP ${r.status}`)
  return body as T
}

const post = (body: unknown): RequestInit => ({
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
})

export const storeCatalog = (signal?: AbortSignal) =>
  call<{ apps: StoreApp[] }>('/api/app-store', { signal })

// accept_permissions must be the literal true the user tapped; the server
// refuses anything else when there is access to grant.
export const storeInstall = (slug: string, accepted: boolean) =>
  call(`/api/app-store/${encodeURIComponent(slug)}/install`, post({ accept_permissions: accepted === true }))

export const storeUpdate = (slug: string, accepted: boolean) =>
  call(`/api/app-store/${encodeURIComponent(slug)}/update`, post({ accept_permissions: accepted === true }))

/** Drop this person's own pin: from then on the app is used as it is now. */
export const storeUnpin = (slug: string) =>
  call(`/api/app-store/${encodeURIComponent(slug)}/unpin`, post({}))

/** Plain-English text for the server's error codes. */
export function errorText(code: unknown): string {
  const c = String(code || '')
  if (c === 'permissions_not_accepted') return 'Review what this app can do, then tap Allow.'
  if (c === 'regrant_required') return 'This update asks for more access. Review it, then tap Allow.'
  if (c === 'not_found') return "That app isn't available to you."
  return c
}

export function filterApps(apps: StoreApp[], q: string): StoreApp[] {
  const words = q.trim().toLowerCase().split(/\s+/).filter(Boolean)
  if (!words.length) return apps
  return apps.filter(a => {
    const hay = `${a.name} ${a.category} ${a.description} ${a.publisher}`.toLowerCase()
    return words.every(w => hay.includes(w))
  })
}

/** What the row's button says. */
export function actionLabel(a: StoreApp): 'Get' | 'Update' | 'Installed' {
  if (!a.installed) return 'Get'
  return a.update ? 'Update' : 'Installed'
}
