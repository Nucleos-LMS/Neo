// Preview: the WORD CURSOR. A Neo reply mid-read: the paragraph
// being read is tinted and the word being spoken is painted by the real
// lib/wordHighlight (CSS Highlight API, overlay fallback); a second reply shows
// a PARKED cursor — the resume word underlined and named in the marker.
// ?theme=light flips the theme.
import { useEffect } from 'react'
import { createRoot } from 'react-dom/client'
import { initTheme } from '../lib/theme'
import { tokenizeWords, speakableText, resumeWordIndex } from '../lib/wordCursor'
import { mapParagraph, rangeFor, paintWord } from '../lib/wordHighlight'
import '../styles/index.css'

initTheme()
document.documentElement.setAttribute('data-theme', new URLSearchParams(location.search).get('theme') === 'light' ? 'light' : 'dark')

const reading = [
  'Here is what changed in the hands-free reader today.',
  'The reader now follows along **word by word**: the word being spoken is highlighted as the audio plays, driven by the clip’s own clock, so it never drifts.',
  'If you interrupt, it parks on the word and picks up from the start of that sentence.',
]
const parked = [
  'On the billing question, the invoice from October was paid on the 14th.',
  'The November one is still open because the card on file expired, and the vendor sent two reminders that went to the old support inbox before anyone noticed it.',
]

function Bubble({ id, paras }: { id: string; paras: string[] }) {
  return (
    <div data-mid={id} className="mb-6 rounded-2xl bg-surface px-4 py-3 shadow-sm">
      {paras.map((p, i) => <p key={i} className="mb-3 last:mb-0" dangerouslySetInnerHTML={{ __html: p.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>') }} />)}
    </div>
  )
}

function App() {
  useEffect(() => {
    // Reading: paragraph 2, word "spoken".
    const seg = reading[1]
    const words = tokenizeWords(speakableText(seg))
    const wm = mapParagraph('m1', seg, words.map(w => w.norm))!
    wm.block.classList.add('handsfree-para-now')
    paintWord('handsfree-word', rangeFor(wm, words.findIndex(w => w.norm === 'spoken')))
    // Parked: cut off at "reminders" — the sentence began > 8 words earlier,
    // so resume lands 3 words back.
    const seg2 = parked[1]
    const w2 = tokenizeWords(speakableText(seg2))
    const at = resumeWordIndex(w2, w2.findIndex(w => w.norm === 'reminders'))
    const wm2 = mapParagraph('m2', seg2, w2.map(w => w.norm))!
    const r2 = rangeFor(wm2, at)!
    wm2.block.classList.add('handsfree-para-cursor')
    wm2.block.setAttribute('data-paused-word', r2.toString())
    paintWord('handsfree-word-paused', r2)
  }, [])
  return (
    <div className="min-h-screen w-screen bg-canvas px-5 pt-6 text-[17px] leading-relaxed text-ink">
      <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-sage-deep">Reading · paragraph 2 of 3</div>
      <Bubble id="m1" paras={reading} />
      <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-sage-deep">Parked · Resume reading (2/2)</div>
      <Bubble id="m2" paras={parked} />
    </div>
  )
}

createRoot(document.getElementById('root')!).render(<App />)
