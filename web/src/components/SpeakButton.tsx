import { useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { SpeakerHigh, Stop, CircleNotch } from '@phosphor-icons/react'
import { ApiError, ttsAudioUrl } from '../lib/api'
import { useHandsFree } from '../lib/handsFree'

/**
 * Play button on a Neo reply: fetches a same-origin URL for the spoken
 * message via /api/tts and plays it (the same ElevenLabs voice as the phone
 * agent).
 *
 * WHY URLs and not blobs: the app's CSP is `default-src 'self'` with no
 * media-src, so an <audio> element may only load SAME-ORIGIN sources. A
 * blob: (or data:) src is refused by the browser — on iOS the fetch returned
 * 200 and playback silently rejected with NotSupportedError.
 * Same-origin GETs are inside the policy, and a media element (unlike Web
 * Audio) also keeps playing with the iPhone mute switch on.
 *
 * HANDS-FREE: inside a thread (a HandsFreeProvider, and given the message's
 * `messageId`) this button is not a one-off player at all — the tap arms
 * hands-free mode starting at this message, and the icon becomes that
 * session's transport: Stop on the message being read right now, muted on the
 * others. Tapping the active one leaves the mode. Everywhere else (and with no
 * id to anchor on) it keeps the plain play/stop behaviour below.
 *
 * One voice at a time: a module-level "current player" is stopped whenever a
 * new one starts, so two messages never talk over each other. The fetched
 * URL is kept per-component so replaying the same message never re-bills TTS
 * (the GET is browser-cached; if the server-side stash expired AND the cache
 * evicted it, the error path clears the URL so the next tap re-fetches).
 */

let currentStop: (() => void) | null = null

// One silent 16-bit PCM sample (~46 bytes), shipped as a real same-origin
// file — a data: URI would itself be CSP-blocked. iOS Safari only lets audio
// START inside a user gesture, and the real speech URL arrives after an
// awaited network fetch — outside the gesture — so play() would reject with
// NotAllowedError. Playing this inaudible clip on the element SYNCHRONOUSLY
// during the tap claims the gesture; a media element that has played within
// a gesture may be replayed programmatically with the fetched speech.
const SILENT_SRC = `${import.meta.env.BASE_URL}silent.wav`

type SpeakState = 'idle' | 'loading' | 'playing' | 'error'

export function SpeakButton({
  text,
  className,
  messageId,
}: {
  text: string
  className?: string
  /** data-mid of the message this button belongs to. With it (and a provider)
   *  the button drives hands-free mode instead of playing once. */
  messageId?: string
}) {
  const hf = useHandsFree()
  const [state, setState] = useState<SpeakState>('idle')
  const [why, setWhy] = useState('')
  const audioRef = useRef<HTMLAudioElement | null>(null)
  const urlRef = useRef<string | null>(null)
  // Guards a stale fetch: bumped on every stop so a response that lands after
  // the user cancelled doesn't start playing.
  const genRef = useRef(0)

  useEffect(
    () => () => {
      // Unmount: stop playback.
      genRef.current++
      if (audioRef.current) {
        audioRef.current.pause()
        if (currentStop === stopRef.current) currentStop = null
      }
    },
    [],
  )

  const stop = () => {
    genRef.current++
    audioRef.current?.pause()
    if (audioRef.current) audioRef.current.currentTime = 0
    if (currentStop === stopRef.current) currentStop = null
    setState('idle')
  }
  // Stable identity for the module-level currentStop bookkeeping.
  const stopRef = useRef(stop)
  stopRef.current = stop

  const play = async () => {
    // Take over from whatever else is talking.
    currentStop?.()
    currentStop = () => stopRef.current()
    const gen = ++genRef.current
    try {
      // Create + unlock the element synchronously, INSIDE the tap (see
      // SILENT_SRC above) — everything after the fetch runs outside the
      // gesture and would otherwise be blocked on iOS.
      if (!audioRef.current) audioRef.current = new Audio(SILENT_SRC)
      const el = audioRef.current
      if (!urlRef.current) {
        // Still the silent clip here (first tap, or a retry after a failed
        // fetch) — playing it now, before any await, claims THIS tap's gesture.
        el.play().catch(() => {})
        setState('loading')
        const url = await ttsAudioUrl(text)
        if (gen !== genRef.current) return // cancelled while fetching
        urlRef.current = url
        el.src = url
        el.onended = () => {
          if (currentStop === stopRef.current) currentStop = null
          setState('idle')
        }
      }
      el.currentTime = 0
      await el.play()
      if (gen !== genRef.current) return
      setState('playing')
    } catch (e) {
      if (gen !== genRef.current) return
      setWhy(e instanceof ApiError && e.code === 'ai_permission' ? e.message : '')
      // A replay can outlive the server stash + browser cache: drop the URL
      // so the retry tap fetches fresh audio instead of failing forever.
      urlRef.current = null
      setState('error')
      if (currentStop === stopRef.current) currentStop = null
    }
  }

  if (hf && messageId) {
    const isCurrent = hf.currentId === messageId
    const starting = isCurrent && hf.state === 'starting'
    return (
      <button
        type="button"
        aria-label={isCurrent ? 'Stop hands-free mode' : 'Read aloud, hands-free'}
        title={
          isCurrent
            ? 'Reading — tap to stop hands-free'
            : hf.active
              ? 'Jump hands-free to this message'
              : 'Read aloud and listen (hands-free)'
        }
        onClick={() => (isCurrent ? hf.stop() : hf.start(messageId))}
        className={clsx(
          'inline-flex items-center justify-center rounded-full p-1 focus:outline-none focus-visible:ring-2 focus-visible:ring-sage',
          isCurrent
            ? 'bg-sage text-paper hover:bg-sage-deep'
            : hf.active
              ? 'text-sage-deep hover:bg-sage-soft'
              : 'text-ink-muted hover:bg-sage-soft hover:text-ink-soft',
          className,
        )}
      >
        {starting ? (
          <CircleNotch size={14} weight="bold" className="animate-spin" />
        ) : isCurrent ? (
          <Stop size={14} weight="fill" />
        ) : (
          <SpeakerHigh size={14} weight="duotone" />
        )}
      </button>
    )
  }

  const busy = state === 'loading'
  const playing = state === 'playing'
  return (
    <button
      type="button"
      aria-label={playing ? 'Stop reading aloud' : 'Read aloud'}
      title={state === 'error' ? why || 'Playback failed — tap to retry' : playing ? 'Stop' : 'Read aloud'}
      onClick={() => (playing || busy ? stop() : void play())}
      className={clsx(
        'inline-flex items-center justify-center rounded-full p-1 focus:outline-none focus-visible:ring-2 focus-visible:ring-sage',
        playing
          ? 'text-sage-deep hover:bg-sage-soft'
          : state === 'error'
            ? 'text-danger hover:bg-danger/10'
            : 'text-ink-muted hover:bg-sage-soft hover:text-ink-soft',
        className,
      )}
    >
      {busy ? (
        <CircleNotch size={14} weight="bold" className="animate-spin" />
      ) : playing ? (
        <Stop size={14} weight="fill" />
      ) : (
        <SpeakerHigh size={14} weight="duotone" />
      )}
    </button>
  )
}
