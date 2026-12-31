// Preview scene: the REAL BrowserPane showing this thread's
// tab, with an app run's report popup on another device listed under
// "All browsers". The server is played by the browser driver (page.route
// for /api/**, a stub WebSocket), so the scene needs no session.
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { BrowserPane } from '../components/live/BrowserPane'
import '../styles/index.css'

createRoot(document.getElementById('root')!).render(
  <MemoryRouter>
    <div className="h-screen w-screen bg-canvas p-3">
      <div className="mx-auto flex h-full max-w-[560px] flex-col">
        <BrowserPane task={4100} url="https://portal.example/" onClose={() => {}} />
      </div>
    </div>
  </MemoryRouter>,
)
