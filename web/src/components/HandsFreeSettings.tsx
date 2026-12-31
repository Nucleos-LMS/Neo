import { useEffect, useState } from 'react'
import clsx from 'clsx'
import { getSettings, updateSettings } from '../lib/api'
import { alertsEnabled, cacheThreadAlertsSetting } from '../lib/threadAlerts'
import { cacheDictationAutoSend, cacheDictationKeepListening } from '../lib/dictationAutoSend'
import { cacheSentChime } from '../lib/sentChime'
import { cacheVoiceMediaHooks } from '../lib/voiceHooks'

/**
 * Settings → General → Hands-free voice. One switch today:
 * "Alerts from other threads in hands-free" (user setting
 * `handsfree_thread_alerts`, default ON). Stored with the person's other
 * settings so it follows them across devices; mirrored into localStorage
 * (lib/threadAlerts) so a running session sees a flip immediately.
 *
 * And "Auto-send in mic mode" (`dictation_auto_send`, default OFF):
 * a plain composer dictation that ends counts down on the Send ring and
 * sends, like hands-free does (lib/dictationAutoSend).
 *
 * And "Keep listening after auto-send" (`dictation_keep_listening`, default
 * OFF): only usable while auto-send is on; the mic starts a new
 * take after each auto-send and never reads replies aloud. Turning auto-send
 * off greys it out and keeps its stored value (the composer ignores it).
 *
 * And "Play a sound when a message sends" (`sent_chime`, default ON):
 * the two-note chime on every hands-free send and every
 * mic-mode auto-send / spoken "Send." (lib/sentChime).
 *
 * And "Let apps react when Neo speaks" (`voice_media_hooks`, default OFF):
 * tells apps you connected that subscribed to voice events when
 * Neo starts/stops speaking, e.g. to lower music (lib/voiceHooks).
 */
export function HandsFreeSettings() {
  const [on, setOn] = useState<boolean | null>(null)
  const [autoSend, setAutoSend] = useState<boolean | null>(null)
  const [keepListening, setKeepListening] = useState<boolean | null>(null)
  const [chime, setChime] = useState<boolean | null>(null)
  const [mediaHooks, setMediaHooks] = useState<boolean | null>(null)
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const ctrl = new AbortController()
    getSettings(ctrl.signal)
      .then(r => {
        const v = alertsEnabled(r.settings.handsfree_thread_alerts)
        setOn(v)
        cacheThreadAlertsSetting(v)
        const a = r.settings.dictation_auto_send === true
        setAutoSend(a)
        cacheDictationAutoSend(a)
        const k = r.settings.dictation_keep_listening === true
        setKeepListening(k)
        cacheDictationKeepListening(k)
        const c = r.settings.sent_chime !== false
        setChime(c)
        cacheSentChime(c)
        const m = r.settings.voice_media_hooks === true
        setMediaHooks(m)
        cacheVoiceMediaHooks(m)
      })
      .catch(() => {
        if (ctrl.signal.aborted) return
        setOn(true)
        setAutoSend(false)
        setKeepListening(false)
        setChime(true)
        setMediaHooks(false)
      })
    return () => ctrl.abort()
  }, [])

  const toggle = async () => {
    if (on == null || saving) return
    const next = !on
    setSaving(true)
    setSaved(false)
    setError(null)
    try {
      const r = await updateSettings({ handsfree_thread_alerts: next })
      const v = alertsEnabled(r.settings.handsfree_thread_alerts)
      setOn(v)
      cacheThreadAlertsSetting(v)
      setSaved(true)
    } catch {
      setError("Couldn't save that. Try again.")
    } finally {
      setSaving(false)
    }
  }

  const toggleAutoSend = async () => {
    if (autoSend == null || saving) return
    const next = !autoSend
    setSaving(true)
    setSaved(false)
    setError(null)
    try {
      const r = await updateSettings({ dictation_auto_send: next })
      const v = r.settings.dictation_auto_send === true
      setAutoSend(v)
      cacheDictationAutoSend(v)
      setSaved(true)
    } catch {
      setError("Couldn't save that. Try again.")
    } finally {
      setSaving(false)
    }
  }

  const toggleKeepListening = async () => {
    if (keepListening == null || saving) return
    const next = !keepListening
    setSaving(true)
    setSaved(false)
    setError(null)
    try {
      const r = await updateSettings({ dictation_keep_listening: next })
      const v = r.settings.dictation_keep_listening === true
      setKeepListening(v)
      cacheDictationKeepListening(v)
      setSaved(true)
    } catch {
      setError("Couldn't save that. Try again.")
    } finally {
      setSaving(false)
    }
  }

  const toggleChime = async () => {
    if (chime == null || saving) return
    const next = !chime
    setSaving(true)
    setSaved(false)
    setError(null)
    try {
      const r = await updateSettings({ sent_chime: next })
      const v = r.settings.sent_chime !== false
      setChime(v)
      cacheSentChime(v)
      setSaved(true)
    } catch {
      setError("Couldn't save that. Try again.")
    } finally {
      setSaving(false)
    }
  }

  const toggleMediaHooks = async () => {
    if (mediaHooks == null || saving) return
    const next = !mediaHooks
    setSaving(true)
    setSaved(false)
    setError(null)
    try {
      const r = await updateSettings({ voice_media_hooks: next })
      const v = r.settings.voice_media_hooks === true
      setMediaHooks(v)
      cacheVoiceMediaHooks(v)
      setSaved(true)
    } catch {
      setError("Couldn't save that. Try again.")
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="mt-6 rounded-card border border-line bg-paper p-5">
      <h2 className="text-[15px] font-medium text-ink">Hands-free voice</h2>
      <p className="mt-1 text-[13px] text-ink-muted">
        While you talk to Neo hands-free in one thread, it can tell you when
        something new lands in another of your threads, after it finishes what
        it is saying and never while you are talking. Say "go to task" and the
        number to switch.
      </p>
      {on == null ? (
        <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
      ) : (
        <ul className="mt-4 divide-y divide-line">
          <li className="flex items-center justify-between gap-3 py-3">
            <div className="min-w-0">
              <span className="text-[14px] font-medium text-ink">Alerts from other threads in hands-free</span>
              <p className="text-[12px] text-ink-muted">
                Announce replies and cards from your other threads
              </p>
            </div>
            <Switch
              on={on}
              label="Alerts from other threads in hands-free"
              disabled={saving}
              onClick={() => void toggle()}
            />
          </li>
          <li className="flex items-center justify-between gap-3 py-3">
            <div className="min-w-0">
              <span className="text-[14px] font-medium text-ink">Auto-send in mic mode</span>
              <p className="text-[12px] text-ink-muted">
                When you finish dictating with the mic, send after a short
                countdown on the Send button. Typing or tapping cancels it.
              </p>
            </div>
            <Switch
              on={!!autoSend}
              label="Auto-send in mic mode"
              disabled={saving || autoSend == null}
              onClick={() => void toggleAutoSend()}
            />
          </li>
          <li className="flex items-center justify-between gap-3 py-3">
            <div className="min-w-0">
              <span className="text-[14px] font-medium text-ink">Play a sound when a message sends</span>
              <p className="text-[12px] text-ink-muted">
                A short chime each time a message goes without a tap: hands-free
                sends, including the silence auto-send, and mic-mode auto-send.
              </p>
            </div>
            <Switch
              on={chime !== false}
              label="Play a sound when a message sends"
              disabled={saving || chime == null}
              onClick={() => void toggleChime()}
            />
          </li>
          <li className="flex items-center justify-between gap-3 py-3">
            <div className="min-w-0">
              <span className="text-[14px] font-medium text-ink">Let apps react when Neo speaks</span>
              <p className="text-[12px] text-ink-muted">
                Apps you connected that ask for voice events can respond when
                Neo starts or stops talking, for example to lower your music.
              </p>
            </div>
            <Switch
              on={!!mediaHooks}
              label="Let apps react when Neo speaks"
              disabled={saving || mediaHooks == null}
              onClick={() => void toggleMediaHooks()}
            />
          </li>
          <li className={clsx('flex items-center justify-between gap-3 py-3', !autoSend && 'opacity-60')}>
            <div className="min-w-0">
              <span className="text-[14px] font-medium text-ink">Keep listening after auto-send</span>
              <p className="text-[12px] text-ink-muted" data-testid="keep-listening-desc">
                {autoSend
                  ? 'After each auto-send the mic starts listening again, without reading replies aloud. Tap Stop to end.'
                  : 'Turn on Auto-send first'}
              </p>
            </div>
            <Switch
              on={!!keepListening}
              label="Keep listening after auto-send"
              disabled={saving || keepListening == null || !autoSend}
              onClick={() => void toggleKeepListening()}
            />
          </li>
        </ul>
      )}
      <p className="mt-3 h-4 text-[12px] text-sage-deep">{error ?? (saved ? 'Saved' : '')}</p>
    </section>
  )
}

function Switch({ on, label, disabled, onClick }: {
  on: boolean
  label: string
  disabled: boolean
  onClick: () => void
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      aria-label={label}
      disabled={disabled}
      onClick={onClick}
      className={clsx(
        'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
        on ? 'bg-echo' : 'bg-line',
        disabled && 'opacity-60',
      )}
    >
      <span
        className={clsx(
          'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
          on ? 'translate-x-6' : 'translate-x-1',
        )}
      />
    </button>
  )
}
