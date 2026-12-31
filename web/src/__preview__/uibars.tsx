// Preview scene for the UI condense task: composer-flush-to-
// bottom, the channels/participants "+N" nowrap collapse, and rotation
// scroll-anchoring.
//
// After Avery ("I asked for mocks, not a simplified artists
// rendering"): the first version of this file built a hand-rolled comparison
// scene — a stand-in header box instead of the real TaskHeader, three
// side-by-side "phone" frames with caption labels on a white canvas, and a
// re-implemented (not imported) channels/participants row. That's not a
// mock of the real page, it's an illustration of an idea, and it hid that
// the nowrap fix had NOT actually landed in TaskChatPage.tsx itself. This
// version mounts the REAL exported TaskChatPage top-level page — same
// TaskHeader, same ConnectedChannels/ParticipantsRow imports, same route
// tree shape the production app uses — full-bleed, at one real mobile
// viewport, no added chrome.
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { TabsProvider } from '../lib/tabs'
import { TaskChatPage } from '../pages/TaskChatPage'
import '../styles/index.css'

createRoot(document.getElementById('root')!).render(
  <MemoryRouter initialEntries={['/tasks/4201']}>
    <TabsProvider>
      <div className="h-screen w-screen bg-canvas">
        <TaskChatPage taskNumber="4201" />
      </div>
    </TabsProvider>
  </MemoryRouter>,
)
