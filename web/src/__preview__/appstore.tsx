// Preview-only: the App Store sheet against a stubbed /api/app-store with
// FICTIONAL apps and people. Not built into the app.
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { AppStoreSheet } from '../components/AppStoreSheet'
import '../styles/index.css'

const apps: any[] = [
  { slug: 'acme_media', name: 'Acme Media', category: 'Media', icon: '', description: 'Cuts clips and writes captions for your videos.',
    publisher: 'pat@example.test', provenance: null, latest: { version: '1.2.0', notes: 'Faster captions.' },
    access: ['Use files you hand it in a task.', 'Contact media.example.test.'], installed: null, update: null },
  { slug: 'bolt_notes', name: 'Bolt Notes', category: 'Productivity', icon: '', description: 'Turns meeting notes into a short summary.',
    publisher: 'sam@example.test', provenance: 'Forked from quick_notes 2.0.1', latest: { version: '1.1.0', notes: 'Export to PDF.' },
    access: [], installed: '1.0.0',
    update: { release: { version: '1.1.0', notes: 'Export to PDF.' },
      diff: { added: ['Run in the Chrome on your own computer.'], removed: ['It no longer contacts old.example.test.'], needs_grant: true } } },
  { slug: 'calm_timer', name: 'Calm Timer', category: 'Utilities', icon: '', description: 'A focus timer for your day.',
    publisher: 'lee@example.test', provenance: null, latest: { version: '2.0.0', notes: '' }, access: [], installed: '2.0.0', update: null },
]
const realFetch = window.fetch.bind(window)
window.fetch = (async (url: any, init?: RequestInit) => {
  const u = String(url)
  await new Promise(r => setTimeout(r, 150))
  if (u === '/api/app-store') return new Response(JSON.stringify({ apps }))
  const m = u.match(/^\/api\/app-store\/([^/]+)\/(install|update)$/)
  if (m) {
    const a = apps.find(x => x.slug === m[1])
    if (m[2] === 'install') a.installed = a.latest.version
    else { a.installed = a.update.release.version; a.update = null }
    return new Response(JSON.stringify({ ok: true }))
  }
  return realFetch(url, init)
}) as typeof fetch

createRoot(document.getElementById('root')!).render(
  <MemoryRouter><div className="min-h-screen bg-canvas" /><AppStoreSheet onClose={() => {}} /></MemoryRouter>,
)
