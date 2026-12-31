// Preview: the landing page screenshot scene (fictional data, landingStub.ts).
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { TabsProvider } from '../lib/tabs'
import { TaskChatPage } from '../pages/TaskChatPage'
import { initTheme } from '../lib/theme'
import { initAppViewport } from '../lib/appViewport'
import '../styles/index.css'

initTheme()
initAppViewport()
createRoot(document.getElementById('root')!).render(
  <MemoryRouter initialEntries={['/tasks/1042']}>
    <TabsProvider>
      <TaskChatPage taskNumber="1042" />
    </TabsProvider>
  </MemoryRouter>,
)
