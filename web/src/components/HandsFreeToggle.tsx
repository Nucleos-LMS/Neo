import { useEffect, useState } from 'react'
import clsx from 'clsx'
import { Headset, MicrophoneSlash, CircleNotch, SpeakerHigh } from '@phosphor-icons/react'
import { useHandsFree, type HandsFree } from '../lib/handsFree'
import { barView, pauseReasonText } from '../lib/micState'
import { useMicLevel, meterFill } from '../lib/micLevel'
import { useAutoSendCountdown, countdownProgress, ringDashOffset, type Countdown } from '../lib/autoSendCountdown'

/**
 * Hands-free lives IN the composer (Avery: "Merge the fields of the
 * input text. You don't need a separate hands-free UI"). What used to be a
 * docked bar is now: this on/off toggle beside the mic, the words in the
 * composer's own textarea, a one-line status in the composer's hint row, and
 * the auto-send countdown as a ring around Send.
 */

/** Live input level, drawn inside the toggle: you SEE it hearing you. Its own
 *  store subscription, so the 20Hz level never re-renders the composer. */
function MicMeter() {
  const fill = meterFill(useMicLevel())
  return (
    <span className="flex h-3.5 shrink-0 items-end gap-[2px]" data-testid="handsfree-meter" aria-hidden="true">
      {[0.15, 0.4, 0.65, 0.9].map(t => (
        <span
          key={t}
          className="w-[2.5px] rounded-full bg-paper transition-[height,opacity] duration-75"
          style={{ height: `${Math.round(30 + t * 70)}%`, opacity: fill >= t ? 1 : 0.45 }}
        />
      ))}
    </span>
  )
}

/** The on/off control next to the mic. Off: starts listening (a user gesture,
 *  which iOS needs for the mic). On: shows what the session is doing and ends
 *  it on tap. */
export function HandsFreeToggle({ hf, disabled }: { hf: HandsFree; disabled?: boolean }) {
  const micStatus = hf.micStatus ?? null
  if (!hf.active) {
    return (
      <button
        type="button"
        onClick={hf.startListening}
        disabled={disabled}
        aria-label="Start hands-free"
        title="Hands-free: talk, and it sends when you pause"
        data-testid="handsfree-toggle"
        data-on="false"
        className="rounded-pill p-1.5 text-ink-muted hover:bg-sage-soft hover:text-ink-soft focus:outline-none focus-visible:ring-2 focus-visible:ring-sage disabled:opacity-60"
      >
        <Headset size={18} weight="duotone" />
      </button>
    )
  }
  const view = barView(hf.state, micStatus, hf.buffer)
  const paused = view.tone === 'paused'
  const busy = view.tone === 'busy'
  const showMeter = !!micStatus?.live && (hf.state === 'listening' || hf.state === 'waiting')
  return (
    <button
      type="button"
      onClick={hf.stop}
      aria-label="Exit hands-free mode"
      aria-pressed="true"
      title="Hands-free is on — tap to stop"
      data-testid="handsfree-toggle"
      data-on="true"
      data-mic={micStatus ? (micStatus.live ? 'live' : micStatus.reason) : 'none'}
      className={clsx(
        'inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-paper focus:outline-none focus-visible:ring-2 focus-visible:ring-sage-deep',
        paused ? 'bg-danger' : 'bg-sage hover:bg-sage-deep',
      )}
    >
      {paused ? (
        <MicrophoneSlash size={15} weight="fill" />
      ) : busy ? (
        <CircleNotch size={15} weight="bold" className="animate-spin" />
      ) : hf.state === 'speaking' ? (
        <SpeakerHigh size={15} weight="fill" />
      ) : showMeter ? (
        // Listening over a live mic: the level IS the icon, so you see it
        // hearing you without spending phone width on a second widget.
        <MicMeter />
      ) : (
        <Headset size={15} weight="fill" />
      )}
    </button>
  )
}

/** The hands-free status, in the composer's hint row (no second panel). A
 *  broken mic reads "Reconnecting mic…" while lib/micSupervisor heals it; only
 *  a browser that demands a gesture makes the line a resume button (any touch
 *  on the page works too — the provider listens document-wide). "Mic paused"
 *  for the record button / background is a plain label: tapping it must not
 *  steal the mic back from the recorder. */
/** Shown in EVERY state while the session recorder is on (lib/voiceRecorder):
 *  a recorded mic must never be a secret. The recorded person did not turn it
 *  on themselves (an administrator does), so it says so in full until they
 *  close the explanation; the red line itself cannot be closed. */
let explained = false

export function RecordingNotice() {
  const [open, setOpen] = useState(!explained)
  const flip = () => { explained = true; setOpen(o => !o) }
  return (
    <div data-testid="handsfree-recording" role="status"
         className="mx-auto mt-2 max-w-[50rem] rounded-lg border border-danger px-3 py-1 text-[13px] text-ink">
      <div className="flex items-center gap-2">
        <span aria-hidden className="inline-block h-2.5 w-2.5 shrink-0 animate-pulse rounded-full bg-danger motion-reduce:animate-none" />
        <strong className="font-medium text-danger">You are being recorded</strong>
        <button type="button" onClick={flip} aria-expanded={open}
                className="ml-auto min-h-[36px] px-1 font-medium text-ink-soft underline underline-offset-2 hover:text-ink">
          {open ? 'Got it' : 'What is recorded?'}
        </button>
      </div>
      {open && (
        <p className="pb-1.5">
          An administrator of this Neo turned recording on for your account, to find faults in hands-free.
          While hands-free is on it saves what your microphone hears, what Neo says and what is on this
          screen. It is deleted 14 days later. To stop, leave hands-free mode.
        </p>
      )}
    </div>
  )
}

/** The same notice for a page that hides the message box (a bot's other tabs):
 *  the recorder keeps running there. */
export function RecordingNoticeWithoutChat() {
  const hf = useHandsFree()
  return hf?.active && hf.recording ? <div className="px-4 pb-2"><RecordingNotice /></div> : null
}

export function HandsFreeStatus({ hf }: { hf: HandsFree }) {
  return <StatusBody hf={hf} />
}

function StatusBody({ hf }: { hf: HandsFree }) {
  const micStatus = hf.micStatus ?? null
  const view = barView(hf.state, micStatus, hf.buffer)
  if (view.tone === 'paused') {
    const why = micStatus && !micStatus.live && micStatus.reason !== 'connecting'
      ? pauseReasonText(micStatus.reason) : ''
    const tappable = !!micStatus && !micStatus.live && !!micStatus.needsTap
    if (!tappable) {
      return (
        <span data-testid="handsfree-paused" className="font-medium text-danger">
          {view.label}{why ? ` — ${why}` : ''}
        </span>
      )
    }
    return (
      <button
        type="button"
        onClick={hf.resume}
        data-testid="handsfree-resume"
        aria-label={`Mic paused: ${why}. Tap to resume listening`}
        className="text-left font-medium text-danger underline decoration-danger/40 underline-offset-2"
      >
        {view.label}{why ? ` — ${why}` : ''}
      </button>
    )
  }
  if (hf.error) return <span className="text-danger">{hf.error}</span>
  const r = hf.reading
  const c = !r ? hf.cursor : null
  return (
    <span data-testid="handsfree-status" className="text-sage-deep">
      Hands-free · {view.label}
      {r && r.total > 1 ? ` · paragraph ${r.para + 1} of ${r.total}` : ''}
      {!hf.mic && hf.state !== 'starting' ? ' · reading replies aloud' : ''}
      {c && hf.resumeReading ? (
        <>
          {' · '}
          <button
            type="button"
            data-testid="handsfree-resume-reading"
            onClick={hf.resumeReading}
            aria-label={c.word
              ? `Resume reading from “${c.word}”, paragraph ${c.para + 1} of ${c.total}`
              : `Resume reading from paragraph ${c.para + 1} of ${c.total}`}
            className="font-medium underline decoration-sage/50 underline-offset-2"
          >
            Resume reading ({c.para + 1}/{c.total})
          </button>
        </>
      ) : null}
    </span>
  )
}

function prefersReducedMotion(): boolean {
  return typeof window !== 'undefined' && !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
}

const RING_R = 22
const RING_C = 2 * Math.PI * RING_R

/** Auto-send countdown ring around Send: fills over the silence window and the
 *  message sends when it's full (the provider fires the send; this only draws
 *  it). Reduced motion: a static full ring — the state, without the sweep. */
export function AutoSendRing({ enabled, countdown }: {
  enabled: boolean
  /** Draw THIS countdown instead of hands-free's shared one (the composer's
   *  mic-mode auto-send, lib/dictationAutoSend). */
  countdown?: Countdown | null
}) {
  const shared = useAutoSendCountdown()
  const c = countdown !== undefined ? countdown : shared
  const [now, setNow] = useState(() => performance.now())
  const reduced = prefersReducedMotion()
  const on = enabled && !!c
  useEffect(() => {
    if (!on || reduced) return
    let raf = 0
    const tick = () => {
      setNow(performance.now())
      raf = requestAnimationFrame(tick)
    }
    raf = requestAnimationFrame(tick)
    return () => cancelAnimationFrame(raf)
  }, [on, reduced, c])
  if (!on) return null
  const progress = reduced ? 1 : countdownProgress(c, now)
  return (
    <svg
      viewBox="0 0 48 48"
      aria-hidden="true"
      data-testid="autosend-ring"
      data-progress={progress.toFixed(2)}
      className="pointer-events-none absolute left-1/2 top-1/2 h-12 w-12 -translate-x-1/2 -translate-y-1/2 -rotate-90"
    >
      <circle cx="24" cy="24" r={RING_R} fill="none" strokeWidth="2.5" className="stroke-line" />
      <circle
        cx="24"
        cy="24"
        r={RING_R}
        fill="none"
        strokeWidth="2.5"
        strokeLinecap="round"
        strokeDasharray={RING_C}
        strokeDashoffset={ringDashOffset(progress, RING_C)}
        className={reduced ? 'stroke-sage/70' : 'stroke-sage-deep'}
      />
    </svg>
  )
}
