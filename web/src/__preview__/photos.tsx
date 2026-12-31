// Preview scene for an earlier task (dropped phone photo uploads): the REAL
// TaskChatPage + Composer, with postMessage pointed at a local server that
// runs the real attachment save (?upload=<url>). Drive it with Playwright:
// attach several photos, send, and see what arrived.
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { TabsProvider } from '../lib/tabs'
import { TaskChatPage } from '../pages/TaskChatPage'
import '../styles/index.css'

const upload = new URLSearchParams(location.search).get('upload')
if (upload) (window as unknown as { __PHOTO_UPLOAD_URL?: string }).__PHOTO_UPLOAD_URL = upload

createRoot(document.getElementById('root')!).render(
  <MemoryRouter initialEntries={['/tasks/4239']}>
    <TabsProvider>
      <div className="h-screen w-screen bg-canvas">
        <TaskChatPage taskNumber="4239" />
      </div>
    </TabsProvider>
  </MemoryRouter>,
)
