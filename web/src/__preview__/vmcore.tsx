// Preview scene for an earlier task (vmcore): a home-VM pane card in the thread and
// the REAL BrowserPane it opens. Tapping "Open the home VM" must land the pane
// on the VM tab, and the VM view shows who holds the lease. The server is
// played by Playwright (page.route for /api/devices/** and /api/vm/leases).
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { BrowserPane } from '../components/live/BrowserPane'
import { PaneWallCard } from '../components/live/PaneWallCard'
import { useBrowserPane } from '../lib/browserPane'
import '../styles/index.css'

function Pane() {
  const pane = useBrowserPane()
  if (!pane) return <div data-testid="no-pane" className="p-3 text-xs text-ink-muted">pane closed</div>
  return <BrowserPane key={pane.nonce} task={pane.task} url={pane.url} vm={pane.vm} onClose={() => {}} />
}

const meta = {
  type: 'pane', runtime: 'home_vm', device_id: 'dev-air', device: 'MacBook Air',
  task: 4227, url: 'https://accounts.google.com/', site: 'Google',
  ask: 'Type your password and approve the 2-step prompt in the home VM.',
  state: 'waiting_on_you', draft_id: 'vm-4227-dev-air',
}

createRoot(document.getElementById('root')!).render(
  <MemoryRouter>
    <div className="flex h-screen w-screen gap-3 bg-canvas p-3">
      <div className="w-[520px] pt-6"><PaneWallCard meta={meta as never} taskNumber={4227} /></div>
      <div className="flex h-full w-[560px] flex-col"><Pane /></div>
    </div>
  </MemoryRouter>,
)
