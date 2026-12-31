import { createRoot } from 'react-dom/client'
import { ReactionTrigger, ReactionPills } from '../components/ReactionPicker'
import '../styles/index.css'

// A tall column so the LAST trigger sits near the foot of the viewport —
// that is the one that must flip its panel UP instead of running off-screen.
export function Row({ n }: { n: number }) {
  return (
    <div className="flex flex-col items-start border-b border-line/40 px-4 py-3">
      <div className="mb-1 flex items-center gap-2 text-2xs text-ink-muted">
        <span className="font-medium text-ink-soft">Neo</span>
        <span aria-hidden="true">·</span>
        <span className="tnum">9:4{n} AM</span>
        <ReactionTrigger onPick={e => console.log('picked', e)} />
      </div>
      <div className="max-w-full rounded-card bg-bubble px-4 py-2.5 text-[15.5px] text-ink">
        Message {n}. Press and hold this text to select it — no picker should open.
      </div>
      {n === 2 && (
        <ReactionPills
          reactions={[{ emoji: '👍', count: 2, mine: true, reactors: ['Avery', 'Shiloh'] }]}
          onToggle={() => {}}
        />
      )}
    </div>
  )
}

createRoot(document.getElementById('root')!).render(
  <div className="min-h-screen bg-canvas">
    {[1, 2, 3, 4, 5, 6].map(n => <Row key={n} n={n} />)}
  </div>,
)
