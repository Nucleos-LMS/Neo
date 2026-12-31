import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { NeoUpdates } from '../components/NeoUpdates'
import '../styles/index.css'
createRoot(document.getElementById('root')!).render(
  <MemoryRouter><div className="min-h-screen bg-canvas p-6"><NeoUpdates /></div></MemoryRouter>,
)
