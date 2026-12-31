import { useCallback, useEffect, useRef, useState } from 'react'

/**
 * MediaRecorder-based voice capture with a live level meter, for the composer's
 * mic button. Records a short clip (auto-stops at a 120s cap) and hands back a
 * Blob + its negotiated mime type for the caller to transcribe.
 *
 * iOS Safari caveats handled here:
 *   - getUserMedia + AudioContext.resume() run INSIDE the user gesture (the
 *     start() call), or Safari refuses mic access / leaves the context suspended.
 *   - mime negotiation falls back to audio/mp4 (Safari can't do webm/opus).
 *   - every path (stop / cancel / unmount) tears down the mic tracks + rAF loop
 *     + AudioContext so the red "recording" indicator never lingers.
 */

export type RecorderState = 'idle' | 'recording' | 'transcribing' | 'error'

export type UseAudioRecorder = {
  state: RecorderState
  /** Seconds elapsed in the current recording. */
  elapsed: number
  /** Live RMS meter samples (0..1), most-recent last. Drives a waveform. */
  levels: number[]
  error: string | null
  /** Begin recording. MUST be called from within a user gesture (iOS).
   *  Resolves false when the mic couldn't be opened. */
  start: () => Promise<boolean>
  /** Stop and return the recorded clip. Moves state → 'transcribing' so the
   *  caller can await the STT round-trip; caller resets via setTranscribing(false). */
  stop: () => Promise<{ blob: Blob; mime: string } | null>
  /** Abort without producing a clip (discards audio). */
  cancel: () => void
  /** Let the consumer flip in/out of the 'transcribing' state around the STT call. */
  setTranscribing: (on: boolean) => void
  /** Surface an error (e.g. a failed transcription) into the hook's state. */
  setError: (msg: string | null) => void
}

const MAX_SECONDS = 300
const METER_SAMPLES = 48 // how many RMS points we keep for the waveform
// Periodic dataavailable: audio survives a mid-take kill, and each chunk also
// feeds the live transcript (lib/liveTranscript) — 250ms keeps words landing
// in the composer about as fast as Deepgram can produce them.
const CHUNK_MS = 250

export type AudioRecorderOptions = {
  /** Every MediaRecorder chunk, as it is produced (the live transcript). */
  onChunk?: (chunk: Blob) => void
  /** The take ended WITHOUT a stop() call (mic revoked, OS killed it, the
   *  length cap). Gets the clip so far, so the caller can finish it the same
   *  way a tap on Stop would — before this, that clip was simply dropped. */
  onAutoStop?: (clip: { blob: Blob; mime: string } | null) => void
}

/** Shared with hands-free capture: Safari can't do webm/opus, so the
 *  negotiation order matters and should exist once. */
export function pickRecorderMime(): string {
  const candidates = [
    'audio/webm;codecs=opus',
    'audio/webm',
    'audio/mp4',
    'audio/aac',
  ]
  if (typeof MediaRecorder !== 'undefined' && MediaRecorder.isTypeSupported) {
    for (const c of candidates) {
      if (MediaRecorder.isTypeSupported(c)) return c
    }
  }
  return '' // let the browser choose its default
}

export function useAudioRecorder(opts: AudioRecorderOptions = {}): UseAudioRecorder {
  const optsRef = useRef(opts)
  useEffect(() => { optsRef.current = opts })
  const [state, setState] = useState<RecorderState>('idle')
  const [elapsed, setElapsed] = useState(0)
  const [levels, setLevels] = useState<number[]>([])
  const [error, setError] = useState<string | null>(null)

  const recorderRef = useRef<MediaRecorder | null>(null)
  const streamRef = useRef<MediaStream | null>(null)
  const chunksRef = useRef<Blob[]>([])
  const mimeRef = useRef<string>('audio/webm')
  const audioCtxRef = useRef<AudioContext | null>(null)
  const analyserRef = useRef<AnalyserNode | null>(null)
  const rafRef = useRef<number | null>(null)
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null)
  // One reusable byte buffer for the analyser — no per-frame allocation.
  // Typed over a concrete ArrayBuffer so getByteTimeDomainData accepts it under
  // the DOM lib's ArrayBufferView<ArrayBuffer> constraint.
  const freqBufRef = useRef<Uint8Array<ArrayBuffer> | null>(null)
  const levelsRef = useRef<number[]>([])
  // stop() returns the finalized blob via this resolver (set on stop, fired by
  // the recorder's onstop).
  const stopResolveRef = useRef<((v: { blob: Blob; mime: string } | null) => void) | null>(null)
  // Screen wake lock while recording — the screen going to sleep is what was
  // killing the owner's long voice notes (iOS suspends the page on lock).
  const wakeLockRef = useRef<{ release: () => Promise<void> } | null>(null)
  const visHandlerRef = useRef<(() => void) | null>(null)

  const acquireWakeLock = useCallback(async () => {
    try {
      const wl = (navigator as unknown as {
        wakeLock?: { request: (t: 'screen') => Promise<{ release: () => Promise<void> }> }
      }).wakeLock
      if (wl) wakeLockRef.current = await wl.request('screen')
    } catch {
      // Best-effort (denied in low battery / unsupported) — recording still works.
    }
  }, [])

  // Full teardown of every live resource. Idempotent — safe to call twice.
  const teardown = useCallback(() => {
    if (rafRef.current != null) {
      cancelAnimationFrame(rafRef.current)
      rafRef.current = null
    }
    if (timerRef.current != null) {
      clearInterval(timerRef.current)
      timerRef.current = null
    }
    const stream = streamRef.current
    if (stream) {
      stream.getTracks().forEach(t => t.stop())
      streamRef.current = null
    }
    const ctx = audioCtxRef.current
    if (ctx) {
      // close() rejects if already closed — swallow.
      ctx.close().catch(() => {})
      audioCtxRef.current = null
    }
    analyserRef.current = null
    freqBufRef.current = null
    recorderRef.current = null
    if (wakeLockRef.current) {
      wakeLockRef.current.release().catch(() => {})
      wakeLockRef.current = null
    }
    if (visHandlerRef.current) {
      document.removeEventListener('visibilitychange', visHandlerRef.current)
      visHandlerRef.current = null
    }
  }, [])

  const start = useCallback(async () => {
    setError(null)
    setElapsed(0)
    setLevels([])
    levelsRef.current = []
    chunksRef.current = []
    let stream: MediaStream
    try {
      // getUserMedia INSIDE the gesture (iOS requirement).
      stream = await navigator.mediaDevices.getUserMedia({ audio: true })
      try { localStorage.setItem('neo-mic-granted', '1') } catch { /* private mode */ }
    } catch (err) {
      const name = err instanceof DOMException ? err.name : ''
      const msg =
        name === 'NotAllowedError'
          ? 'Microphone access was blocked.'
          : name === 'NotFoundError'
            ? 'No microphone was found.'
            : 'Could not start recording.'
      setError(msg)
      setState('error')
      return false
    }
    streamRef.current = stream

    const mime = pickRecorderMime()
    mimeRef.current = mime || 'audio/webm'
    let recorder: MediaRecorder
    try {
      recorder = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream)
    } catch {
      recorder = new MediaRecorder(stream)
    }
    recorderRef.current = recorder
    recorder.ondataavailable = e => {
      if (e.data && e.data.size > 0) {
        chunksRef.current.push(e.data)
        try { optsRef.current.onChunk?.(e.data) } catch { /* live is best-effort */ }
      }
    }
    recorder.onstop = () => {
      const type = mimeRef.current || 'audio/webm'
      const blob = new Blob(chunksRef.current, { type })
      const resolve = stopResolveRef.current
      stopResolveRef.current = null
      teardown()
      if (resolve) resolve(blob.size > 0 ? { blob, mime: type } : null)
    }

    // --- live level meter (iOS: resume the context inside the gesture) ---
    try {
      const Ctx: typeof AudioContext =
        window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext
      const ctx = new Ctx()
      audioCtxRef.current = ctx
      await ctx.resume()
      const src = ctx.createMediaStreamSource(stream)
      const analyser = ctx.createAnalyser()
      analyser.fftSize = 256
      src.connect(analyser)
      analyserRef.current = analyser
      freqBufRef.current = new Uint8Array(new ArrayBuffer(analyser.frequencyBinCount))

      const tick = () => {
        const a = analyserRef.current
        const buf = freqBufRef.current
        if (a && buf) {
          a.getByteTimeDomainData(buf)
          // RMS around the 128 midpoint → 0..1.
          let sum = 0
          for (let i = 0; i < buf.length; i++) {
            const v = (buf[i] - 128) / 128
            sum += v * v
          }
          const rms = Math.sqrt(sum / buf.length)
          const next = levelsRef.current.concat(Math.min(1, rms))
          if (next.length > METER_SAMPLES) next.shift()
          levelsRef.current = next
          setLevels(next)
        }
        rafRef.current = requestAnimationFrame(tick)
      }
      rafRef.current = requestAnimationFrame(tick)
    } catch {
      // Meter is best-effort — recording still works without it.
    }

    // Timeslice: flush a chunk every second, so if the platform kills the take
    // mid-way (screen lock, app switch) everything recorded up to that moment
    // is already in chunksRef — the note survives instead of vanishing.
    recorder.start(CHUNK_MS)
    setState('recording')
    // Keep the screen awake for the duration — the screen sleeping is what
    // suspends the page (and the mic) on iOS.
    void acquireWakeLock()
    // If the page is hidden anyway (user switches apps / locks despite the
    // lock), recover on return: re-acquire the wake lock (it auto-releases on
    // hide) and resume a paused recorder. If the OS killed the mic track
    // outright, finalize what we captured rather than discarding it.
    const onVis = () => {
      if (document.visibilityState !== 'visible') return
      void acquireWakeLock()
      const rec = recorderRef.current
      if (rec && rec.state === 'paused') {
        try { rec.resume() } catch { /* fall through to track check */ }
      }
      const track = streamRef.current?.getAudioTracks()[0]
      if (track && track.readyState === 'ended') autoStop()
    }
    visHandlerRef.current = onVis
    document.addEventListener('visibilitychange', onVis)
    // Mic revoked while hidden (iOS ends the track) → salvage the take.
    const track0 = stream.getAudioTracks()[0]
    if (track0) track0.onended = () => autoStop()
    const startedAt = Date.now()
    timerRef.current = setInterval(() => {
      const secs = Math.floor((Date.now() - startedAt) / 1000)
      setElapsed(secs)
      if (secs >= MAX_SECONDS) {
        // Auto-stop at the cap; onstop finalizes the blob for onAutoStop.
        autoStop()
      }
    }, 250)
    return true
  }, [teardown, acquireWakeLock])

  // Shared stop core so both the user stop() and the auto-cap can trigger it.
  const stopInternal = useCallback((): Promise<{ blob: Blob; mime: string } | null> => {
    const recorder = recorderRef.current
    if (!recorder || recorder.state === 'inactive') {
      teardown()
      return Promise.resolve(null)
    }
    setState('transcribing')
    return new Promise(resolve => {
      stopResolveRef.current = resolve
      try {
        recorder.stop()
      } catch {
        stopResolveRef.current = null
        teardown()
        resolve(null)
        return
      }
      // Free the mic NOW, not when onstop fires: stop() has already queued
      // the final chunk, so the clip is complete. Waiting left this capture
      // open while hands-free opened its own, and iOS handed hands-free a deaf
      // mic: "Could not transcribe that" on the first sentence after
      // record -> hands-free. Also drops the red recording
      // indicator a beat sooner.
      streamRef.current?.getTracks().forEach(t => t.stop())
    })
  }, [teardown])

  const stop = useCallback(() => stopInternal(), [stopInternal])

  // Stops nobody asked for: hand the clip to the owner instead of leaving it
  // in a promise nobody awaits (which also left the UI stuck on "STT…").
  function autoStop() {
    if (recorderRef.current?.state !== 'recording' && recorderRef.current?.state !== 'paused') return
    void stopInternal().then(clip => optsRef.current.onAutoStop?.(clip))
  }

  const cancel = useCallback(() => {
    const recorder = recorderRef.current
    stopResolveRef.current = null
    if (recorder && recorder.state !== 'inactive') {
      try {
        recorder.onstop = null as unknown as MediaRecorder['onstop']
        recorder.stop()
      } catch {
        /* ignore */
      }
    }
    teardown()
    chunksRef.current = []
    setState('idle')
    setElapsed(0)
    setLevels([])
    levelsRef.current = []
    setError(null)
  }, [teardown])

  const setTranscribing = useCallback((on: boolean) => {
    setState(on ? 'transcribing' : 'idle')
  }, [])

  // Tear everything down if the component unmounts mid-recording.
  useEffect(() => () => teardown(), [teardown])

  return { state, elapsed, levels, error, start, stop, cancel, setTranscribing, setError }
}
