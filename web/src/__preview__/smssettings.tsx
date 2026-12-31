// Preview: Settings -> Phone -> Text messaging, the state a super
// admin sees before the one tap: only the EIN left to type, and the exact fees.
import { createRoot } from 'react-dom/client'
import { TextMessagingSettings } from '../components/TextMessagingSettings'
import { initTheme } from '../lib/theme'
import '../styles/index.css'

initTheme()
createRoot(document.getElementById('root')!).render(
  <div className="min-h-screen bg-canvas p-6"><div className="mx-auto max-w-2xl"><TextMessagingSettings /></div></div>,
)
