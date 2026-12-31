import { useState } from 'react'
import clsx from 'clsx'
import { Plus } from '@phosphor-icons/react'
import type { Rhythm, RhythmInput } from '../../pages/bots/types'
import {
  buildEvery, DOWS, DOW_LABEL, everyLabel, kindLabel, modelHint, parseEvery, relTime, absTime,
  RHYTHM_MODELS, type Cadence, type CadenceMode,
} from '../../pages/bots/format'
import { Sheet } from './Sheet'

/* The rhythm list (tap a card to edit, a switch to enable) and the editor
 * sheet: cadence picker, time, zone, model with a cost hint, sign-off,
 * enabled, and delete behind a confirm. */

const CADENCES: { mode: CadenceMode; label: string }[] = [
  { mode: 'min', label: 'Every N min' },
  { mode: 'day', label: 'Daily' },
  { mode: 'weekdays', label: 'Weekdays' },
  { mode: 'week', label: 'Weekly' },
  { mode: 'month', label: 'Monthly' },
  { mode: 'quarter', label: 'Quarterly' },
]

const KIND_SUGGESTIONS = ['heartbeat', 'daily_work', 'weekly_plan', 'monthly_review', 'quarterly_arc']

const ZONES = [
  'America/Los_Angeles', 'America/Denver', 'America/Chicago', 'America/New_York', 'UTC',
  'Europe/London', 'America/Tegucigalpa',
]

export type RhythmOps = {
  saveRhythm: (id: Rhythm['id'], patch: Partial<RhythmInput>) => Promise<string | null>
  createRhythm: (input: RhythmInput) => Promise<string | null>
  removeRhythm: (id: Rhythm['id']) => Promise<string | null>
}

export function isEnabled(r: Rhythm): boolean {
  return r.enabled !== false
}

export function RhythmList({ rhythms, ops, defaultTz }: { rhythms: Rhythm[]; ops: RhythmOps; defaultTz?: string }) {
  const [editing, setEditing] = useState<Rhythm | 'new' | null>(null)
  const [rowError, setRowError] = useState<{ id: Rhythm['id']; msg: string } | null>(null)

  async function toggle(r: Rhythm) {
    setRowError(null)
    const err = await ops.saveRhythm(r.id, { enabled: !isEnabled(r) })
    if (err) setRowError({ id: r.id, msg: err })
  }

  return (
    <>
      {rhythms.length === 0 && <p className="text-[13px] text-ink-muted">No rhythms yet. Add one so the bot works on a schedule.</p>}
      <ul className="grid grid-cols-1 gap-2 sm:grid-cols-2">
        {rhythms.map(rh => {
          const on = isEnabled(rh)
          return (
            <li key={rh.id} className={clsx('flex items-start gap-2 rounded-card border border-line p-3', !on && 'opacity-60')}>
              <button
                type="button"
                onClick={() => setEditing(rh)}
                data-testid={`rhythm-${rh.id}`}
                className="min-w-0 flex-1 text-left"
              >
                <span className="block text-2xs text-ink-muted">
                  {[everyLabel(rh.every), parseEvery(rh.every).mode === 'min' ? null : rh.at, rh.tz].filter(Boolean).join(' · ')}
                </span>
                <span className="block text-[14px] font-semibold text-ink">
                  {kindLabel(rh.kind)}{rh.signoff ? ', your sign-off' : ''}
                </span>
                <span className="block text-2xs text-ink-muted" title={absTime(rh.next_fire_at)}>
                  {[rh.model, !on ? 'off' : rh.next_fire_at ? `next ${relTime(rh.next_fire_at)}` : null].filter(Boolean).join(' · ')}
                </span>
                {rowError?.id === rh.id && <span role="alert" className="mt-1 block text-[12px] text-red-deep">{rowError.msg}</span>}
              </button>
              <Switch checked={on} onChange={() => void toggle(rh)} label={`${kindLabel(rh.kind)} enabled`} />
            </li>
          )
        })}
      </ul>
      <button
        type="button"
        onClick={() => setEditing('new')}
        className="mt-2 inline-flex h-9 items-center gap-1.5 rounded-pill px-2 text-[13px] font-medium text-blue-deep hover:bg-bubble"
      >
        <Plus size={13} weight="bold" /> Add rhythm
      </button>
      {editing && (
        <RhythmSheet
          rhythm={editing === 'new' ? null : editing}
          defaultTz={defaultTz}
          ops={ops}
          onClose={() => setEditing(null)}
        />
      )}
    </>
  )
}

export function Switch({ checked, onChange, label, disabled }: { checked: boolean; onChange: (v: boolean) => void; label: string; disabled?: boolean }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className={clsx(
        'relative inline-flex h-7 w-12 shrink-0 items-center rounded-pill transition-colors disabled:opacity-50',
        checked ? 'bg-teal' : 'bg-bubble ring-1 ring-inset ring-line',
      )}
    >
      <span className={clsx('inline-block size-5 rounded-full bg-paper shadow transition-transform', checked ? 'translate-x-6' : 'translate-x-1')} />
    </button>
  )
}

function browserTz(): string {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC' } catch { return 'UTC' }
}

export function RhythmSheet({
  rhythm, ops, onClose, defaultTz,
}: {
  rhythm: Rhythm | null
  ops: RhythmOps
  onClose: () => void
  defaultTz?: string
}) {
  const [kind, setKind] = useState(rhythm?.kind ?? '')
  const [cad, setCad] = useState<Cadence>(() => parseEvery(rhythm?.every ?? 'day'))
  // <input type=time> needs HH:MM; tolerate a legacy "Mon 08:00".
  const [at, setAt] = useState(() => /\d{2}:\d{2}/.exec(rhythm?.at ?? '')?.[0] ?? '09:00')
  const [tz, setTz] = useState(rhythm?.tz ?? defaultTz ?? browserTz())
  const [model, setModel] = useState(rhythm?.model ?? 'sonnet')
  const [signoff, setSignoff] = useState(rhythm?.signoff ?? false)
  const [enabled, setEnabled] = useState(rhythm ? isEnabled(rhythm) : true)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)

  const zones = Array.from(new Set([tz, ...ZONES, browserTz()].filter(Boolean)))
  const models = RHYTHM_MODELS.some(m => m.value === model) ? RHYTHM_MODELS : [{ value: model, label: model, hint: modelHint(model) }, ...RHYTHM_MODELS]

  async function save() {
    const k = kind.trim().toLowerCase().replace(/\s+/g, '_')
    if (!k) { setError('Give the rhythm a name, like weekly_plan.'); return }
    if (cad.mode === 'min' && (!Number.isFinite(cad.n) || cad.n < 5)) { setError('Every N minutes must be 5 or more.'); return }
    if (!/^\d{2}:\d{2}$/.test(at)) { setError('Pick a time like 09:00.'); return }
    const input: RhythmInput = { kind: k, every: buildEvery(cad), at, tz, model, signoff, enabled }
    setBusy(true)
    setError(null)
    const err = rhythm ? await ops.saveRhythm(rhythm.id, input) : await ops.createRhythm(input)
    setBusy(false)
    if (err) setError(err)
    else onClose()
  }

  async function remove() {
    if (!rhythm) return
    setBusy(true)
    setError(null)
    const err = await ops.removeRhythm(rhythm.id)
    setBusy(false)
    if (err) { setError(err); setConfirmDelete(false) }
    else onClose()
  }

  const field = 'h-11 w-full rounded-card border border-line bg-paper px-3 text-[15px] text-ink'
  const lbl = 'flex flex-col gap-1 text-2xs font-medium text-ink-muted'

  return (
    <Sheet
      title={rhythm ? `Edit ${kindLabel(rhythm.kind)}` : 'New rhythm'}
      labelId="rhythm-sheet-title"
      onClose={onClose}
      footer={
        <div className="space-y-2">
          {error && <p role="alert" className="text-[13px] text-red-deep">{error}</p>}
          {confirmDelete ? (
            <div className="flex items-center gap-2">
              <span className="flex-1 text-[13px] text-ink">Delete this rhythm for good?</span>
              <button type="button" onClick={() => setConfirmDelete(false)} className="h-10 rounded-pill px-3 text-[13px] font-medium text-ink-soft hover:bg-bubble">Keep</button>
              <button type="button" onClick={() => void remove()} disabled={busy} className="h-10 rounded-pill bg-red px-4 text-[13px] font-semibold text-on-red disabled:opacity-60">Delete</button>
            </div>
          ) : (
            <div className="flex items-center gap-2">
              {rhythm && (
                <button type="button" onClick={() => setConfirmDelete(true)} className="h-10 rounded-pill px-3 text-[13px] font-medium text-red-deep hover:bg-bubble">Delete</button>
              )}
              <span className="flex-1" />
              <button type="button" onClick={onClose} className="h-10 rounded-pill px-3 text-[13px] font-medium text-ink-soft hover:bg-bubble">Cancel</button>
              <button type="button" onClick={() => void save()} disabled={busy} className="h-10 rounded-pill bg-ink px-5 text-[13px] font-semibold text-canvas disabled:opacity-60">
                {busy ? 'Saving…' : rhythm ? 'Save' : 'Add'}
              </button>
            </div>
          )}
        </div>
      }
    >
      <div className="space-y-4">
        <label className={lbl}>
          What it does
          <input list="rhythm-kinds" value={kind} onChange={e => setKind(e.target.value)} placeholder="weekly_plan" className={field} />
          <datalist id="rhythm-kinds">{KIND_SUGGESTIONS.map(k => <option key={k} value={k} />)}</datalist>
        </label>

        <fieldset>
          <legend className="text-2xs font-medium text-ink-muted">How often</legend>
          <div role="radiogroup" aria-label="How often" className="mt-1 flex flex-wrap gap-1.5">
            {CADENCES.map(c => (
              <button
                key={c.mode}
                type="button"
                role="radio"
                aria-checked={cad.mode === c.mode}
                onClick={() => setCad(x => ({ ...x, mode: c.mode }))}
                className={clsx(
                  'h-9 rounded-pill px-3 text-[13px] font-medium',
                  cad.mode === c.mode ? 'bg-ink text-canvas' : 'bg-bubble text-ink-soft',
                )}
              >
                {c.label}
              </button>
            ))}
          </div>
          {cad.mode === 'min' && (
            <label className={clsx(lbl, 'mt-2')}>
              Minutes between runs
              <input type="number" inputMode="numeric" min={5} step={5} value={cad.n}
                onChange={e => setCad(x => ({ ...x, n: Number(e.target.value) }))} className={field} />
            </label>
          )}
          {cad.mode === 'week' && (
            <div role="radiogroup" aria-label="Day of week" className="mt-2 grid grid-cols-7 gap-1">
              {DOWS.map(d => (
                <button key={d} type="button" role="radio" aria-checked={cad.dow === d}
                  onClick={() => setCad(x => ({ ...x, dow: d }))}
                  className={clsx('h-9 rounded-card text-[12px] font-medium', cad.dow === d ? 'bg-ink text-canvas' : 'bg-bubble text-ink-soft')}>
                  {DOW_LABEL[d]}
                </button>
              ))}
            </div>
          )}
          {(cad.mode === 'month' || cad.mode === 'quarter') && (
            <p className="mt-1.5 text-2xs text-ink-muted">Runs on the first day of each {cad.mode === 'month' ? 'month' : 'quarter'}.</p>
          )}
        </fieldset>

        <div className="grid grid-cols-2 gap-2">
          <label className={lbl}>
            {cad.mode === 'min' ? 'Starting at' : 'Time'}
            <input type="time" value={at ?? ''} onChange={e => setAt(e.target.value)} className={field} />
          </label>
          <label className={lbl}>
            Zone
            <select value={tz} onChange={e => setTz(e.target.value)} className={field}>
              {zones.map(z => <option key={z} value={z}>{z.replace(/_/g, ' ')}</option>)}
            </select>
          </label>
        </div>

        <div>
          <label className={lbl}>
            Model
            <select value={model} onChange={e => setModel(e.target.value)} className={field}>
              {models.map(m => <option key={m.value} value={m.value}>{m.label}</option>)}
            </select>
          </label>
          <p className="mt-1 text-2xs text-ink-muted" data-testid="model-hint">{modelHint(model)}</p>
        </div>

        <div className="flex items-center justify-between gap-3">
          <span>
            <span className="block text-[14px] font-medium text-ink">Needs your sign-off</span>
            <span className="block text-2xs text-ink-muted">The bot waits for your OK before acting on this round.</span>
          </span>
          <Switch checked={signoff} onChange={setSignoff} label="Needs your sign-off" />
        </div>
        <div className="flex items-center justify-between gap-3">
          <span>
            <span className="block text-[14px] font-medium text-ink">Enabled</span>
            <span className="block text-2xs text-ink-muted">Off keeps it here but it never fires.</span>
          </span>
          <Switch checked={enabled} onChange={setEnabled} label="Enabled" />
        </div>
      </div>
    </Sheet>
  )
}
