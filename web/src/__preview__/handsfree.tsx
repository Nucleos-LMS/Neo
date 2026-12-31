// Preview: hands-free merged INTO the composer (Avery — no separate
// bar): the heard words in the textarea, the on/off toggle by the mic, the
// status in the hint row, and the auto-send ring filling around Send. Mounts
// the REAL Composer under a stub hands-free context, over a long thread of
// text, at a phone viewport, in the dark theme.
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { HandsFreeContext, type HandsFree } from '../lib/handsFree'
import { Composer } from '../components/Composer'
import { initTheme } from '../lib/theme'
import { setAutoSendCountdown } from '../lib/autoSendCountdown'
import { setMicLevel } from '../lib/micLevel'
import '../styles/index.css'

initTheme()

const hf: HandsFree = {
  active: true, state: 'listening', currentId: null,
  buffer: 'Click one, it has to start and stop the other. When you click the other, it is just stop and start',
  interim: 'when you click the other', handoff: null, editBuffer: () => {}, sendNow: () => {},
  mic: true, error: null, micStatus: { live: true }, start: () => {}, startListening: () => {}, stop: () => {},
}
const para = 'What went wrong in 3741 was not really reading. The card you needed had scrolled out of reach, and the only fix was asking me to post the sign-in card again.'

// The silence countdown, looping so the ring is always somewhere mid-fill.
const arm = () => setAutoSendCountdown({ startedAt: performance.now() - 1700, durationMs: 3000 })
arm()
// A quiet room: the meter shows a low level, not nothing.
setInterval(() => setMicLevel(0.02 + Math.random() * 0.02), 100)
setInterval(arm, 3000)

createRoot(document.getElementById('root')!).render(
  <MemoryRouter>
    <HandsFreeContext.Provider value={hf}>
      <div className="relative h-screen w-screen overflow-hidden bg-canvas text-ink">
        <div className="h-full overflow-y-auto px-6 pt-6 text-[17px] leading-relaxed">
          {Array.from({ length: 8 }, (_, i) => <p key={i} className="mb-4">{para}</p>)}
        </div>
        <div className="absolute inset-x-0 bottom-0 z-20">
          <Composer placeholder="Reply, refine, or ask Neo something else…" onSend={async () => {}} />
        </div>
      </div>
    </HandsFreeContext.Provider>
  </MemoryRouter>,
)
