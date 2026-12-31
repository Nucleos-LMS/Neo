// Preview scene for an earlier task: the REAL BrowserPane, docked width, with the
// home VM tab in its strip. The server is played by the browser driver
// (Playwright page.route for /api/devices/**, a stub WebSocket for the page
// tab), so the scene needs no session.
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { BrowserPane } from '../components/live/BrowserPane'
import '../styles/index.css'

createRoot(document.getElementById('root')!).render(
  <MemoryRouter>
    <div className="h-screen w-screen bg-canvas p-3">
      <div className="mx-auto flex h-full max-w-[560px] flex-col">
        <BrowserPane task={4227} url="https://example.com/" onClose={() => {}} />
      </div>
    </div>
  </MemoryRouter>,
)
