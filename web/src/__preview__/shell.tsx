// Preview: the real TaskChatPage under the PRODUCTION startup path
// (index.css + initTheme + initAppViewport), no wrapper div, so the page-level
// layout is what ships. Used to drag-test the iOS shell at phone size.
import { createRoot } from 'react-dom/client'
import { useState } from 'react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { TabsProvider } from '../lib/tabs'
import { TaskChatPage } from '../pages/TaskChatPage'
import { TaskPanel } from '../components/TaskPanel'
import { PinDockFrame } from '../components/live/PinDock'
import { openBrowserPane } from '../lib/browserPane'
import LinkLongPress from '../components/LinkLongPress'
import { initTheme } from '../lib/theme'
import { initAppViewport } from '../lib/appViewport'
import '../styles/index.css'

initTheme()
initAppViewport()
// ?panel: the same thread in the Ask Neo sheet (TaskPanel, portalled to
// <body>, OUTSIDE #root) over the page, as an app page opens it.
const panel = new URLSearchParams(location.search).has('panel')
// ?dock: wrap in the app's PinDockFrame so the browser pane (one task's
// header Browser button) actually opens beside the thread.
const dock = new URLSearchParams(location.search).has('dock')
// ?pane=<url> (with ?dock): open the right-pane browser on that page at load,
// the way a Connect card's sign-in does (the iPhone pane tests in
// neo/web/tests/test_mobile_pane_e2e.py play the server with a fake socket).
const paneUrl = new URLSearchParams(location.search).get('pane')
// ?dock: the test drives the pane open later, as a thread link tap would
// (the shell's own URL is not /tasks/N, so a real tap cannot).
if (dock) (window as unknown as { __openPane: typeof openBrowserPane }).__openPane = openBrowserPane
if (dock && paneUrl) window.setTimeout(() => openBrowserPane(4201, paneUrl, { runtime: 'auto' }), 300)
const page = <TaskChatPage taskNumber="4201" />
// ?flow: one task's expand-then-act — a stand-in Home with the task sheet
// open over it; a sheet control that only works full-page closes the sheet,
// routes to /tasks/4201?open=<action>, and the full page (inside the
// PinDockFrame, as in App) runs it. data-url shows where the router is.
const flow = new URLSearchParams(location.search).has('flow')
function FlowHome() {
  const [open, setOpen] = useState(true)
  return (
    <div className="p-6 text-ink">
      <h1 className="text-lg font-semibold">Home</h1>
      <button type="button" className="mt-3 rounded-pill bg-blue px-3 py-1.5 text-on-blue" onClick={() => setOpen(true)}>Open task sheet</button>
      {open && <TaskPanel taskNumber={4201} title="Ask Neo · Neo Usage" onClose={() => setOpen(false)} />}
    </div>
  )
}
function Where() {
  const l = useLocation()
  return <span data-url={l.pathname + l.search} hidden />
}
if (flow) {
  createRoot(document.getElementById('root')!).render(
    <MemoryRouter initialEntries={['/']}>
      <TabsProvider>
        <LinkLongPress />
        <Where />
        <PinDockFrame>
          <Routes>
            <Route path="/" element={<FlowHome />} />
            <Route path="/tasks/:taskNumber" element={<TaskChatPage />} />
          </Routes>
        </PinDockFrame>
      </TabsProvider>
    </MemoryRouter>,
  )
} else createRoot(document.getElementById('root')!).render(
  <MemoryRouter initialEntries={['/tasks/4201']}>
    <TabsProvider>
      {/* Mounted app-wide in App.tsx: the right-click / long-press link menu. */}
      <LinkLongPress />
      {dock ? <PinDockFrame>{page}</PinDockFrame> : page}
      {panel && <TaskPanel taskNumber={4201} title="Ask Neo · Neo Usage" onClose={() => {}} />}
    </TabsProvider>
  </MemoryRouter>,
)
