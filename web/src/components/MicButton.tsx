import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from 'react'
import { Microphone, MicrophoneSlash, Stop, Trash, CircleNotch } from '@phosphor-icons/react'
import clsx from 'clsx'
import { useAudioRecorder, type RecorderState } from '../hooks/useAudioRecorder'
import { transcribeAudio } from '../lib/api'
import { claimMic, releaseMicOwner, micOwner } from '../lib/micOwner'
import { openLiveTranscript, type LiveSession } from '../lib/liveTranscript'

function fmt(secs: number): string {
  const m = Math.floor(secs / 60)
  const s = secs % 60
  return `${m}:${String(s).padStart(2, '0')}`
}

/**
 * Voice-to-text mic control for the composer. Idle → a mic button; while
 * recording → a tray with a live waveform (driven by the hook's RMS levels), an
 * m:ss timer, and cancel/stop controls. It does NOT auto-send; the user
 * reviews/edits.
 *
 * LIVE: while recording, words stream into the composer as they
 * are recognized — `onInterim` (a guess, shown lighter) and `onFinal`
 * (committed text). If the live take ends clean, that IS the transcript. If
 * it doesn't (no socket, Deepgram dropped), the clip is transcribed the old
 * way and `onTranscript(text, liveText)` swaps it in for whatever streamed.
 */
export type MicHandle = {
  /** True while recording or transcribing. */
  isActive: () => boolean
  /** Stop the recording (if any) and wait until every word of it is in the
   *  composer — the one-tap "Send while recording" path. */
  flush: () => Promise<void>
  /** Start a new take without a tap — the keep-listening re-arm.
   *  Never takes the mic from hands-free (resolves false instead), and
   *  resolves false when the mic can't be opened, so the caller stops. */
  start: () => Promise<boolean>
}

export const MicButton = forwardRef<MicHandle, {
  /** Final text for a take that wasn't (fully) live. `liveText` is what
   *  already streamed into the composer via onFinal, for the caller to
   *  replace rather than duplicate (lib/liveTranscript replaceLiveSuffix). */
  onTranscript: (text: string, liveText?: string) => void
  /** Live: the current not-yet-final guess ('' clears it). */
  onInterim?: (text: string) => void
  /** Live: a committed stretch of text, to append to the composer now. */
  onFinal?: (text: string) => void
  /** The take was cancelled: take back the text it streamed in. */
  onDiscardLive?: (liveText: string) => void
  disabled?: boolean
  /** Reports recording/transcribing state so the composer can keep Send
   *  enabled while the mic is live. */
  onActiveChange?: (active: boolean) => void
  /** Every take ends here once its words are in the composer — Stop, a flush,
   *  or the OS killing the mic. The composer checks for a spoken "Send."
   *  (lib/dictationSend). */
  onTakeEnd?: () => void
  /** Recorder state, for a caller drawing its own status line (the task
   *  search box shows "Listening…" / "Transcribing…"). */
  onStateChange?: (state: RecorderState) => void
  /** A small in-field control instead of the composer's waveform tray: just
   *  the mic, then a Stop (or spinner) in the same spot. */
  compact?: boolean
  /** Never take the mic from a running hands-free session — refuse instead.
   *  The composer's mic deliberately preempts hands-free; the search box must
   *  not end a conversation someone is having in another pane. */
  deferToHandsFree?: boolean
  /** Accessible name of the idle button. */
  label?: string
  /** The current error (mic refused, transcription failed), or null. */
  onErrorChange?: (message: string | null) => void
  /** Keep-listening loop is on: the mic says so between takes
   *  and in the tray, so it's obvious it is still live. */
  keepListening?: boolean
}>(function MicButton({
  onTranscript,
  onInterim,
  onFinal,
  onDiscardLive,
  disabled = false,
  onActiveChange,
  onTakeEnd,
  onStateChange,
  compact = false,
  deferToHandsFree = false,
  label = 'Record a voice message',
  onErrorChange,
  keepListening = false,
}, ref) {
  const liveRef = useRef<LiveSession | null>(null)
  const cbRef = useRef({ onTranscript, onInterim, onFinal, onDiscardLive, onTakeEnd })
  useEffect(() => { cbRef.current = { onTranscript, onInterim, onFinal, onDiscardLive, onTakeEnd } })
  const autoStopRef = useRef<(clip: { blob: Blob; mime: string } | null) => void>(() => {})
  const rec = useAudioRecorder({
    onChunk: c => liveRef.current?.push(c),
    onAutoStop: clip => autoStopRef.current(clip),
  })
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const [refused, setRefused] = useState<string | null>(null)

  const active = rec.state === 'recording' || rec.state === 'transcribing'
  useEffect(() => {
    onActiveChange?.(active)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active])

  const errored = rec.state === 'error' || !!refused
  const errorText = refused ?? rec.error
  useEffect(() => {
    onErrorChange?.(errored ? errorText || 'Microphone unavailable' : null)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [errored, errorText])
  useEffect(() => {
    onStateChange?.(rec.state)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rec.state])

  // Release the shared mic claim once the recorder is done with it (lib/micOwner).
  useEffect(() => {
    if (rec.state === 'idle' || rec.state === 'error') releaseMicOwner('recorder')
  }, [rec.state])
  useEffect(() => () => releaseMicOwner('recorder'), [])

  /**
   * Finish a take — Stop, Send-while-recording, and the OS killing the mic all
   * end here. Live first; the prerecorded clip only when live didn't finish
   * clean. Whatever was heard reaches the composer on every path.
   */
  const finishTake = async (clip: { blob: Blob; mime: string } | null) => {
    try {
      await finishTakeInner(clip)
    } finally {
      cbRef.current.onTakeEnd?.()
    }
  }
  const finishTakeInner = async (clip: { blob: Blob; mime: string } | null) => {
    const live = liveRef.current
    liveRef.current = null
    const outcome = live ? await live.finish() : null
    const cb = cbRef.current
    cb.onInterim?.('')
    if (outcome?.ok) {
      rec.setTranscribing(false)
      return
    }
    const streamed = live ? live.text().finals : ''
    const salvage = (outcome?.text || '').trim() // finals + last guess
    if (!clip) {
      if (salvage) cb.onTranscript(salvage, streamed)
      rec.setTranscribing(false)
      return
    }
    try {
      const { text } = await transcribeAudio(clip.blob, clip.mime)
      rec.setTranscribing(false)
      const trimmed = (text || '').trim()
      if (trimmed) cb.onTranscript(trimmed, streamed)
      else if (salvage) cb.onTranscript(salvage, streamed)
    } catch (err) {
      // The upload failed too: keep every word the live stream caught.
      if (salvage) cb.onTranscript(salvage, streamed)
      rec.setError(err instanceof Error ? err.message : 'Transcription failed.')
    }
  }
  useEffect(() => {
    autoStopRef.current = clip => void finishTake(clip)
  })

  useImperativeHandle(ref, () => ({
    isActive: () => rec.state === 'recording' || rec.state === 'transcribing',
    flush: async () => {
      if (rec.state !== 'recording') return
      const clip = await rec.stop()
      await finishTake(clip)
    },
    start: () => {
      if (disabled) return Promise.resolve(false)
      if (rec.state === 'recording' || rec.state === 'transcribing') return Promise.resolve(true)
      return startRecording({ deferToHandsFree: true })
    },
  }))

  // Paint the waveform from the rolling RMS levels whenever they change.
  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return
    const dpr = window.devicePixelRatio || 1
    const w = canvas.clientWidth
    const h = canvas.clientHeight
    if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
      canvas.width = w * dpr
      canvas.height = h * dpr
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    ctx.clearRect(0, 0, w, h)
    const levels = rec.levels
    if (levels.length === 0) return
    const barW = 2
    const gap = 1.5
    const step = barW + gap
    const n = Math.min(levels.length, Math.floor(w / step))
    const slice = levels.slice(levels.length - n)
    ctx.fillStyle = 'rgba(90, 122, 106, 0.9)' // sage-ish
    for (let i = 0; i < slice.length; i++) {
      const mag = Math.max(0.04, Math.min(1, slice[i] * 2.4))
      const bh = mag * (h - 4)
      const x = i * step
      const y = (h - bh) / 2
      ctx.fillRect(x, y, barW, bh)
    }
  }, [rec.levels])

  const handleStop = async () => {
    const clip = await rec.stop()
    await finishTake(clip)
  }
  // Hands-free starting takes the mic: stop like tapping Stop, so the words
  // land in the composer instead of being lost to a muted stream.
  const handleStopRef = useRef(handleStop)
  const recStateRef = useRef(rec.state)
  useEffect(() => {
    handleStopRef.current = handleStop
    recStateRef.current = rec.state
  })

  const startRecording = (opts?: { deferToHandsFree?: boolean }): Promise<boolean> => {
    if ((deferToHandsFree || opts?.deferToHandsFree) && micOwner() === 'handsfree') {
      if (deferToHandsFree) setRefused('Hands-free is using the mic')
      return Promise.resolve(false)
    }
    setRefused(null)
    // Synchronous, inside the tap: hands-free (if on) ends and frees the mic
    // before we ask iOS for it.
    claimMic('recorder', () => {
      // Already transcribing: that clip finishes on its own.
      if (recStateRef.current === 'recording') void handleStopRef.current()
    })
    // The socket opens alongside getUserMedia; chunks queue until it's up.
    liveRef.current?.abort()
    liveRef.current = openLiveTranscript({
      onInterim: t => cbRef.current.onInterim?.(t),
      onFinal: t => cbRef.current.onFinal?.(t),
      // Live died mid-take: drop the stale guess; the finals stay put and
      // the clip fills in the rest when the take ends.
      onFail: () => cbRef.current.onInterim?.(''),
    })
    return rec.start().then(ok => {
      // Mic refused: nothing will ever be streamed.
      if (!ok && liveRef.current) {
        liveRef.current.abort()
        liveRef.current = null
      }
      return ok
    })
  }
  // Trash = throw the take away, including the words it already streamed in.
  const cancelRecording = () => {
    const live = liveRef.current
    liveRef.current = null
    live?.abort()
    cbRef.current.onInterim?.('')
    const streamed = live ? live.text().finals : ''
    if (streamed) cbRef.current.onDiscardLive?.(streamed)
    rec.cancel()
  }

  // --- Compact (in-field) recording control ---
  if (compact && (rec.state === 'recording' || rec.state === 'transcribing')) {
    const busy = rec.state === 'transcribing'
    return (
      <button
        type="button"
        aria-label={busy ? 'Transcribing' : 'Stop dictation'}
        title={busy ? 'Transcribing' : `Stop (${fmt(rec.elapsed)})`}
        onClick={handleStop}
        disabled={busy}
        data-testid="mic-compact-stop"
        className="inline-flex items-center justify-center rounded-full bg-sage p-1 text-paper hover:bg-sage-deep focus:outline-none focus-visible:ring-2 focus-visible:ring-sage-deep disabled:opacity-70"
      >
        {busy ? (
          <CircleNotch size={14} weight="bold" className="animate-spin" />
        ) : (
          <Stop size={14} weight="fill" className="animate-pulse" />
        )}
      </button>
    )
  }

  // --- Recording tray ---
  if (rec.state === 'recording' || rec.state === 'transcribing') {
    const busy = rec.state === 'transcribing'
    return (
      <div className="flex min-w-0 flex-1 items-center gap-2 self-center rounded-pill border border-line bg-paper px-2 py-1 shadow-soft">
        <button
          type="button"
          aria-label="Cancel recording"
          onClick={cancelRecording}
          disabled={busy}
          className="rounded-full p-1 text-ink-muted hover:bg-bubble hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sage disabled:opacity-50"
        >
          <Trash size={16} weight="bold" />
        </button>
        <canvas
          ref={canvasRef}
          className="h-6 min-w-0 flex-1"
          aria-hidden="true"
        />
        {keepListening && (
          <span
            data-testid="mic-keep-listening"
            title="Keeps listening after each send. Tap Stop to end."
            className="inline-flex shrink-0 items-center gap-1 rounded-pill bg-sage-soft px-1.5 py-0.5 text-[10px] font-medium text-sage-deep"
          >
            <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-sage-deep" aria-hidden="true" />
            Listening
          </span>
        )}
        <span className="min-w-[2.5rem] text-center font-mono text-xs tabular-nums text-ink-soft">
          {busy ? 'STT…' : fmt(rec.elapsed)}
        </span>
        <button
          type="button"
          aria-label={busy ? 'Transcribing' : 'Stop and transcribe'}
          onClick={handleStop}
          disabled={busy}
          className="inline-flex items-center justify-center rounded-full bg-sage p-1.5 text-paper hover:bg-sage-deep focus:outline-none focus-visible:ring-2 focus-visible:ring-sage-deep disabled:opacity-70"
        >
          {busy ? (
            <CircleNotch size={16} weight="bold" className="animate-spin" />
          ) : (
            <Stop size={16} weight="fill" />
          )}
        </button>
      </div>
    )
  }

  // --- Idle / error ---
  return (
    <div className="flex flex-col items-center">
      <button
        type="button"
        aria-label={keepListening && !errored ? 'Listening (keeps going after each send)' : label}
        title={errored && errorText ? errorText : label}
        onClick={() => void startRecording()}
        disabled={disabled}
        data-keep-listening={keepListening && !errored ? '' : undefined}
        className={clsx(
          'rounded-pill',
          keepListening && !errored && 'animate-pulse bg-sage-soft text-sage-deep',
          compact ? 'p-1' : 'p-1.5',
          'focus:outline-none focus-visible:ring-2 focus-visible:ring-sage disabled:opacity-60',
          errored
            ? 'text-danger hover:bg-danger/10'
            : keepListening ? '' : 'text-ink-muted hover:bg-sage-soft hover:text-ink-soft',
        )}
      >
        {errored ? (
          <MicrophoneSlash size={compact ? 16 : 18} weight="duotone" />
        ) : (
          <Microphone size={compact ? 16 : 18} weight="duotone" />
        )}
      </button>
      {!compact && errored && rec.error && (
        <span className="mt-0.5 max-w-[8rem] truncate text-[10px] leading-tight text-danger" title={rec.error}>
          {rec.error}
        </span>
      )}
    </div>
  )
})
