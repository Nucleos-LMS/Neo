import { useEffect, useState } from 'react'
import { getSafeDefaults, setSafeDefault, type SafeDefaults } from '../../lib/api'

const FIELD = 'mt-2 rounded-lg border border-line bg-canvas px-3 py-2 text-[14px] text-ink'

/** Whether phone callers are checked, and how long update records last. Super admins only (the server enforces
 *  it). Shows what is in force now, chosen or default. */
export function SafeDefaultsSection({ superAdmin }: { superAdmin: boolean }) {
  const [now, setNow] = useState<SafeDefaults | null>(null)
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null)

  useEffect(() => {
    if (!superAdmin) return
    const ac = new AbortController()
    getSafeDefaults(ac.signal).then(setNow).catch(() => {
      if (!ac.signal.aborted) setNote({ ok: false, text: 'Could not read these settings.' })
    })
    return () => ac.abort()
  }, [superAdmin])

  if (!superAdmin) return null

  const save = async (patch: Record<string, string | boolean>) => {
    setNote(null)
    try {
      setNow(await setSafeDefault(patch))
      setNote({ ok: true, text: 'Saved.' })
    } catch (e) {
      setNote({ ok: false, text: e instanceof Error ? e.message : 'Could not save.' })
    }
  }

  return (
    <section className="rounded-card border border-line bg-paper p-5">
      <h3 className="text-[15px] font-medium text-ink">Phone callers and update records</h3>
      {now && (
        <div className="mt-3 flex flex-col gap-4 text-[13px] text-ink">
          <label className="flex items-start gap-2">
            <input
              type="checkbox"
              className="mt-0.5"
              checked={now.caller_id_required}
              onChange={e => save({ caller_id_required: e.target.checked })}
            />
            <span>
              Refuse phone callers whose number the phone company cannot confirm
              <span className="block text-ink-muted">
                A caller's number can be faked. Some real calls arrive
                unconfirmed too, for example from an office line.
              </span>
            </span>
          </label>
          <label>
            Update records this instance publishes expire after
            <br />
            <select
              className={FIELD}
              value={now.update_record_days}
              onChange={e => save({ update_record_days: e.target.value })}
            >
              {['30', '90', '180', '365'].map(d => <option key={d} value={d}>{d} days</option>)}
              <option value="0">Never</option>
              {!['0', '30', '90', '180', '365'].includes(now.update_record_days) && (
                <option value={now.update_record_days}>Set in the server's environment file</option>
              )}
            </select>
            <span className="mt-1 block text-ink-muted">
              Only matters if you publish releases. Publish again before the time
              is up, or other instances cannot update.
            </span>
          </label>
        </div>
      )}
      {note && (
        <p role="status" className={`mt-3 text-[13px] ${note.ok ? 'text-ink-muted' : 'text-red'}`}>{note.text}</p>
      )}
    </section>
  )
}
