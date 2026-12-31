import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { ArrowUp, CaretLeft, Plus, Robot, Sparkle, Trash } from '@phosphor-icons/react'
import clsx from 'clsx'
import { TopBar, TOP_BAR_LEAD_LINK } from '../../components/TopBar'
import { createBot, draftBot } from './api'
import type { BotDraft, DraftRhythm, WizardMessage } from './types'
import { DOWS, DOW_LABEL, RHYTHM_MODELS, buildEvery, everyLabel, kindLabel, parseEvery } from './format'
import type { Cadence } from './format'
import { LabsBadge } from './parts'

/* /bots/new: the Create bot wizard. You brief Neo in chat, Neo drafts the
 * whole bot (name, job, rules, rhythms, cap) and refines it each turn, and
 * the live preview on the right is always editable by hand. Nothing exists
 * until you tap Create bot. Copy rules: no em or en dashes. */

const GREETING =
  "Let's hire a bot. What job should it own? Describe it the way you'd brief a new teammate: what it watches, what it produces, and how often."

const EXAMPLES = [
  'Watch our top competitors and send me a weekly summary of what they shipped',
  'Every morning, scan my inbox for anything urgent and draft replies for me to approve',
  'Track open support tickets and flag anything stale for more than two days',
]

const BLANK: BotDraft = {
  name: '',
  job: '',
  persona: '',
  rules: [],
  weekly_cap_usd: 25,
  autonomy: 'ask',
  rhythms: [{ kind: 'weekly_plan', every: 'week:MON', at: '07:00', model: 'sonnet', signoff: true }],
}

const field = 'w-full rounded-card border border-line bg-paper px-3 py-2 text-[14px] text-ink'
const label = 'text-2xs font-medium uppercase tracking-wide text-ink-muted'

export function NewBot() {
  const navigate = useNavigate()
  const [messages, setMessages] = useState<WizardMessage[]>([{ role: 'neo', text: GREETING }])
  const [draft, setDraft] = useState<BotDraft | null>(null)
  const [ready, setReady] = useState(false)
  const [input, setInput] = useState('')
  const [thinking, setThinking] = useState(false)
  const [creating, setCreating] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const endRef = useRef<HTMLDivElement>(null)
  const ac = useRef<AbortController | null>(null)

  useEffect(() => { endRef.current?.scrollIntoView?.({ block: 'end' }) }, [messages, thinking])
  useEffect(() => () => ac.current?.abort(), [])

  async function send(text: string) {
    const t = text.trim()
    if (!t || thinking) return
    const next: WizardMessage[] = [...messages, { role: 'user', text: t }]
    setMessages(next)
    setInput('')
    setError(null)
    setThinking(true)
    ac.current?.abort()
    ac.current = new AbortController()
    try {
      // The greeting is UI chrome, not part of the conversation the model reads.
      const r = await draftBot(next.slice(1), draft, ac.current.signal)
      setMessages(m => [...m, { role: 'neo', text: r.reply }])
      setDraft(r.draft)
      setReady(r.ready || !r.ai)
    } catch (e) {
      if ((e as { name?: string }).name === 'AbortError') return
      setError(e instanceof Error ? e.message : 'Neo could not draft that. Try again.')
    } finally {
      setThinking(false)
    }
  }

  async function create() {
    if (!draft || creating) return
    setCreating(true)
    setError(null)
    try {
      const { bot } = await createBot(draft)
      navigate(`/bots/${encodeURIComponent(bot.slug)}`)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not create the bot.')
      setCreating(false)
    }
  }

  const canCreate = !!draft && draft.name.trim() !== '' && draft.job.trim() !== '' && draft.rhythms.length > 0

  return (
    <main className="min-h-app bg-canvas text-ink">
      <TopBar
        title="New bot"
        busy={thinking || creating}
        lead={
          <Link to="/bots" aria-label="Back to bots" className={clsx(TOP_BAR_LEAD_LINK, 'hidden sm:grid')}>
            <CaretLeft size={16} weight="bold" />
          </Link>
        }
      />
      <div className="mx-auto max-w-[72rem] px-4 pb-16 pt-4 sm:px-8">
        <p className="text-2xs text-ink-muted">
          <Link to="/bots" className="hover:underline">Bots</Link> / New bot
        </p>
        <div className="mt-1 flex items-center gap-2">
          <h2 className="text-[22px] font-semibold text-ink">Create a bot</h2>
          <LabsBadge />
        </div>

        <div className="mt-4 grid grid-cols-1 gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,26rem)]">
          {/* ------------------------------------------------ chat */}
          <section aria-label="Setup chat" className="flex min-h-[26rem] flex-col rounded-card border border-line bg-surface shadow-soft">
            <ol className="flex-1 space-y-3 overflow-y-auto p-4" data-testid="wizard-chat">
              {messages.map((m, i) => (
                <li key={i} className={clsx('flex', m.role === 'user' ? 'justify-end' : 'justify-start')}>
                  <div className={clsx('max-w-[85%] whitespace-pre-wrap rounded-card px-3 py-2 text-[14px]',
                    m.role === 'user' ? 'bg-ink text-canvas' : 'bg-bubble text-ink')}>
                    {m.role === 'neo' && <Sparkle size={12} weight="fill" className="mr-1 inline text-ink-muted" />}
                    {m.text}
                  </div>
                </li>
              ))}
              {thinking && (
                <li className="flex justify-start">
                  <div className="rounded-card bg-bubble px-3 py-2 text-[14px] text-ink-muted" data-testid="wizard-thinking">
                    Drafting your bot…
                  </div>
                </li>
              )}
              <div ref={endRef} />
            </ol>

            {messages.length === 1 && (
              <div className="flex flex-wrap gap-2 px-4 pb-2">
                {EXAMPLES.map(x => (
                  <button key={x} type="button" onClick={() => void send(x)}
                    className="rounded-full border border-line bg-paper px-3 py-1.5 text-left text-[12px] text-ink-soft hover:border-ink-muted">
                    {x}
                  </button>
                ))}
              </div>
            )}

            <form className="flex items-end gap-2 border-t border-line p-3"
              onSubmit={e => { e.preventDefault(); void send(input) }}>
              <textarea
                aria-label="Message"
                rows={2}
                value={input}
                onChange={e => setInput(e.target.value)}
                onKeyDown={e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); void send(input) } }}
                placeholder={draft ? 'Refine it: "make it daily", "add a rule"…' : 'Describe the job…'}
                className={clsx(field, 'min-h-[2.75rem] resize-none')}
              />
              <button type="submit" aria-label="Send" disabled={!input.trim() || thinking}
                className="grid h-11 w-11 shrink-0 place-items-center rounded-full bg-ink text-canvas disabled:opacity-40">
                <ArrowUp size={18} weight="bold" />
              </button>
            </form>
            {!draft && (
              <button type="button" onClick={() => setDraft({ ...BLANK, rhythms: BLANK.rhythms.map(r => ({ ...r })) })}
                className="px-4 pb-3 text-left text-[12px] text-ink-muted underline">
                Skip the chat and fill it in yourself
              </button>
            )}
          </section>

          {/* ------------------------------------------------ preview */}
          <section aria-label="Bot preview" className="rounded-card border border-line bg-surface p-4 shadow-soft" data-testid="wizard-preview">
            {!draft ? (
              <div className="grid h-full place-items-center py-10 text-center">
                <div>
                  <Robot size={28} className="mx-auto text-ink-muted" />
                  <p className="mt-2 text-[14px] font-medium text-ink">Your bot appears here</p>
                  <p className="mt-1 text-[12px] text-ink-muted">Describe the job and Neo drafts it. Every field stays editable.</p>
                </div>
              </div>
            ) : (
              <DraftEditor draft={draft} onChange={setDraft} />
            )}

            {error && <p role="alert" className="mt-3 text-[13px] text-red-deep">{error}</p>}

            {draft && (
              <div className="mt-4 border-t border-line pt-3">
                {!ready && <p className="mb-2 text-[12px] text-ink-muted">Neo still has a question. You can answer it or create now.</p>}
                <button type="button" onClick={() => void create()} disabled={!canCreate || creating}
                  className="h-11 w-full rounded-full bg-ink text-[14px] font-semibold text-canvas disabled:opacity-40">
                  {creating ? 'Creating…' : 'Create bot'}
                </button>
                <p className="mt-2 text-center text-[11px] text-ink-muted">
                  Bots never send, post or spend on their own. Every outward step is a card you approve.
                </p>
              </div>
            )}
          </section>
        </div>
      </div>
    </main>
  )
}

function DraftEditor({ draft, onChange }: { draft: BotDraft; onChange: (d: BotDraft) => void }) {
  const set = (patch: Partial<BotDraft>) => onChange({ ...draft, ...patch })
  const setRhythm = (i: number, patch: Partial<DraftRhythm>) =>
    set({ rhythms: draft.rhythms.map((r, j) => (j === i ? { ...r, ...patch } : r)) })
  const addRhythm = () => {
    const taken = new Set(draft.rhythms.map(r => r.kind))
    let kind = 'daily_work'
    for (let n = 2; taken.has(kind); n++) kind = `daily_work_${n}`
    set({ rhythms: [...draft.rhythms, { kind, every: 'day', at: '09:00', model: 'sonnet', signoff: false }] })
  }

  return (
    <div className="space-y-3">
      <label className="block">
        <span className={label}>Name</span>
        <input value={draft.name} onChange={e => set({ name: e.target.value })} maxLength={60}
          className={clsx(field, 'mt-1 h-10 font-semibold')} data-testid="draft-name" />
      </label>
      <label className="block">
        <span className={label}>Job</span>
        <textarea value={draft.job} onChange={e => set({ job: e.target.value })} rows={3} maxLength={1000}
          className={clsx(field, 'mt-1')} data-testid="draft-job" />
      </label>
      <label className="block">
        <span className={label}>Persona</span>
        <textarea value={draft.persona} onChange={e => set({ persona: e.target.value })} rows={2} maxLength={1000}
          className={clsx(field, 'mt-1')} />
      </label>
      <label className="block">
        <span className={label}>Rules (one per line)</span>
        <textarea value={draft.rules.join('\n')} rows={3}
          onChange={e => set({ rules: e.target.value.split('\n') })}
          onBlur={() => set({ rules: draft.rules.map(r => r.trim()).filter(Boolean) })}
          className={clsx(field, 'mt-1')} data-testid="draft-rules" />
      </label>

      <div>
        <span className={label}>Rhythms</span>
        <ul className="mt-1 space-y-2" data-testid="draft-rhythms">
          {draft.rhythms.map((r, i) => (
            <li key={i} className="rounded-card border border-line bg-paper p-2">
              <div className="flex items-center justify-between gap-2">
                <span className="text-[13px] font-medium text-ink">{kindLabel(r.kind)}</span>
                <button type="button" aria-label={`Remove ${kindLabel(r.kind)}`} disabled={draft.rhythms.length <= 1}
                  onClick={() => set({ rhythms: draft.rhythms.filter((_, j) => j !== i) })}
                  className="text-ink-muted hover:text-red-deep disabled:opacity-30">
                  <Trash size={14} />
                </button>
              </div>
              <div className="mt-1.5 grid grid-cols-3 gap-1.5">
                <CadenceSelect every={r.every} onChange={every => setRhythm(i, { every })} />
                <input type="time" aria-label="At" value={r.at} onChange={e => setRhythm(i, { at: e.target.value })}
                  className="h-9 rounded-card border border-line bg-surface px-2 text-[12px]" />
                <select aria-label="Model" value={r.model} onChange={e => setRhythm(i, { model: e.target.value })}
                  className="h-9 rounded-card border border-line bg-surface px-1 text-[12px]">
                  {RHYTHM_MODELS.map(m => <option key={m.value} value={m.value}>{m.label}</option>)}
                </select>
              </div>
              <label className="mt-1.5 flex items-center gap-2 text-[12px] text-ink-soft">
                <input type="checkbox" checked={r.signoff} onChange={e => setRhythm(i, { signoff: e.target.checked })} />
                I sign off on this round's plan before anything runs
              </label>
            </li>
          ))}
        </ul>
        {draft.rhythms.length < 12 && (
          <button type="button" onClick={addRhythm} className="mt-2 inline-flex items-center gap-1 text-[12px] font-medium text-blue-deep">
            <Plus size={12} weight="bold" /> Add rhythm
          </button>
        )}
      </div>

      <div className="grid grid-cols-2 gap-3">
        <label className="block">
          <span className={label}>Weekly cap (USD)</span>
          <input type="number" min={1} step={1} value={draft.weekly_cap_usd}
            onChange={e => set({ weekly_cap_usd: Number(e.target.value) })}
            className={clsx(field, 'mt-1 h-10')} />
        </label>
        <div>
          <span className={label}>Autonomy</span>
          <div className="mt-1 grid h-10 grid-cols-2 gap-1 rounded-card bg-bubble p-1" role="radiogroup" aria-label="Autonomy">
            {(['ask', 'auto'] as const).map(a => (
              <button key={a} type="button" role="radio" aria-checked={draft.autonomy === a}
                onClick={() => set({ autonomy: a })}
                className={clsx('rounded-card text-[12px] font-medium', draft.autonomy === a ? 'bg-surface text-ink shadow-soft' : 'text-ink-muted')}>
                {a === 'ask' ? 'Ask me first' : 'Act on its own'}
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  )
}

const CADENCES: { value: string; label: string }[] = [
  { value: 'day', label: 'Daily' },
  { value: 'weekdays', label: 'Weekdays (Mon to Fri)' },
  ...DOWS.map(d => ({ value: `week:${d}`, label: `Weekly ${DOW_LABEL[d]}` })),
  { value: 'month', label: 'Monthly' },
  { value: 'quarter', label: 'Quarterly' },
  { value: 'min:60', label: 'Hourly' },
  { value: 'min:30', label: 'Every 30 min' },
]

function CadenceSelect({ every, onChange }: { every: string; onChange: (v: string) => void }) {
  const c: Cadence = parseEvery(every)
  const current = buildEvery(c)
  const opts = CADENCES.some(o => o.value === current) ? CADENCES : [...CADENCES, { value: current, label: everyLabel(current) }]
  return (
    <select aria-label="Every" value={current} onChange={e => onChange(e.target.value)}
      className="h-9 rounded-card border border-line bg-surface px-1 text-[12px]">
      {opts.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
    </select>
  )
}
