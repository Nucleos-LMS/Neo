import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { countdownArmed, nextCountdown, getAutoSendCountdown, setAutoSendCountdown } from '../lib/autoSendCountdown'
import { ApiError, ttsSpeech, ttsSpeechFirst, transcribeAudio, type TtsSpeech } from '../lib/api'
import { speechSegments, settleTimes, type ClipTiming } from '../lib/speechSegments'
import { pickRecorderMime } from '../hooks/useAudioRecorder'
import type { Speakable } from '../lib/speakable'
import { parseUtterance, type Utterance } from '../lib/voiceCommands'
import { HandsFreeContext, type HandsFree, type HandsFreeState } from '../lib/handsFree'
import { takeAudioGesture, parkAudioGesture } from '../lib/audioUnlock'
import { playSentChime, primeSentChime } from '../lib/sentChime'
import { carryPending, stashMic, takeCarriedMic } from '../lib/voiceCarry'
import { holdLease } from '../lib/handsFreeLease'
import { voiceStateChanged, voiceUserSpeech } from '../lib/voiceHooks'
import { pickNextRead } from '../lib/readQueue'
import { claimMic, releaseMicOwner, micOwner } from '../lib/micOwner'
import { handsFreeAudio } from '../native/NeoAudioSession'
import type { MicStatus } from '../lib/micState'
import {
  MicSupervisor, toMicStatus, analyserAllZero, CHECK_EVERY_MS, type HealAction,
} from '../lib/micSupervisor'
import { setMicLevel, resetMicLevel } from '../lib/micLevel'
import { PreRoll, type PreRollSeg, type RecLike } from '../lib/preroll'
import { bargeWasNoise, mayAnswerNow, QUIET_BEFORE_SPEAKING_MS } from '../lib/floor'
import { newBargeGate, stepBargeGate } from '../lib/bargeGate'
import { voiceRec, ttsKeyOf } from '../lib/voiceRecorder'
import { newAmbient, silenceRms, speechRms, stepAmbient } from '../lib/ambient'
import { isEchoOrNoise } from '../lib/bargeEcho'
import { retryTransient } from '../lib/transient'
import { unlockSrc } from '../lib/unlockSrc'
import {
  assessPlay, endedEarly, hbPayload, healAction, isStaleEvent, newPlayWatch, resetAudioElement,
  HB_EVERY_MS, WATCH_TICK_MS, type AudioFault, type PlayWatch,
} from '../lib/audioHealth'
import { openLiveTranscript, liveAll, liveDegraded, joinText, type LiveSession } from '../lib/liveTranscript'
import {
  parseCardCommand, parseConfirm, resolveCard, speakList, confirmPrompt,
  type VoiceCard, type CardCommand,
} from '../lib/voiceCards'
import { createCardVoice, routeToCard, withCardTail } from '../lib/cardVoice'
import { fastLaneStep, type FastLaneOutcome } from '../lib/fastLane'
import { ackTexts, failureText, CANCELLED_ACK } from '../lib/voiceAck'
import {
  resumeOffset, nextParagraph, prevParagraph, isFastKind, blockForParagraph,
  FAST_COMMAND_SILENCE_MS, RESUME_OFFER, type ReadCursor,
} from '../lib/readCursor'
import {
  tokenizeWords, speakableText, wordTimesFromAlignment, wordAt, resumeWordIndex,
  type SpokenWord,
} from '../lib/wordCursor'
import { mapParagraph, rangeFor, paintWord, keepInView, rowBlocks, type WordMap } from '../lib/wordHighlight'
import { isWaitAck, waitAckStep, waitAckText, WAIT_ACK_PREFIX } from '../lib/waitAck'

/**
 * HANDS-FREE MODE — a thread as a two-way audio channel.
 *
 * The play button on a Neo reply no longer plays one message and stops. It
 * arms a session: Neo reads that message aloud, keeps reading whatever it
 * wrote below it, and listens between (and during) those readings, so you can
 * answer out loud and say "send" instead of reaching for the keyboard. It
 * stays armed until you stop it.
 *
 * The loop:
 *   speaking   reads an item; the mic is OPEN but not transcribing — a plain
 *              energy gate only watches for you starting to talk (barge-in).
 *   listening  you have the floor: capture runs, and ~1.1s of silence ends the
 *              utterance and transcribes it.
 *   (each utterance appends to a buffer; an utterance ENDING in "send" sends
 *    the buffer, which is the whole point — no Enter key.)
 *   waiting    sent; Neo is working. The mic stays armed so you can add more.
 *   → the reply arrives, gets read, and we are back at the top.
 *
 * WHY A PLAIN ENERGY GATE and not continuous speech recognition: the two
 * browser options are the Web Speech API (Chrome ships your audio to Google,
 * absent in Firefox) or streaming every second of room noise to our STT. An
 * RMS gate on an AnalyserNode costs nothing, runs locally, and is all the
 * "simple interruptive" detection barge-in actually needs — we only start
 * transcribing once you have actually started talking.
 *
 * WHY ONE LONG-LIVED MIC STREAM + ONE AUDIO ELEMENT: iOS only lets audio
 * start, and getUserMedia resolve, inside a user gesture. The tap that enters
 * the mode is the only gesture we get, so it unlocks a single <audio> we then
 * reuse for every message, and opens one MediaStream we keep for the session
 * (per-utterance MediaRecorders ride on top of it).
 */

// Same trick as SpeakButton: a real same-origin silent clip, played inside the
// tap, claims the gesture for an element whose real src arrives after a fetch.
const SILENT_SRC = `${import.meta.env.BASE_URL}silent.wav`
// The audible "sent" receipt (a two-note earcon) lives in
// lib/sentChime: its own playback path, never the TTS element below.

// --- voice-activity thresholds (RMS 0..1 off the analyser) ---
// Barge-in is an ADAPTIVE gate (lib/bargeGate): it learns the echo residue
// the mic hears while Neo talks and trips when you rise clearly above it.
// Speech / silence are measured against the room (lib/ambient), not fixed.
/** How long after a barge its capture still counts as "maybe Neo's own echo". */
const BARGE_ECHO_WINDOW_MS = 20_000
const END_SILENCE_MS = 1100
const MAX_UTTERANCE_MS = 45_000
// A buffered message (something said, not yet sent) that sits through this
// much dead silence sends itself — saying "send" is still the fast path, but
// nobody should have to remember to say it.
// 3s: 5s felt like the app had stalled.
const AUTO_SEND_SILENCE_MS = 3_000
// A spoken "Send X? Say yes" waits this long for the yes, then lapses.
const CARD_CONFIRM_MS = 60_000
// A card-action ack still waiting for the floor after this long is dropped.
const ACK_STALE_MS = 120_000
// No speech for this long: recycle the recorder so an idle mode doesn't grow
// one unbounded clip in memory.
const IDLE_RECYCLE_MS = 20_000
/** How long a bare "yes" still answers "pick up where I left off?". */
const RESUME_ANSWER_MS = 30_000
/** How long "Want me to read the last message?" waits for a yes/no. */
const READ_LAST_ANSWER_MS = 45_000

/** Event handlers set through a plain function: the recorder may be one the
 *  pre-roll started (lib/preroll), and React's compiler treats a ref-held
 *  object as immutable inside a hook body. */
function wireRecorder(rec: MediaRecorder, onData: (e: BlobEvent) => void, onStop: () => void) {
  rec.ondataavailable = onData
  rec.onstop = onStop
}

type AckQueue = { text: string; at: number }[]
/** Queue a card-action ack until the floor is free (readNextIfFree). */
function pushAck(q: AckQueue, text: string) {
  q.push({ text, at: Date.now() })
}
/** The next queued ack still worth saying ("Sent." minutes late is noise —
 *  the card already shows it), or null. */
function popAck(q: AckQueue): string | null {
  while (q.length && Date.now() - q[0].at > ACK_STALE_MS) q.shift()
  return q.shift()?.text ?? null
}
function nextId(r: { current: number }): number {
  r.current += 1
  return r.current
}

function newRecorder(stream: MediaStream): RecLike {
  const mime = pickRecorderMime()
  return (mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream)) as unknown as RecLike
}

type ParkedCursor = {
  item: Speakable
  segs: string[]
  para: number
  offsetSec: number
  auto: boolean
  offer: boolean
  /** A real message cut it off: read on from here once that message is out
   *  (lib/readQueue pickNextRead) — before anything newer. */
  afterSend?: boolean
  /** Date.now() when it was parked. */
  parkedAt?: number
  /** The WORD reading resumes from (lib/wordCursor resumeWordIndex), as an
   *  index into `words` — the spoken words of paragraph `para`. Absent when
   *  the paragraph's word timing wasn't known (resume then uses offsetSec's
   *  plain back-off). */
  word?: number
  words?: SpokenWord[]
}

/** Paragraph `para`'s words and when each starts in its audio. `times` is
 *  null until known: ElevenLabs' alignment gives it up front; otherwise it is
 *  estimated once the clip's duration is (lib/wordCursor) — or, for a
 *  STREAMED clip whose duration isn't known while it arrives, guessed from
 *  the text until it is (lib/speechSegments settleTimes). */
type SegTiming = ClipTiming
function segTiming(seg: string, tts: TtsSpeech | undefined): SegTiming {
  const speech = tts?.speech || speakableText(seg)
  const words = tokenizeWords(speech)
  const times = wordTimesFromAlignment(speech, words, tts?.alignment ?? null)
  return { words, times, aligned: !!times, streamed: !!tts?.streamed, speech }
}

/** navigator.audioSession (Safari 17+) names the route the page asked for —
 *  logged with every route event so a silent read can be matched to it. */
/** Native audio-session events go on the same voice timeline as audio_route. */
const nativeAudioLog = (ev: string, data: Record<string, unknown>) => voiceRec.event(ev, data)

/** Is this code running inside a user gesture? (navigator.userActivation,
 *  Safari 16.4+). Unknown counts as yes: every start that is not a carried
 *  jump or a mount auto-start comes from a tap, and a browser too old to say
 *  is also too old for the route bug this guards. */
export function inUserGesture(): boolean {
  try {
    const ua = (navigator as unknown as { userActivation?: { isActive?: boolean } }).userActivation
    return ua?.isActive ?? true
  } catch {
    return true
  }
}

function audioSessionType(): string | null {
  try {
    return (navigator as unknown as { audioSession?: { type?: string } }).audioSession?.type ?? null
  } catch {
    return null
  }
}

export function HandsFreeProvider({
  items,
  onSend,
  onSessionStart,
  onSessionEnd,
  onReplyHeard,
  cards,
  onCardAction,
  onVoiceCommand,
  onNavAnswer,
  onVoiceIntent,
  taskNumber,
  children,
}: {
  /** Everything readable in the thread, in order (see lib/speakable). */
  items: Speakable[]
  /** Send a composed turn. `meta.asrMs` is how long transcription took — the
   *  call transport logs it; a plain thread ignores it. */
  onSend: (text: string, meta?: { asrMs?: number }) => Promise<void> | void
  /** The session is opening. A transport uses this to START A CALL (one call
   *  per hands-free session), so the lifecycle lives where the audio does
   *  rather than being guessed from the outside. */
  onSessionStart?: () => void
  /** The session is over, with why. The counterpart hangup. */
  onSessionEnd?: (reason: 'user' | 'unmount') => void
  /** Neo's reply actually started PLAYING, `ms` after the turn was sent.
   *  This is the latency a caller experiences — mouth-stops to Neo-speaks —
   *  which no server-side clock can see. */
  onReplyHeard?: (ms: number) => void
  /** The thread's open cards (lib/voiceCards), for acting on them by voice. */
  cards?: VoiceCard[]
  /** Press a card's button — the SAME call its Send / Approve & ship makes.
   *  Only ever invoked after the owner said "yes" to a spoken confirm. */
  onCardAction?: (draftId: string) => Promise<void>
  /** First look at a whole utterance (thread switching, cross-thread lists —
   *  components/VoiceThreadBridge). True = it was a command and is handled;
   *  `say` speaks a line through the usual floor/barge path. */
  onVoiceCommand?: (text: string, ctx: { say: (text: string) => void; buffer: string }) => boolean
  /** The answer to a spoken "Jump there?" (hooks/useVoiceThreads). Looked at
   *  BEFORE every other pending question, so its "yes" can't be taken by one.
   *  True = it was the answer and is handled. */
  onNavAnswer?: (text: string, ctx: { say: (text: string) => void; buffer: string }) => boolean
  /** The navigation FAST LANE (hooks/useVoiceThreads onVoiceIntent): asked
   *  about an utterance nothing local took, while the words are HELD back
   *  from the buffer and auto-send. `handled: true` = it was a jump, and the
   *  words must never reach the brain. */
  onVoiceIntent?: (
    text: string, ctx: { say: (text: string) => void; buffer: string },
  ) => Promise<FastLaneOutcome>
  /** The thread this session lives in. Lets the unmount hand-off tell "I am
   *  the thread being LEFT" from "I am the thread just arrived in"
   *  (lib/voiceCarry carryPending). */
  taskNumber?: number
  children: React.ReactNode
}) {
  const [state, setState] = useState<HandsFreeState>('off')
  // VOICE MEDIA HOOKS (lib/voiceHooks): every committed state
  // change, whichever setter made it, tells subscribed apps when Neo starts
  // and stops speaking. Synchronous + fire-and-forget: never delays speech;
  // inert unless the person turned the setting on.
  const hookPrevRef = useRef<HandsFreeState>('off')
  useEffect(() => {
    const prev = hookPrevRef.current
    hookPrevRef.current = state
    if (prev !== state) voiceStateChanged(prev, state)
  }, [state])
  const [currentId, setCurrentId] = useState<string | null>(null)
  const [buffer, setBuffer] = useState('')
  const [mic, setMic] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // Live transcript of what is being said but not yet in the buffer.
  const [interim, setInterim] = useState('')
  const [handoff, setHandoff] = useState<{ text: string; seq: number } | null>(null)
  const [micStatus, setMicStatus] = useState<MicStatus | null>(null)
  // The opt-in SESSION RECORDER (lib/voiceRecorder): true while this session
  // is being recorded for debugging — shown as a dot in the status line.
  const [recording, setRecording] = useState(voiceRec.recording)
  useEffect(() => voiceRec.subscribe(() => setRecording(voiceRec.recording)), [])
  // Warm the opt-in answer so begin() starts recording inside the tap.
  useEffect(() => { void voiceRec.enabled() }, [])
  // The composer's "Hearing you… / Processing…" hint (lib/processingHint):
  // mirrors of sawSpeechRef and pendingUttRef, which the engine reads
  // without re-rendering.
  const [hearing, setHearing] = useState(false)
  const [pending, setPending] = useState(0)

  // --- refs the engine runs on (no re-render churn in the engine loop) ---
  const audioRef = useRef<HTMLAudioElement | null>(null)
  const urlCacheRef = useRef<Map<string, TtsSpeech>>(new Map())
  // Last time the person scrolled (wheel / touch / keys): the word cursor's
  // auto-scroll stands down for a few seconds after (lib/wordCursor).
  const lastUserScrollAtRef = useRef(-Infinity)
  const streamRef = useRef<MediaStream | null>(null)
  const ctxRef = useRef<AudioContext | null>(null)
  const analyserRef = useRef<AnalyserNode | null>(null)
  const pcmRef = useRef<Uint8Array<ArrayBuffer> | null>(null)
  const loopTimerRef = useRef<number | null>(null)
  const recRef = useRef<MediaRecorder | null>(null)
  const chunksRef = useRef<Blob[]>([])
  const stopResolveRef = useRef<((b: Blob | null) => void) | null>(null)
  const mimeRef = useRef('audio/webm')
  // LIVE TRANSCRIPT: one streaming session per recorder, so each
  // gets its own container header. `liveRef` is the current capture's;
  // `inflightRef` holds finished utterances whose text hasn't reached the
  // buffer yet, so their words stay on screen through the hand-over instead
  // of blinking out and back.
  const liveRef = useRef<LiveSession | null>(null)
  const liveByRecRef = useRef<WeakMap<MediaRecorder, LiveSession>>(new WeakMap())
  const inflightRef = useRef<LiveSession[]>([])
  // The buffer holds hand-typed text: never auto-send it on silence.
  const typedRef = useRef(false)

  const modeRef = useRef<'idle' | 'barge' | 'utterance'>('idle')
  const bargeGateRef = useRef(newBargeGate())
  // The room's background level, learned while Neo is quiet (lib/ambient).
  const ambientRef = useRef(newAmbient())
  // What Neo was reading when the gate last tripped: the capture that follows
  // is checked against it, so Neo's own voice off the speaker (or noise the
  // transcriber turned into "thank you") resumes the reply instead of being
  // taken as a new message (lib/bargeEcho).
  const bargeCtxRef = useRef<{ reading: string; at: number } | null>(null)
  // Last time the mic heard a voice (performance.now()). A reply waits for
  // QUIET_BEFORE_SPEAKING_MS of quiet after this before it may start.
  const lastVoiceAtRef = useRef(-Infinity)
  // Bumped on every speak AND every barge: a TTS fetch or play() that lands
  // after you've interrupted must not start talking anyway.
  const speakSeqRef = useRef(0)
  const silentMsRef = useRef(0)
  const sawSpeechRef = useRef(false)
  const captureMsRef = useRef(0)

  // Same publish-after-render discipline as handlersRef.
  const frameRef = useRef<(dt: number) => void>(() => {})

  // The live `state`, readable from async continuations that closed over an
  // older render.
  const stateRef = useRef<HandsFreeState>('off')
  // ONE SPEAK OWNER: "next
  // paragraph" called speak(57368 from 1), and 10ms later the utterance's
  // settle ran readNextIfFree, which still read the PRE-render state
  // ('listening') off stateRef, found the cursor consumed and spoke the next
  // MESSAGE over it. speak/listen publish the state to the ref at once, so a
  // check in the same tick sees the read that is already in flight.
  const setStateNow = useCallback((s: HandsFreeState) => {
    stateRef.current = s
    setState(s)
  }, [])

  // AUDIO HEALTH (lib/audioHealth). Every play() gets a token; an element
  // event (ended / pause) that doesn't carry the current one is a leftover —
  // the chime's 'ended' re-firing a finished paragraph's handler is what
  // logged tts_ended twice for one key and started reads out of nowhere.
  const playTokenRef = useRef(0)
  // The paragraph playing now, sampled every WATCH_TICK_MS by the watch.
  const watchRef = useRef<PlayWatch | null>(null)
  // Retries spent on one paragraph ("item#para").
  const audioHealRef = useRef<{ key: string; n: number }>({ key: '', n: 0 })
  // Mic opens this session: every one after the first is a re-acquire, after
  // which iOS can leave the output element on a dead route.
  const micOpensRef = useRef(0)

  const spokenRef = useRef<Set<string>>(new Set())
  const bufferRef = useRef('')
  // Serializes transcribe->append/send across overlapping utterances: capture
  // now resumes the instant the previous recording stops (see endUtterance),
  // BEFORE its transcription even lands, so a second utterance can finish
  // recording while the first is still in flight. Chaining promises here keeps
  // the buffer mutations and send calls in the order they were actually said.
  const processQueueRef = useRef<Promise<void>>(Promise.resolve())
  // Bumped by stop() and by every new start(): any async work (a TTS fetch, an
  // in-flight transcription) that lands with a stale gen is dropped.
  const genRef = useRef(0)
  const activeRef = useRef(false)
  // True from the moment you interrupt until the message you were composing
  // is sent. Without it, barging in mid-read is self-defeating: the reader
  // would just move to the NEXT unread card and talk over you.
  const floorRef = useRef(false)
  // Utterances recorded but not yet transcribed. Capture resumes before the
  // transcription lands, so for that beat the buffer is still empty and
  // nothing else says "they're talking" — a reply arriving then got read
  // straight over the next sentence (Avery: "if you wanna talk
  // while I'm talking, wait till I finish").
  const pendingUttRef = useRef(0)
  // The item read most recently, for "repeat that".
  const lastSpokenRef = useRef<Speakable | null>(null)
  // The item speak() has claimed but whose sound hasn't started yet (the TTS
  // fetch, play() pending). An interruption in that window cut off NOTHING —
  // you never heard a word of it — so bargeIn puts it back in the queue
  // instead of burning it (see bargeIn).
  const unheardRef = useRef<string | null>(null)
  // The item bargeIn put back. "skip" said in that barge means THAT one.
  const requeuedRef = useRef<string | null>(null)
  const readNextRef = useRef<() => void>(() => {})
  // THE READING CURSOR (lib/readCursor, Avery: a sneeze used to
  // end the reply for good). `readingRef` is the paragraph playing now;
  // `cursorRef` is where reading was PARKED by an interruption. `auto`: resume
  // by itself once the floor is free (noise); `offer`: a real message came
  // first, so ask "pick up where I left off?" once things are quiet.
  const readingRef = useRef<{
    item: Speakable; segs: string[]; para: number; offsetSec: number; sounding: boolean
    timing?: SegTiming; word?: number
  } | null>(null)
  const cursorRef = useRef<ParkedCursor | null>(null)
  const [cursorView, setCursorView] = useState<ParkedCursor | null>(null)
  const setCursor = useCallback((c: ParkedCursor | null) => {
    cursorRef.current = c
    setCursorView(c)
  }, [])
  const [reading, setReading] = useState<{ itemId: string; para: number; total: number; text: string } | null>(null)
  const parkCursorRef = useRef<(auto: boolean) => void>(() => {})
  const healAudioRef = useRef<(why: AudioFault | 'play_rejected' | `route:${string}`) => void>(() => {})
  // When Neo last asked "pick up where I left off?": a bare yes/no in the
  // next RESUME_ANSWER_MS answers it.
  const offeredAtRef = useRef(0)

  const itemsRef = useRef(items)
  const onSendRef = useRef(onSend)
  const onSessionStartRef = useRef(onSessionStart)
  const onSessionEndRef = useRef(onSessionEnd)
  const onReplyHeardRef = useRef(onReplyHeard)
  const cardsRef = useRef<VoiceCard[]>(cards ?? [])
  const onCardActionRef = useRef(onCardAction)
  const onVoiceCommandRef = useRef(onVoiceCommand)
  const onNavAnswerRef = useRef(onNavAnswer)
  const onVoiceIntentRef = useRef(onVoiceIntent)
  // True while the fast lane is deciding about an utterance: auto-send waits
  // (the words it holds could be a jump, and the buffer could go with them).
  const intentHoldRef = useRef(false)
  // The card Neo just asked "Send X? Say yes" about. Only an explicit spoken
  // yes fires it; anything else (or a minute of nothing) drops it. Auto-send
  // never looks here — silence must never approve an outward action.
  const pendingCardRef = useRef<{ card: VoiceCard; expires: number } | null>(null)
  // Generic card voice (lib/cardVoice): the card Neo last read out is
  // focused, its LIVE controls (scanned from the DOM) are what your next words
  // are matched against, and a press is the card's own button.click().
  // Spoken acks for a confirmed card action (lib/voiceAck): "Shipping." the
  // moment the yes lands, then "Shipped." / "That didn't go through: …" when
  // the CARD shows it. An outcome can land while the person is talking, so it
  // waits here and readNextIfFree plays it when the floor is free — ahead of
  // unread replies. Acks are never thread items: auto-read can't re-read them.
  const ackQueueRef = useRef<AckQueue>([])
  const cardVoice = useMemo(() => createCardVoice({
    say: text => {
      if (!activeRef.current) return
      handlersRef.current?.speak({ id: `voice-say-${++sayIdRef.current}`, text })
    },
    ack: (text, when) => {
      if (!activeRef.current) return
      if (when === 'now' && mayAnswerNow({ speaking: sawSpeechRef.current, pendingUtterances: pendingUttRef.current })) {
        handlersRef.current?.speak({ id: `voice-say-ack-${++sayIdRef.current}`, text })
        return
      }
      pushAck(ackQueueRef.current, text)
      readNextRef.current()
    },
  }), [])
  // The list last read out, so "send number 2" means what you just heard.
  const lastListedRef = useRef<VoiceCard[] | null>(null)
  const sayIdRef = useRef(0)

  // --- mic truth + watchdog + pre-roll + short replies ---
  // Identity of THIS provider for lib/micOwner (two can be mounted).
  const instanceRef = useRef({})
  // Detects a deaf mic within 100ms and heals it, forever (lib/micSupervisor).
  const [supervisor] = useState(() => new MicSupervisor(() => performance.now(), line => console.info(line)))
  const supRef = useRef<MicSupervisor | null>(supervisor)
  useEffect(() => {
    // Real failure/recovery times, readable from the phone's web inspector.
    ;(window as unknown as { __echoMicLog?: unknown }).__echoMicLog = supervisor.log
  }, [supervisor])
  const superviseRef = useRef<() => void>(() => {})
  const healRef = useRef<(action: HealAction, token: number) => void>(() => {})
  const pumpAtRef = useRef<number | null>(null)
  const micSeqRef = useRef(0) // only the newest getUserMedia may install
  const micErrRef = useRef<string | null>(null)
  const zeroBufRef = useRef<{ buf: Float32Array<ArrayBuffer> | null }>({ buf: null })
  // A recording cut short by a mic failure: transcribe what was said.
  const salvageRef = useRef<(blob: Blob | null, session: LiveSession | null) => void>(() => {})
  const prerollRef = useRef(new PreRoll())
  const resumeRef = useRef<() => void>(() => {})
  // Set by a barge: the pre-roll recorder the utterance continues on.
  const adoptRef = useRef<PreRollSeg | null>(null)
  // play() was refused (another app holds audio / iOS wants a tap): don't
  // auto-read until a tap or a return to the app, or every unread reply
  // would be burned through in a loop of failures.
  const audioBlockedRef = useRef(false)

  // --- latency instrumentation (phase 1 of the transports work) ---
  // When a turn was sent, so the wait for the reply is measurable. Cleared as
  // soon as it's reported: a sample belongs to exactly one turn. (The
  // matching "utterance ended" timestamp for asrMs is a local var now, not a
  // ref — utterances can overlap once capture resumes mid-transcription, see
  // endUtterance, and a single shared ref can't time two in flight at once.)
  const sentAtRef = useRef<number | null>(null)
  // The send waiting for Neo's first word, for the spoken "on it" (lib/waitAck).
  // `replied` flips when ANY real item starts sounding after the send.
  const waitRef = useRef<{ at: number; gen: number; said: number; replied: boolean; timer: number } | null>(null)
  const waitAckNRef = useRef(0)
  const stopWaitAck = useCallback(() => {
    const w = waitRef.current
    if (w) window.clearInterval(w.timer)
    waitRef.current = null
  }, [])
  useEffect(() => stopWaitAck, [stopWaitAck])

  // Screen wake lock for the whole session: the screen going to sleep is what
  // kills listening on a phone (iOS suspends the page on lock), so while the
  // mode is armed we keep the screen awake — same pattern as useAudioRecorder.
  const wakeLockRef = useRef<{ release: () => Promise<void> } | null>(null)
  const acquireWakeLock = useCallback(async () => {
    try {
      const wl = (navigator as unknown as {
        wakeLock?: { request: (t: 'screen') => Promise<{ release: () => Promise<void> }> }
      }).wakeLock
      if (wl) wakeLockRef.current = await wl.request('screen')
    } catch {
      // Best-effort (unsupported / low battery) — the session still runs.
    }
  }, [])

  /** Recompute the lighter "still being heard" text from every live take. */
  const refreshInterim = useCallback(() => {
    let t = ''
    for (const s of inflightRef.current) t = joinText(t, liveAll(s.text()))
    if (liveRef.current) t = joinText(t, liveAll(liveRef.current.text()))
    setInterim(t)
    voiceRec.interim(t)
  }, [])

  /** Drop every live take (session over, or the mic is being rebuilt). */
  const abortLive = useCallback(() => {
    liveRef.current?.abort()
    liveRef.current = null
    for (const s of inflightRef.current) s.abort()
    inflightRef.current = []
    setInterim('')
  }, [])

  /* ----------------------------- teardown ----------------------------- */

  const teardown = useCallback(() => {
    genRef.current++
    setAutoSendCountdown(null)
    activeRef.current = false
    unheardRef.current = null
    requeuedRef.current = null
    readingRef.current = null
    setReading(null)
    cursorRef.current = null
    setCursorView(null)
    offeredAtRef.current = 0
    modeRef.current = 'idle'
    if (loopTimerRef.current != null) {
      clearTimeout(loopTimerRef.current)
      loopTimerRef.current = null
    }
    pumpAtRef.current = null
    if (wakeLockRef.current) {
      wakeLockRef.current.release().catch(() => {})
      wakeLockRef.current = null
    }
    const rec = recRef.current
    if (rec && rec.state !== 'inactive') {
      try {
        rec.onstop = null as unknown as MediaRecorder['onstop']
        rec.stop()
      } catch { /* already gone */ }
    }
    recRef.current = null
    stopResolveRef.current = null
    chunksRef.current = []
    abortLive()
    prerollRef.current.clear()
    adoptRef.current = null
    resetMicLevel()
    streamRef.current?.getTracks().forEach(t => t.stop())
    streamRef.current = null
    ctxRef.current?.close().catch(() => {})
    ctxRef.current = null
    analyserRef.current = null
    pcmRef.current = null
    watchRef.current = null
    playTokenRef.current++
    const el = audioRef.current
    if (el) {
      el.pause()
      el.onended = null
      el.onpause = null
    }
  }, [abortLive])

  const stopRef = useRef<() => void>(() => {})
  const stop = useCallback(() => {
    pendingCardRef.current = null
    ackQueueRef.current = []
    cardVoice.reset()
    lastListedRef.current = null
    const wasActive = activeRef.current
    // Unsent words go back to the composer, not into the void: the buffer
    // plus whatever the CURRENT capture had heard. (In-flight utterances are
    // excluded on purpose — a spoken "stop" is itself one of them.)
    const left = joinText(bufferRef.current, liveRef.current ? liveAll(liveRef.current.text()) : '')
    if (wasActive && left.trim()) setHandoff(h => ({ text: left.trim(), seq: (h?.seq ?? 0) + 1 }))
    if (wasActive) voiceRec.end('stop')
    teardown()
    bufferRef.current = ''
    setBuffer('')
    setCurrentId(null)
    setMic(false)
    setMicStatus(null)
    supRef.current?.reset()
    setState('off')
    sentAtRef.current = null
    stopWaitAck()
    releaseMicOwner('handsfree', instanceRef.current)
    // Native shell only: hand the audio session back so a ducked podcast
    // returns to full volume. No-op on the PWA.
    void handsFreeAudio(nativeAudioLog).release()
    if (wasActive) onSessionEndRef.current?.('user')
  }, [teardown, stopWaitAck])
  useEffect(() => { stopRef.current = stop }, [stop])
  // Every engine state change is a timeline entry and a screen picture.
  useEffect(() => {
    voiceRec.event('state', { state, mode: modeRef.current })
    voiceRec.snapshot(`state:${state}`)
  }, [state])

  // One live session per account, across every copy of the app
  // (lib/handsFreeLease): a newer session anywhere ends this one. A second
  // copy left running in the background kept reading after Avery moved
  // threads, and his barge stopped only one of the two.
  const sessionOn = state !== 'off'
  useEffect(() => {
    if (!sessionOn) return
    return holdLease(() => {
      voiceRec.event('superseded', { reason: 'another copy of the app started hands-free' })
      stopRef.current()
    })
  }, [sessionOn])

  // Unmount (navigating away, closing the tab) ends the session too — a call
  // that nobody hung up would otherwise stay open forever on the server.
  // Fixed per mount: TaskDetailShell keys the thread page on its task number.
  const taskNumberRef = useRef(taskNumber)
  useEffect(() => () => {
    const wasActive = activeRef.current
    // Only the thread being LEFT in a voice switch carries (lib/voiceCarry).
    const carried = wasActive && carryPending(taskNumberRef.current)
    // Detaches the recorder's MediaRecorder BEFORE the stream is handed on; a
    // thread switch continues the same recorded session (lib/voiceRecorder).
    if (wasActive) voiceRec.end('unmount', carried)
    // A voice thread switch (lib/voiceCarry): hand the live mic, its
    // AudioContext and the unlocked audio element to the next thread's
    // session instead of closing them — none can be reopened without a tap.
    if (carried) {
      stashMic(streamRef.current, ctxRef.current)
      const el = audioRef.current
      if (el) { el.pause(); el.onended = null }
      parkAudioGesture(el)
      streamRef.current = null
      ctxRef.current = null
      audioRef.current = null
    }
    teardown()
    releaseMicOwner('handsfree', instanceRef.current)
    // A thread switch keeps the session held for the next thread's begin().
    if (!carried) void handsFreeAudio(nativeAudioLog).release()
    if (wasActive) onSessionEndRef.current?.('unmount')
  }, [teardown])

  /* --------------------------- capture plumbing ----------------------- */

  /** The live session still streaming recorder `rec`'s take, detached from
   *  liveRef so nothing else aborts it. Null once endUtterance has taken it
   *  (or a newer take replaced it). */
  const takeLive = useCallback((rec: MediaRecorder): LiveSession | null => {
    const session = liveByRecRef.current.get(rec) ?? null
    if (!session || liveRef.current !== session) return null
    liveRef.current = null
    return session
  }, [])

  const startCapture = useCallback(() => {
    const stream = streamRef.current
    if (!stream) return
    if (recRef.current && recRef.current.state !== 'inactive') return
    // A barge hands us the pre-roll recorder, already running since before
    // you started talking (lib/preroll): continue the utterance on it.
    const adopted = adoptRef.current
    adoptRef.current = null
    prerollRef.current.clear()
    const mime = pickRecorderMime()
    mimeRef.current = mime || 'audio/webm'
    let rec: MediaRecorder
    let chunks: Blob[] = []
    if (adopted && adopted.rec.state === 'recording') {
      rec = adopted.rec as unknown as MediaRecorder
      chunks = adopted.chunks
    } else {
      try {
        rec = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream)
      } catch {
        rec = new MediaRecorder(stream)
      }
    }
    // This recorder's OWN chunks: a heal can start the next recorder before
    // this one's final data lands, and must not mix the two. Its live take is
    // opened LAZILY, on the first frame that sounds like speech (openLiveFor):
    // streaming every second of a quiet room to Deepgram while hands-free
    // waits would bill silence by the minute. Chunks also go to THIS
    // recorder's session (not liveRef, which the next utterance replaces
    // while our last chunk is still due). An adopted pre-roll recorder works
    // the same: its chunks start at its own header, and openLiveFor replays them.
    chunksRef.current = chunks
    liveRef.current?.abort()
    liveRef.current = null
    const thisRec = rec
    wireRecorder(rec, e => {
      if (e.data && e.data.size > 0) {
        chunks.push(e.data)
        liveByRecRef.current.get(thisRec)?.push(e.data)
      }
    }, () => {
      const blob = new Blob(chunks, { type: mimeRef.current })
      if (chunksRef.current === chunks) chunksRef.current = []
      const resolve = stopResolveRef.current
      stopResolveRef.current = null
      if (recRef.current === rec) recRef.current = null
      if (resolve) resolve(blob.size > 0 ? blob : null)
      // Nobody asked it to stop: the track died under it (unplug, iOS). What
      // you'd already said is transcribed, never silently dropped.
      else if (sawSpeechRef.current && modeRef.current === 'utterance') {
        salvageRef.current(blob.size > 0 ? blob : null, takeLive(thisRec))
      }
    })
    recRef.current = rec
    // Timeslice so a mid-take kill still leaves us the audio already captured,
    // and short enough that the live transcript keeps up with the voice.
    if (rec.state === 'inactive') rec.start(250)
    captureMsRef.current = 0
    sawSpeechRef.current = false
    setHearing(false)
    silentMsRef.current = 0
  }, [takeLive])

  /** Start streaming the current recorder to the live transcript, replaying
   *  what it has captured so far (the first chunk carries the container
   *  header, so the session must see the take from its start). */
  const openLiveFor = useCallback(() => {
    const rec = recRef.current
    if (!rec || rec.state === 'inactive' || liveRef.current) return
    if (liveByRecRef.current.has(rec)) return // already tried this take
    let session: LiveSession | null = null
    session = openLiveTranscript({
      onInterim: () => { if (session) refreshInterim() },
      onFinal: () => { if (session) refreshInterim() },
    })
    if (!session) return
    liveByRecRef.current.set(rec, session)
    for (const c of chunksRef.current) session.push(c)
    liveRef.current = session
  }, [refreshInterim])

  const stopCapture = useCallback((): Promise<Blob | null> => {
    const rec = recRef.current
    if (!rec || rec.state === 'inactive') {
      recRef.current = null
      return Promise.resolve(null)
    }
    return new Promise(resolve => {
      stopResolveRef.current = resolve
      try {
        rec.stop()
      } catch {
        stopResolveRef.current = null
        recRef.current = null
        resolve(null)
      }
    })
  }, [])

  const discardCapture = useCallback(() => {
    const rec = recRef.current
    if (rec && rec.state !== 'inactive') {
      try {
        rec.onstop = null as unknown as MediaRecorder['onstop']
        rec.stop()
      } catch { /* ignore */ }
    }
    recRef.current = null
    chunksRef.current = []
    stopResolveRef.current = null
    prerollRef.current.clear()
    adoptRef.current = null
    setHearing(false)
    // Noise / an idle recycle / reading taking the floor: its words go too.
    if (liveRef.current) {
      liveRef.current.abort()
      liveRef.current = null
      refreshInterim()
    }
  }, [refreshInterim])

  /** Before a mic rebuild: stop the recorder but KEEP its audio. A pending
   *  stopCapture (endUtterance) gets the blob as usual; a recording cut off
   *  mid-sentence is transcribed into the buffer (salvageRef); silence is
   *  dropped. The final chunk is waited for briefly, then we go without it. */
  const salvageCapture = useCallback(() => {
    const rec = recRef.current
    const chunks = chunksRef.current
    const resolve = stopResolveRef.current
    const speech = modeRef.current === 'utterance' && sawSpeechRef.current
    const session = rec ? takeLive(rec) : null
    recRef.current = null
    chunksRef.current = []
    stopResolveRef.current = null
    prerollRef.current.clear()
    adoptRef.current = null
    let done = false
    const finish = () => {
      if (done) return
      done = true
      const blob = chunks.length ? new Blob(chunks, { type: mimeRef.current }) : null
      if (resolve) {
        // endUtterance already took this take's live session.
        session?.abort()
        resolve(blob)
      } else if (speech) salvageRef.current(blob, session)
      else session?.abort()
    }
    if (!rec || rec.state === 'inactive') return finish()
    wireRecorder(rec, e => { if (e.data && e.data.size > 0) chunks.push(e.data) }, finish)
    try {
      rec.stop()
    } catch {
      finish()
    }
    window.setTimeout(finish, 400)
  }, [takeLive])

  /* ------------------------ the engine's handlers --------------------- */
  // Defined fresh each render but reached through a ref, so the engine loop and
  // async continuations always call the current closure.
  /** begin()'s opening move, parked when it ran before the handlers were published. */
  const openingRef = useRef<{ gen: number; first: Speakable | null } | null>(null)
  /** listen() parked in 'waiting' only because the mic wasn't open yet: the
   *  mic landing must take the floor. A flag, not stateRef: on a carried jump
   *  the mic resolves in a microtask, and stateRef could still hold the
   *  render's stale value (after a jump by voice the UI said listening and
   *  nothing was captured). */
  const parkedForMicRef = useRef(false)
  const handlersRef = useRef<{
    speak: (item: Speakable, from?: { para: number; offsetSec: number; heal?: boolean; why?: string }) => void
    advance: () => void
    listen: () => void
    bargeIn: () => void
    endUtterance: () => void
    autoSend: () => void
    openLiveFor: () => void
    fastCommand: (u: Utterance) => void
  } | null>(null)

  const listen = useCallback(() => {
    if (!activeRef.current) return
    parkedForMicRef.current = false
    // Clear the marker FIRST: nothing is being read from here on, and leaving
    // it set left a Stop button on a silent card (caught in the preview
    // harness).
    setCurrentId(null)
    // Nothing is playing from here on: the audio watch stands down.
    watchRef.current = null
    if (!streamRef.current) {
      // Speak-only (no mic yet, or refused): park until either the mic lands
      // or a new reply shows up for the items effect to read.
      parkedForMicRef.current = true
      setStateNow('waiting')
      return
    }
    setStateNow('listening')
    modeRef.current = 'utterance'
    startCapture()
  }, [startCapture, setStateNow])

  const speak = useCallback(
    (item: Speakable, from?: { para: number; offsetSec: number; heal?: boolean; why?: string }) => {
      if (!activeRef.current) return
      parkedForMicRef.current = false
      const gen = genRef.current
      // A newer speak always wins; say which one it cancelled (the race
      // is otherwise invisible until the next message is playing).
      const prev = readingRef.current
      if (prev && (prev.item.id !== item.id || !from)) {
        voiceRec.event('speak_cancelled', { item: prev.item.id, para: prev.para, sounding: prev.sounding, by: item.id, why: from?.why ?? null })
      }
      watchRef.current = null
      playTokenRef.current++
      if (!from?.heal) audioHealRef.current = { key: '', n: 0 }
      const seq = ++speakSeqRef.current
      const live = () => gen === genRef.current && seq === speakSeqRef.current
      spokenRef.current.add(item.id)
      lastSpokenRef.current = item
      // A resumed read was heard already: an interruption before its sound
      // re-parks the cursor (bargeIn), it is not "never read".
      unheardRef.current = from ? null : item.id
      requeuedRef.current = null
      bargeCtxRef.current = null
      // Neo's own lines (confirm prompts, lists) don't move the focus.
      if (item.draftId) cardVoice.focusCard(item.draftId, cardsRef.current.find(c => c.draftId === item.draftId)?.label)
      else if (!item.id.startsWith('voice-')) cardVoice.blur()
      // Replies are read in full. An open card is followed by what it offers
      // RIGHT NOW, read off the DOM (lib/cardVoice).
      let spoken = item.text
      if (item.draftId) {
        spoken = withCardTail(item.text, cardVoice.tail(item.draftId))
      }
      // One paragraph at a time (lib/readCursor): the cursor always knows
      // where reading is, so an interruption parks it instead of burning the
      // reply, and the first sound comes after ONE paragraph's TTS, not the
      // whole reply's.
      // …and the first paragraph's first SENTENCE is its own segment
      // (lib/speechSegments), fetched through the streaming route, so the
      // first sound waits on one sentence, not a paragraph (voice P3).
      const segs = speechSegments(spoken)
      if (!segs.length) segs.push(spoken)
      const startPara = Math.min(Math.max(0, from?.para ?? 0), segs.length - 1)
      // Resuming THIS item consumes its parked cursor.
      if (cursorRef.current?.item.id === item.id) setCursor(null)
      setCurrentId(item.id)
      // 'starting' until sound actually comes out: the TTS fetch is a real
      // beat, and labelling it "Reading aloud" while the thread is silent is
      // the kind of small lie that makes a voice UI feel broken.
      setStateNow('starting')
      // Reading takes the floor back from any half-captured noise — but the
      // barge gate is armed from THIS moment, not from first sound: talking
      // while the reply's audio is still being fetched cancels it too.
      // SPEECH is not noise: words said as a reply starts (a skip/answer path
      // that doesn't wait on the floor) used to be dropped here, live text
      // and all — the "I kept talking and nothing showed up" dead zone.
      // They're transcribed into the buffer instead.
      if (modeRef.current === 'utterance' && sawSpeechRef.current) salvageCapture()
      discardCapture()
      bargeGateRef.current = newBargeGate(ambientRef.current.level)
      voiceRec.bargeTrace.reset()
      modeRef.current = 'barge'
      voiceRec.event('speak', { item: item.id, draft: item.draftId ?? null, paras: segs.length, from: startPara, offsetSec: from?.offsetSec ?? 0, ambient: ambientRef.current.level })
      const el0 = audioRef.current
      // No element to play on: never sit in 'starting' / barge over nothing.
      if (!el0) {
        voiceRec.event('speak_failed', { item: item.id, why: 'no audio element' })
        handlersRef.current?.listen()
        return
      }
      const keyOf = (i: number) => `${item.id}\u0000${i}\u0000${segs[i]}`
      const fetchSeg = (i: number) => {
        const k = keyOf(i)
        const hit = urlCacheRef.current.get(k)
        if (hit) return Promise.resolve(hit)
        // Through a restart (every Approve & ship), a failed fetch used to SKIP
        // the reply for good. Wait it out instead (lib/transient). The answer
        // carries the spoken text + per-character timing for the word cursor.
        // The segment reading STARTS on goes through /tts/stream (streamed
        // when the server has it on); the rest keep /tts's alignment — their
        // fetch is hidden behind the playback before them.
        const fetcher = i === startPara ? ttsSpeechFirst : ttsSpeech
        return retryTransient(() => fetcher(segs[i]), { alive: live }).then(tts => {
          urlCacheRef.current.set(k, tts)
          return tts
        })
      }
      const playSeg = (i: number, offsetSec: number) => {
        if (!live()) return
        readingRef.current = { item, segs, para: i, offsetSec, sounding: false }
        setReading({ itemId: item.id, para: i, total: segs.length, text: segs[i] })
        fetchSeg(i)
          .then(tts => {
            if (!live()) return
            if (readingRef.current?.para === i) readingRef.current.timing = segTiming(segs[i], tts)
            play(tts.url, i, offsetSec)
            // The next paragraph's audio is fetched while this one plays, so
            // there's no gap between them.
            if (i + 1 < segs.length) fetchSeg(i + 1).catch(() => {})
          })
          .catch((e: unknown) => {
            if (!live()) return
            voiceRec.event('tts_fetch_failed', { item: item.id, para: i, error: String((e as Error)?.message ?? e).slice(0, 300) })
            if (e instanceof ApiError && e.code === 'ai_permission') { setError(e.message); finishItem(); return }
            // One unreadable paragraph must not end the session — move on.
            if (i + 1 < segs.length) playSeg(i + 1, 0)
            else finishItem()
          })
      }
      // THE WORD CURSOR (lib/wordCursor): while paragraph i sounds, find the
      // word at audio.currentTime every frame and paint it when it changes.
      // Driven by the audio clock, so a stall or seek can't drift it.
      const WORD_TICK_MS = 50
      const trackWords = (i: number, el: HTMLAudioElement) => {
        let last = -2
        let wm: WordMap | null = null
        const tick = () => {
          const r = readingRef.current
          if (!live() || !r || r.para !== i || r.item !== item || !r.timing) {
            paintWord('handsfree-word', null)
            return
          }
          const tm = r.timing
          if (!tm.aligned) settleTimes(tm, el.duration)
          if (tm.times) {
            const w = wordAt(tm.times, el.currentTime)
            r.word = w
            if (w !== last) {
              last = w
              if (!wm || !wm.block.isConnected) wm = mapParagraph(item.id, segs[i], tm.words.map(x => x.norm))
              const range = wm && w >= 0 ? rangeFor(wm, w) : null
              paintWord('handsfree-word', range)
              if (range) keepInView(range, lastUserScrollAtRef.current)
            }
          }
          setTimeout(tick, WORD_TICK_MS)
        }
        // A timer, not rAF (same reason as the engine loop): rAF freezes in a
        // hidden tab, which would pin r.word — the resume-from-word cursor —
        // to wherever the screen went off.
        setTimeout(tick, WORD_TICK_MS)
      }
      const finishItem = () => {
        readingRef.current = null
        setReading(null)
        handlersRef.current?.advance()
      }
      const play = (url: string, i: number, offsetSec: number) => {
        if (!live()) return
        // The element may have been rebuilt (healAudio / resume) since speak().
        const el = audioRef.current ?? el0
        el.src = url
        const playT0 = Date.now()
        const key = ttsKeyOf(url)
        const token = ++playTokenRef.current
        watchRef.current = newPlayWatch({ key, token, item: item.id, para: i, now: playT0, t: 0 })
        voiceRec.event('tts_play', { tts_key: key, item: item.id, para: i, of: segs.length, offsetSec, chars: segs[i].length, text: segs[i].slice(0, 400), heal: from?.heal ? audioHealRef.current.n : undefined })
        // An event is THIS paragraph's only while it carries the current
        // token and the paragraph hasn't already ended (lib/audioHealth).
        let segDone = false
        const stale = (ev: string) => {
          if (!segDone && !isStaleEvent(token, playTokenRef.current)) return false
          voiceRec.event('audio_stale_event', { ev, tts_key: key, item: item.id, para: i, current: watchRef.current?.key ?? null })
          return true
        }
        el.onended = () => {
          if (stale('ended')) return
          if (!live()) return
          // 'ended' well short of the clip: it never played out (a reload, a
          // dead route). That is a fault, not the end of the paragraph.
          if (endedEarly(el)) {
            healAudioRef.current('ended_early')
            return
          }
          segDone = true
          watchRef.current = null
          audioHealRef.current = { key: '', n: 0 }
          voiceRec.event('tts_ended', { tts_key: key, item: item.id, para: i, ms: Date.now() - playT0 })
          if (i + 1 < segs.length) playSeg(i + 1, 0)
          else finishItem()
        }
        // Paused by something that isn't us (another app took the audio
        // session, a call, iOS backgrounding): no 'ended' ever comes, and the
        // bar sat on "Reading aloud" over silence. Hand the floor back — with
        // the cursor parked where it stopped.
        let playing = false
        el.onpause = () => {
          if (isStaleEvent(token, playTokenRef.current) || segDone) return
          if (!live() || !playing || el.ended) return
          voiceRec.event('tts_paused', { tts_key: ttsKeyOf(url), item: item.id, para: i, at: Math.round(el.currentTime * 1000) / 1000, by: 'external' })
          // The pause is handled here (park + listen); a stopped clock is not
          // a fault for the watch to heal on top of it.
          if (watchRef.current?.token === token) watchRef.current = null
          window.setTimeout(() => {
            if (!live() || !el.paused || el.ended) return
            speakSeqRef.current++
            parkCursorRef.current(false)
            handlersRef.current?.listen()
          }, 400)
        }
        const seekTo = offsetSec > 0 ? offsetSec : 0
        el.currentTime = 0
        if (seekTo > 0) {
          // Before metadata a seek is ignored on some engines: set it on load
          // and again once playing (whichever sticks).
          el.addEventListener('loadedmetadata', () => { try { el.currentTime = seekTo } catch { /* ignore */ } }, { once: true })
        }
        el.play()
          .then(() => {
            if (!live() || isStaleEvent(token, playTokenRef.current)) return
            playing = true
            unheardRef.current = null
            if (watchRef.current?.token === token) {
              const w = watchRef.current
              w.startedAt = Date.now()
              w.lastAdvAt = w.startedAt
              w.lastT = Number.isFinite(el.currentTime) ? el.currentTime : 0
            }
            voiceRec.event('tts_started', { tts_key: ttsKeyOf(url), item: item.id, para: i, latencyMs: Date.now() - playT0 })
            if (readingRef.current) readingRef.current.sounding = true
            if (seekTo > 0 && el.currentTime < seekTo - 0.5) {
              try { el.currentTime = seekTo } catch { /* ignore */ }
            }
            audioBlockedRef.current = false
            // Started is not sounding: the watch (lib/audioHealth, the
            // successor of lib/silentPlay) samples the clock from here, and a
            // clock that doesn't move is healed — retried once, then parked
            // behind "Tap to hear" — never 'speaking' over silence.
            trackWords(i, el)
            // Sound is coming out now: re-learn the residue (the gate keeps
            // what it learned of the room, just restarts its listen-in).
            bargeGateRef.current.elapsedMs = 0
            // The "on it" line is not the reply: it neither stops the
            // latency clock nor ends the wait it covers (lib/waitAck).
            if (!isWaitAck(item.id)) {
              if (waitRef.current) waitRef.current.replied = true
              if (sentAtRef.current != null) {
                const waited = Math.round(performance.now() - sentAtRef.current)
                sentAtRef.current = null
                onReplyHeardRef.current?.(waited)
              }
            }
            setStateNow('speaking')
          })
          .catch((e: unknown) => {
            if (!live()) return
            if (isStaleEvent(token, playTokenRef.current)) return
            watchRef.current = null
            voiceRec.event('play_rejected', { what: 'tts', tts_key: ttsKeyOf(url), item: item.id, para: i, name: (e as Error)?.name ?? '', message: String((e as Error)?.message ?? e).slice(0, 300) })
            if (e instanceof DOMException && e.name === 'NotAllowedError') {
              // Audio is held elsewhere / needs a tap. Don't burn the reply:
              // park the cursor where it was, take the floor, and wait for
              // resume() or a return.
              spokenRef.current.delete(item.id)
              readingRef.current = null
              setReading(null)
              if (i > 0 || seekTo > 0) {
                spokenRef.current.add(item.id)
                setCursor({ item, segs, para: i, offsetSec: seekTo, auto: true, offer: false })
              }
              audioBlockedRef.current = true
              setError('Tap to hear the reply.')
              // 'click' is a user activation on iOS (pointerdown isn't).
              document.addEventListener('click', () => resumeRef.current(), { once: true })
              handlersRef.current?.listen()
              return
            }
            // Anything else (AbortError from a system reload, NotSupported
            // from an element on a dead route) used to SKIP to the next
            // paragraph — a paragraph silently lost.
            // It is a fault: retry this one from the cursor.
            healAudioRef.current('play_rejected')
          })
      }
      playSeg(startPara, from?.offsetSec ?? 0)
    },
    [discardCapture, salvageCapture, cardVoice, setCursor, setStateNow],
  )

  /** Next unread item after everything we've already spoken, else the floor. */
  const advance = useCallback(() => {
    if (!activeRef.current) return
    const next = itemsRef.current.find(it => !spokenRef.current.has(it.id))
    if (next) speak(next)
    else listen()
  }, [speak, listen])

  const bargeIn = useCallback(() => {
    if (!activeRef.current) return
    voiceRec.event('barge_in', { item: readingRef.current?.item.id ?? null, para: readingRef.current?.para ?? null, at: audioRef.current ? Math.round(audioRef.current.currentTime * 1000) / 1000 : null })
    voiceRec.snapshot('barge_in')
    watchRef.current = null
    audioRef.current?.pause()
    speakSeqRef.current++
    lastVoiceAtRef.current = performance.now()
    floorRef.current = true
    const rd = readingRef.current
    bargeCtxRef.current = rd
      ? { reading: [rd.segs[rd.para - 1], rd.segs[rd.para], rd.segs[rd.para + 1]].filter(Boolean).join(' '), at: Date.now() }
      : null
    // Tripped before a single word of the reply came out: it wasn't
    // interrupted, it was never read. Back in the queue — the floor rule still
    // holds it while you talk, and it reads once you're done. Marking it
    // spoken here is what made auto-read "sometimes not start".
    const unheard = unheardRef.current
    unheardRef.current = null
    if (unheard) {
      spokenRef.current.delete(unheard)
      requeuedRef.current = unheard
      readingRef.current = null
      setReading(null)
    } else {
      // Cut off mid-reply: PARK the cursor where it stopped (lib/readCursor).
      // Noise gives the floor back and reading resumes from here; a real
      // message is handled first, then Neo offers to pick up.
      parkCursorRef.current(true)
    }
    // Keep what was said BEFORE the gate tripped (lib/preroll).
    adoptRef.current = prerollRef.current.take(performance.now())
    listen()
  }, [listen])

  /** Park whatever is being read at the spot it reached. `auto`: resume on its
   *  own once the floor is free. Neo's own lines ("Sent.", a confirm prompt)
   *  never park — they're not worth coming back to. */
  const parkCursor = useCallback((auto: boolean) => {
    const r = readingRef.current
    readingRef.current = null
    setReading(null)
    if (!r || r.item.id.startsWith('voice-')) return
    const el = audioRef.current
    // Park on a WORD when its timing is known: the start of its sentence, or
    // a few words back in a long one (lib/wordCursor resumeWordIndex), and
    // seek to that word's start. Else the old ~2s back-off.
    const tm = r.timing
    if (r.sounding && el && tm?.times && tm.words.length) {
      const now = wordAt(tm.times, el.currentTime || 0)
      const w = resumeWordIndex(tm.words, Math.max(0, now))
      const at = w === 0 ? 0 : Math.max(0, tm.times[w] - 0.05)
      setCursor({ item: r.item, segs: r.segs, para: r.para, offsetSec: at, auto, offer: false, word: w, words: tm.words, parkedAt: Date.now() })
      return
    }
    const at = r.sounding && el ? resumeOffset(el.currentTime || 0) : r.offsetSec
    setCursor({ item: r.item, segs: r.segs, para: r.para, offsetSec: at, auto, offer: false, parkedAt: Date.now() })
  }, [setCursor])
  useEffect(() => { parkCursorRef.current = parkCursor }, [parkCursor])

  /** Read on from the parked cursor (moved first by `move`, if given). False
   *  when there's nothing parked. */
  const resumeCursor = useCallback((move?: 'next' | 'prev', why: string = move ?? 'resume', heal = false): boolean => {
    const c = cursorRef.current
    if (!c) return false
    let pos: ReadCursor | null = { itemId: c.item.id, para: c.para, total: c.segs.length, offsetSec: c.offsetSec }
    if (move === 'next') pos = nextParagraph(pos)
    else if (move === 'prev') pos = prevParagraph(pos)
    floorRef.current = false
    if (!pos) {
      // "Next paragraph" past the last one: that reply is done.
      setCursor(null)
      handlersRef.current?.advance()
      return true
    }
    voiceRec.event('cursor_resume', { item: c.item.id, para: pos.para, word: move ? null : c.word ?? null, offsetSec: Math.round(pos.offsetSec * 100) / 100, why })
    handlersRef.current?.speak(c.item, { para: pos.para, offsetSec: pos.offsetSec, heal, why })
    return true
  }, [setCursor])

  /**
   * HEAL the paragraph that is playing (lib/audioHealth): a fault (play()
   * wedged, clock stuck, ended short, play rejected) or a route change under
   * it (mic re-acquired). Never needs hands-free off/on:
   *   1st fault on this paragraph → hard-reset the element, read the SAME
   *      paragraph again from the cursor (sentence start, as parking does);
   *   2nd → reset, park the cursor, say nothing, LISTEN, and show "Tap to
   *      hear" — any tap rebuilds the element inside the gesture and resumes.
   */
  const healAudio = useCallback((why: AudioFault | 'play_rejected' | `route:${string}`) => {
    if (!activeRef.current) return
    const r = readingRef.current
    const el = audioRef.current
    const w = watchRef.current
    const media = el ? {
      paused: el.paused, at: Math.round((el.currentTime || 0) * 1000) / 1000, readyState: el.readyState,
      networkState: el.networkState, ctx: ctxRef.current?.state ?? null,
    } : null
    watchRef.current = null
    speakSeqRef.current++ // this read's handlers, word cursor and fetches stand down
    playTokenRef.current++
    const key = r ? `${r.item.id}#${r.para}` : ''
    const spent = audioHealRef.current.key === key ? audioHealRef.current.n : 0
    const action = healAction(spent)
    if (why === 'clock_stuck') voiceRec.event('tts_silent', { tts_key: w?.key ?? null, item: r?.item.id ?? null, para: r?.para ?? null, ...media })
    voiceRec.event('audio_heal', { why, action, attempt: spent + 1, item: r?.item.id ?? null, para: r?.para ?? null, tts_key: w?.key ?? null, media })
    voiceRec.snapshot('audio_heal', true)
    // Park BEFORE the reset: the cursor reads the position off the element.
    const own = !!r && r.item.id.startsWith('voice-')
    if (r && !own) parkCursorRef.current(true)
    resetAudioElement(el)
    if (!r) {
      handlersRef.current?.listen()
      return
    }
    if (action === 'retry') {
      audioHealRef.current = { key, n: spent + 1 }
      if (own) {
        readingRef.current = null
        handlersRef.current?.speak(r.item, { para: r.para, offsetSec: 0, heal: true, why: 'heal' })
        return
      }
      resumeCursor(undefined, `heal:${why}`, true)
      return
    }
    // Out of retries. Neo's own short lines are just dropped; a reply stays
    // parked where it stopped, and a tap anywhere picks it up.
    audioHealRef.current = { key: '', n: 0 }
    readingRef.current = null
    setReading(null)
    if (own) {
      handlersRef.current?.listen()
      return
    }
    audioBlockedRef.current = true
    setError('Tap to hear the reply.')
    // 'click' is a user activation on iOS (pointerdown isn't).
    document.addEventListener('click', () => resumeRef.current(), { once: true })
    handlersRef.current?.listen()
  }, [resumeCursor])
  useEffect(() => { healAudioRef.current = healAudio }, [healAudio])
  const refreshOutputRef = useRef<(why: string, idleOnly?: boolean) => void>(() => {})

  /** After anything that can move the audio route under the element (a mic
   *  re-acquire, an interruption, coming back from the background): a
   *  paragraph in flight is healed (retried from the cursor) — the case where
   *  the clock kept moving over silence; an idle element is hard-reset so the
   *  next read gets a fresh pipeline on the current route. */
  const refreshOutput = useCallback((why: string, idleOnly = false) => {
    if (!activeRef.current) return
    const el = audioRef.current
    if (!el) return
    if (watchRef.current) {
      // Coming back from the background with a paragraph in flight: the
      // watch judges it on the thaw tick (a clock still moving is fine).
      if (idleOnly) return
      healAudioRef.current(`route:${why}`)
      return
    }
    if (stateRef.current === 'starting' || stateRef.current === 'speaking') return
    voiceRec.event('audio_heal', { why: `route:${why}`, action: 'reset_idle', attempt: 0 })
    playTokenRef.current++
    resetAudioElement(el)
  }, [])
  useEffect(() => { refreshOutputRef.current = refreshOutput }, [refreshOutput])

  /* -------- the playback WATCH (lib/audioHealth) ----------------------- */
  // While hands-free is on: sample the element every WATCH_TICK_MS while a
  // paragraph is in flight; a wedged play(), a stuck clock or a frozen page
  // is noticed here (and healed) instead of by Avery. 'audio_hb' once a second
  // is the trace that says what the element was doing when it went quiet.
  const watchOn = state !== 'off'
  useEffect(() => {
    if (!watchOn) return
    const tick = () => {
      const w = watchRef.current
      const el = audioRef.current
      if (!w || !el || !activeRef.current) return
      if (w.token !== playTokenRef.current) {
        watchRef.current = null
        return
      }
      const now = Date.now()
      const a = assessPlay(w, { currentTime: el.currentTime, paused: el.paused, ended: el.ended, duration: el.duration }, now)
      if (a.frozenMs != null) voiceRec.event('audio_frozen', { tts_key: w.key, gapMs: a.frozenMs, started: w.startedAt != null })
      if (now - w.lastHbAt >= HB_EVERY_MS) {
        w.lastHbAt = now
        voiceRec.event('audio_hb', hbPayload(w, el, ctxRef.current?.state ?? null, now))
      }
      if (a.fault) healAudioRef.current(a.fault)
    }
    const id = window.setInterval(tick, WATCH_TICK_MS)
    // The page thawing is the moment a frozen play is checked — not 250ms on.
    const onThaw = () => { if (document.visibilityState === 'visible') tick() }
    document.addEventListener('visibilitychange', onThaw)
    return () => {
      window.clearInterval(id)
      document.removeEventListener('visibilitychange', onThaw)
    }
  }, [watchOn])

  // Finishes a send (voice command "send" or the silence auto-send): posts the
  // buffer, clears it, and plays the "sent" chime. Capture is NOT this
  // function's job — by the time this runs, `listen()` has already resumed
  // recording (see `endUtterance`) or was never stopped (see `autoSend`), so
  // nothing said while the send is in flight is lost the way it used to be.
  const finishSend = useCallback((text: string, gen: number, asrMs?: number) => {
    setState('sending')
    void (async () => {
      try {
        voiceRec.event('send', { chars: text.length, text: text.slice(0, 2000), asrMs: asrMs ?? null })
        await onSendRef.current(text, { asrMs })
      } catch (e) {
        voiceRec.event('send_failed', { error: String((e as Error)?.message ?? e).slice(0, 300) })
        if (gen !== genRef.current) return
        setError('That message failed to send.')
        setState('listening')
        return
      }
      if (gen !== genRef.current) return
      // Only clear what was sent: words that streamed in meanwhile stay.
      if (bufferRef.current === text) {
        bufferRef.current = ''
        setBuffer('')
      } else if (bufferRef.current.startsWith(text)) {
        bufferRef.current = bufferRef.current.slice(text.length).trim()
        setBuffer(bufferRef.current)
      }
      typedRef.current = false
      floorRef.current = false
      // The caller is now waiting. The clock stops when Neo's voice actually
      // starts (in `speak`), not when the HTTP response returns — the wait is
      // the thing being measured.
      sentAtRef.current = performance.now()
      setState('waiting')
      // Arm the spoken "on it" (lib/waitAck): if Neo hasn't started talking
      // by WAIT_ACK_MS, say one short line, and one more past WAIT_STILL_MS.
      stopWaitAck()
      const wait = { at: performance.now(), gen, said: 0, replied: false, timer: 0 }
      wait.timer = window.setInterval(() => {
        const w = waitRef.current
        if (w !== wait) return
        if (!activeRef.current || gen !== genRef.current || w.replied || w.said >= 2) {
          stopWaitAck()
          return
        }
        const st = stateRef.current
        const step = waitAckStep({
          sinceSendMs: performance.now() - w.at,
          said: w.said,
          replied: w.replied,
          userTalking: sawSpeechRef.current || pendingUttRef.current > 0 || !!bufferRef.current.trim(),
          speaking: st === 'speaking' || st === 'starting' || !!readingRef.current,
        })
        if (!step) return
        w.said++
        const text = waitAckText(step, waitAckNRef.current++)
        voiceRec.event('wait_ack', { step, sinceSendMs: Math.round(performance.now() - w.at), text })
        handlersRef.current?.speak({ id: `${WAIT_ACK_PREFIX}${++sayIdRef.current}`, text })
      }, 250)
      waitRef.current = wait
      // A short chime says "sent" without words — on EVERY hands-free send
      // (spoken "send", the silence auto-send, the Send button). It plays
      // through Web Audio on the mic's running context (lib/sentChime), NEVER
      // on the TTS element: the read that resumes right after a send used to
      // take that element over within ~2ms and abort the chime (AbortError
      // on nearly every auto-send). Capture never
      // stopped for it, so it's a courtesy sound, not a listening gate.
      void playSentChime({
        ctx: ctxRef.current,
        onReport: (r, detail) => {
          if (r === 'failed') voiceRec.event('play_rejected', { what: 'sent_chime', name: detail ?? '' })
          else voiceRec.event('sent_chime', { via: r })
        },
      })
    })()
  }, [stopWaitAck])

  // Neo says something of its own (a confirm prompt, a card list). It goes
  // through `speak` like any reply, so barge-in, skip and the floor rules all
  // apply, and when it ends the session advances as usual.
  const say = useCallback((text: string) => {
    if (!activeRef.current) return
    handlersRef.current?.speak({ id: `voice-say-${++sayIdRef.current}`, text })
  }, [])

  // The off-screen path (the card isn't in the DOM, so it's pressed through
  // onCardAction): the same acks, from the card's verb, and the outcome is
  // the endpoint's own answer — nothing is said as done until it returns.
  const runCardAction = useCallback((card: VoiceCard, gen: number) => {
    const act = onCardActionRef.current
    if (!act) return
    const texts = ackTexts(card.type === 'selfmod' ? 'Approve & ship' : card.verb)
    cardVoice.ack(texts.start, 'now')
    voiceRec.event('card_action', { via: 'endpoint', draft: card.draftId, type: card.type, label: card.label, verb: card.verb })
    void (async () => {
      try {
        // Not retried: a send that may have landed must never go twice.
        await act(card.draftId)
        voiceRec.event('card_action_result', { draft: card.draftId, ok: true })
      } catch (e) {
        voiceRec.event('card_action_result', { draft: card.draftId, ok: false, error: String((e as Error)?.message ?? e).slice(0, 500) })
        if (gen !== genRef.current) return
        cardVoice.ack(failureText(e instanceof Error ? e.message : ''), 'later')
        return
      }
      if (gen !== genRef.current) return
      // A selfmod endpoint answering means the APPROVAL is recorded; the
      // promotion itself runs on and the card follows it.
      cardVoice.ack(card.type === 'selfmod' ? (texts.accepted ?? texts.done) : texts.done, 'later')
    })()
  }, [cardVoice])

  const cardCommand = useCallback((cmd: CardCommand | { kind: 'act'; approve: boolean; bare: true }) => {
    const open = cardsRef.current
    if (cmd.kind === 'list') {
      lastListedRef.current = open
      say(speakList(open))
      return
    }
    let res
    if ('bare' in cmd) {
      // "send it" / "approve it" with no name: fine when exactly one card is open.
      const voiceable = open.filter(c => !c.screenOnly)
      res = voiceable.length === 1 ? { kind: 'one' as const, card: voiceable[0] }
        : voiceable.length ? { kind: 'many' as const, cards: voiceable } : { kind: 'none' as const }
    } else {
      res = resolveCard(open, cmd, lastListedRef.current)
    }
    if (res.kind === 'none') {
      say(open.length
        ? `I couldn't tell which card you meant. ${speakList(open)}`
        : 'Nothing in this thread is waiting to be sent.')
      if (open.length) lastListedRef.current = open
      return
    }
    if (res.kind === 'many') {
      lastListedRef.current = res.cards
      say(`Which one? ${speakList(res.cards)}`)
      return
    }
    const card = res.card
    voiceRec.event('card_command', { cmd, draft: card.draftId, label: card.label, screenOnly: !!card.screenOnly })
    // On screen: act through the card's own controls (same handler as a tap),
    // reading its live options when the verb doesn't name one of them.
    if (cardVoice.actOn(card.draftId, card.label, ('approve' in cmd && cmd.approve) ? 'approve' : 'send')) return
    if (card.screenOnly) {
      say(`${card.label} needs the screen. It's in this thread.`)
      return
    }
    pendingCardRef.current = { card, expires: Date.now() + CARD_CONFIRM_MS }
    say(confirmPrompt(card))
  }, [say, cardVoice])

  // Transcribes one utterance's audio and, once it resolves, appends to or
  // sends the buffer. Queued through `processQueueRef` so overlapping
  // utterances (capture for the next one starts before this one's transcribe
  // call lands) still apply in the order they were spoken.
  // `fragment`: audio cut off by a mic failure mid-sentence. Its words go into
  // the buffer as-is: half a sentence ("send me the...") must never be read
  // as a command or a card answer.
  // "Want me to read the last message?" (said on arriving by a voice thread
  // switch, VoiceThreadBridge): open until this time, answered by yes / no.
  const readLastOfferRef = useRef(0)
  const offerReadLast = useCallback(() => {
    readLastOfferRef.current = Date.now() + READ_LAST_ANSWER_MS
  }, [])
  /** Read the thread's newest Neo message — not one of Neo's own spoken
   *  lines (`voice-…` ids), whatever was or wasn't read before. */
  const readLast = useCallback(() => {
    readLastOfferRef.current = 0
    floorRef.current = false
    setCursor(null)
    const list = itemsRef.current
    for (let i = list.length - 1; i >= 0; i--) {
      if (!list[i].id.startsWith('voice-')) {
        handlersRef.current?.speak(list[i])
        return
      }
    }
    say('There is nothing from Neo in this thread yet.')
  }, [say, setCursor])

  /** The playback-steering commands, shared by the normal path and the fast
   *  path. True = handled. "continue" with nothing parked is NOT handled: it's
   *  an ordinary message then. */
  const playbackCommand = useCallback((utt: Utterance): boolean => {
    switch (utt.kind) {
      case 'stop':
        stop()
        return true
      case 'resume':
        return resumeCursor()
      case 'nextPara':
        if (resumeCursor('next')) return true
        floorRef.current = false
        handlersRef.current?.advance()
        return true
      case 'prevPara':
        if (resumeCursor('prev')) return true
        floorRef.current = false
        if (lastSpokenRef.current) handlersRef.current?.speak(lastSpokenRef.current)
        else handlersRef.current?.advance()
        return true
      case 'readLast':
        readLast()
        return true
      case 'pause':
        // Parked, and STAYS parked: the floor is held (nothing reads) until
        // "continue", a tap on Resume, or a message is sent.
        if (cursorRef.current) setCursor({ ...cursorRef.current, auto: false, offer: false })
        floorRef.current = true
        return true
      case 'skip':
      case 'repeat': {
        // A command, not the start of a message: the interruption that
        // captured it doesn't keep the floor. Whatever was being read is
        // parked or spoken, so `advance` lands on the NEXT unread item, or the
        // floor when there's none. Unsent words stay in the buffer.
        floorRef.current = false
        const parked = cursorRef.current
        setCursor(null)
        // "skip" over a reply that was put back unheard skips THAT reply.
        if (requeuedRef.current) {
          spokenRef.current.add(requeuedRef.current)
          requeuedRef.current = null
        }
        const again = utt.kind === 'repeat' ? (parked?.item ?? lastSpokenRef.current) : null
        if (again) handlersRef.current?.speak(again)
        else handlersRef.current?.advance()
        return true
      }
      default:
        return false
    }
  }, [stop, resumeCursor, setCursor, readLast])

  const processUtterance = useCallback((
    blob: Blob | null, session: LiveSession | null, gen: number, endedAt: number, fragment = false,
    bargeCtx: { reading: string; at: number } | null = null,
  ) => (async () => {
    if (gen !== genRef.current) return
    let text: string
    let asrMs: number | undefined
    // Live first: the streamed finals ARE the transcript when the server
    // confirms it delivered all of them. Anything less, and the clip goes
    // through the prerecorded path exactly as before — nothing regresses.
    const outcome = session ? await session.finish() : null
    if (gen !== genRef.current) return
    if (outcome?.ok) {
      text = outcome.text.trim()
      asrMs = Math.round(performance.now() - endedAt)
    } else if (!blob) {
      text = (outcome?.text || '').trim()
    } else {
      try {
        // What you said is held across a server restart, not dropped
        // (Avery: "Could not transcribe" right after Approve & ship).
        const r = await retryTransient(() => transcribeAudio(blob, mimeRef.current), {
          alive: () => gen === genRef.current,
          onRetry: () => setError('Neo is restarting. Holding what you said…'),
        })
        text = (r.text || '').trim()
        asrMs = Math.round(performance.now() - endedAt)
      } catch (e) {
        if (gen !== genRef.current) return
        // The upload failed too — but whatever streamed in live is still
        // better than nothing.
        const salvaged = (outcome?.text || '').trim()
        if (!salvaged) {
          setError(e instanceof ApiError && e.code === 'ai_permission'
            ? e.message : 'Could not transcribe that — still listening.')
          return
        }
        text = salvaged
      }
    }
    if (gen !== genRef.current) return
    voiceRec.event('transcript', { text, live: !!outcome?.ok, asrMs: asrMs ?? null, fragment, afterBarge: !!bargeCtx, buffer: bufferRef.current.slice(0, 500) })
    const route = (r: string, extra: Record<string, unknown> = {}) => voiceRec.event('route', { r, text: text.slice(0, 300), ...extra })
    setError(null)
    // The first capture after a barge that turns out to be nothing, noise the
    // transcriber dressed up as words, or Neo's own voice off the speaker:
    // give the floor back so the parked reply resumes (readNextIfFree runs
    // when this utterance settles). Commands and pending answers still win.
    if (bargeCtx && !fragment && Date.now() - bargeCtx.at < BARGE_ECHO_WINDOW_MS) {
      const p = text ? parseUtterance(text) : null
      const isCommand = (!!p && p.kind !== 'append') || (!!text && !!parseCardCommand(text))
      const answering = !!pendingCardRef.current
        || (!!cursorRef.current && Date.now() - offeredAtRef.current < RESUME_ANSWER_MS)
      if (voiceRec.recording) {
        route('barge_echo_check', { isCommand, answering, echoOrNoise: isEchoOrNoise(text, bargeCtx.reading), reading: bargeCtx.reading.slice(0, 300), sinceBargeMs: Date.now() - bargeCtx.at })
      }
      if (!isCommand && !answering && isEchoOrNoise(text, bargeCtx.reading)) {
        floorRef.current = false
        return
      }
    }
    if (!text) return
    if (fragment) {
      const joined = [bufferRef.current, text].filter(Boolean).join(' ').trim()
      bufferRef.current = joined
      setBuffer(joined)
      return
    }
    // The answer to "Task N, …. Jump there?" comes first: it is the newest
    // question, and its "yes" must not be taken by an older one.
    if (onNavAnswerRef.current?.(text, { say, buffer: bufferRef.current })) {
      route('nav_answer')
      floorRef.current = false
      return
    }
    // An answer to "Want me to read the last message?" Anything that isn't a
    // clear yes/no closes the offer and is handled as usual (a message).
    if (readLastOfferRef.current && !pendingCardRef.current) {
      const open = Date.now() < readLastOfferRef.current
      readLastOfferRef.current = 0
      const ans = open
        ? (/^(?:(?:yes|yeah|sure|ok(?:ay)?),?\s+)?(?:please\s+)?read (?:it|that|them|me it)(?: please)?\s*[.!?]*$/i.test(text) ? 'yes' : parseConfirm(text))
        : null
      if (ans) {
        route('read_last_answer', { ans })
        if (ans === 'yes') readLast()
        else floorRef.current = false
        return
      }
    }
    // An answer to "Want me to pick up where I left off?"
    if (cursorRef.current && Date.now() - offeredAtRef.current < RESUME_ANSWER_MS && !pendingCardRef.current) {
      const ans = parseConfirm(text)
      if (ans) {
        route('resume_answer', { ans })
        offeredAtRef.current = 0
        if (ans === 'yes') resumeCursor()
        else {
          floorRef.current = false
          setCursor(null)
        }
        return
      }
    }
    // An answer to "Send X? Say yes to confirm."
    const pend = pendingCardRef.current
    if (pend) {
      pendingCardRef.current = null
      const ans = Date.now() < pend.expires ? parseConfirm(text) : null
      route('card_confirm', { ans, draft: pend.card.draftId, expired: Date.now() >= pend.expires })
      if (ans === 'yes') {
        floorRef.current = false
        runCardAction(pend.card, gen)
        return
      }
      if (ans === 'no') {
        floorRef.current = false
        cardVoice.ack(CANCELLED_ACK, 'now')
        return
      }
      // Anything else drops the pending action and is handled as usual.
    }
    // The card just read (or a dialog it opened): a pick, a field edit, a
    // confirm. Spoken commands ("stop", "repeat that") and a message in
    // progress are never taken for a card option (lib/cardVoice routeToCard).
    let cardPrefix: string | undefined
    if (routeToCard(text, bufferRef.current, cardVoice.state.pending != null)) {
      const cv = cardVoice.handle(text)
      route('card_voice', { consumed: cv.consumed, prefix: 'prefix' in cv ? cv.prefix ?? null : null })
      if (cv.consumed) {
        floorRef.current = false
        return
      }
      cardPrefix = cv.prefix
    }
    if (onVoiceCommandRef.current?.(text, { say, buffer: bufferRef.current })) {
      route('voice_command')
      floorRef.current = false
      return
    }
    if (onCardActionRef.current) {
      const cc = parseCardCommand(text)
      if (cc) {
        route('card_command', { cc })
        floorRef.current = false
        cardCommand(cc)
        return
      }
    }
    // The FAST LANE: nothing local took it, but it might be a jump ("can you
    // jump over to the task where we were doing voice mode"). Hold the words
    // — out of the buffer, and auto-send paused — until it answers (capped
    // in the hook). A jump never reaches the brain; anything else carries on.
    const jumped = await fastLaneStep(onVoiceIntentRef.current, text, { say, buffer: bufferRef.current }, intentHoldRef, route)
    if (gen !== genRef.current) return
    if (jumped) {
      floorRef.current = false
      return
    }
    const parsed: Utterance | null = parseUtterance(text)
    route('parsed', { kind: parsed?.kind ?? null })
    if (!parsed) return
    if (playbackCommand(parsed)) return
    // "continue" with nothing parked is just words to Neo.
    const utt = parsed.kind === 'resume' ? { kind: 'append' as const, text: parsed.text } : parsed
    if (utt.kind !== 'clear' && utt.kind !== 'send' && utt.kind !== 'append') return
    // Anything else that's real words is a NEW message: the cursor it cut off
    // stops resuming by itself while you talk, and picks up — from the
    // cursor, BEFORE anything newer — once your message is out and the floor
    // is free (Avery: "you spit out six paragraphs, I reply to
    // paragraph two, then I want you to resume from where you were in
    // paragraph two"). Only a parked reply gone stale is offered instead.
    if (cursorRef.current) {
      const c = cursorRef.current
      cursorRef.current = { ...c, auto: false, offer: false, afterSend: true, parkedAt: c.parkedAt ?? Date.now() }
    }
    if (utt.kind === 'clear') {
      bufferRef.current = ''
      setBuffer('')
      // Nothing left to say: hand the floor back (lib/floor promises this),
      // or a reply that arrived meanwhile would wait for a send that never comes.
      floorRef.current = false
      return
    }
    // A free-form edit of the focused card ("make it shorter") goes to the
    // model as a normal message, told which draft it is about.
    const said = cardPrefix && !bufferRef.current && utt.text ? cardPrefix + utt.text : utt.text
    const next = [bufferRef.current, said].filter(Boolean).join(' ').trim()
    bufferRef.current = next
    setBuffer(next)
    // A spoken addition: silence may auto-send again.
    if (utt.text) typedRef.current = false
    if (utt.kind === 'send' && !next && onCardActionRef.current) {
      // A bare "send it" with nothing to send means the card Neo just read
      // (an email card, for instance), not "tap Send".
      floorRef.current = false
      cardCommand({ kind: 'act', approve: false, bare: true })
      return
    }
    if (utt.kind === 'append' || !next) {
      // 'append' keeps the floor; a bare "send" with an empty buffer has
      // nothing to send, so it does too.
      return
    }
    finishSend(next, gen, asrMs)
  })(), [stop, finishSend, cardCommand, runCardAction, cardVoice, playbackCommand, resumeCursor, setCursor])

  const endUtterance = useCallback(() => {
    if (!activeRef.current) return
    const gen = genRef.current
    modeRef.current = 'idle'
    const endedAt = performance.now()
    voiceRec.event('utterance_end', { captureMs: Math.round(captureMsRef.current), silentMs: Math.round(silentMsRef.current), sawSpeech: sawSpeechRef.current, live: liveRef.current ? liveAll(liveRef.current.text()).slice(0, 500) : null })
    voiceRec.snapshot('utterance_end')
    setHearing(false)
    setState('transcribing')
    // Taken NOW: listen() below starts the next utterance's session.
    const session = liveRef.current
    liveRef.current = null
    // Only the capture right after a barge is judged against it.
    const bargeCtx = bargeCtxRef.current
    bargeCtxRef.current = null
    if (session) inflightRef.current = [...inflightRef.current, session]
    void stopCapture().then(blob => {
      if (gen !== genRef.current) return
      // Resume capturing the NEXT utterance right away — don't wait on the
      // transcribe-and-send round trip below. That dead air used to eat a
      // "send" said while the previous utterance was still uploading:
      // nothing was recording, so the word never reached the server at all,
      // and the only fix was saying it again.
      // Counted BEFORE listen(): the state flip it causes re-runs the
      // read-next check, which must already see this sentence in flight.
      const heard = !!blob || !!(session && liveAll(session.text()))
      if (heard) setPending(pendingUttRef.current += 1)
      listen()
      if (!heard) {
        session?.abort()
        inflightRef.current = inflightRef.current.filter(s => s !== session)
        refreshInterim()
        return
      }
      processQueueRef.current = processQueueRef.current
        .then(() => processUtterance(blob, session, gen, endedAt, false, bargeCtx))
        .finally(() => {
          if (session) {
            inflightRef.current = inflightRef.current.filter(s => s !== session)
            refreshInterim()
          }
          if (gen !== genRef.current) return
          setPending(pendingUttRef.current = Math.max(0, pendingUttRef.current - 1))
          // The hold may have just lifted (noise, "scratch that"): read
          // whatever arrived while we were waiting on them.
          readNextRef.current()
        })
    })
  }, [stopCapture, listen, processUtterance, refreshInterim])

  // A recording cut off by a mic failure (salvageCapture / a recorder whose
  // track died): transcribe it into the buffer, in order, holding the floor
  // while it's in flight like any other utterance. The next recorder carries
  // on with the rest of the sentence.
  const salvageUtterance = useCallback((blob: Blob | null, session: LiveSession | null) => {
    if (!activeRef.current || (!blob && !session)) {
      session?.abort()
      return
    }
    const gen = genRef.current
    setPending(pendingUttRef.current += 1)
    if (session) inflightRef.current = [...inflightRef.current, session]
    console.info('[mic] kept speech recorded before the failure; transcribing it')
    processQueueRef.current = processQueueRef.current
      .then(() => processUtterance(blob, session, gen, performance.now(), true))
      .finally(() => {
        if (session) {
          inflightRef.current = inflightRef.current.filter(x => x !== session)
          refreshInterim()
        }
        if (gen !== genRef.current) return
        setPending(pendingUttRef.current = Math.max(0, pendingUttRef.current - 1))
        readNextRef.current()
      })
  }, [processUtterance, refreshInterim])

  // Nothing said since capture resumed, but there's a buffered message that
  // never got an explicit "send" — silence this long means send it anyway.
  // The mic keeps listening: anything said right after
  // becomes the next utterance/message, same as after an explicit send.
  const autoSend = useCallback(() => {
    if (!activeRef.current) return
    setAutoSendCountdown(null)
    if (!bufferRef.current || typedRef.current) return
    voiceRec.event('auto_send', { captureMs: Math.round(captureMsRef.current) })
    finishSend(bufferRef.current, genRef.current)
  }, [finishSend])

  /** The composer's textarea, edited by hand while the mode is on. */
  const editBuffer = useCallback((text: string) => {
    if (!activeRef.current) return
    bufferRef.current = text
    setBuffer(text)
    typedRef.current = !!text.trim()
    // A keystroke cancels the auto-send ring now, not on the next frame.
    setAutoSendCountdown(null)
    if (!text.trim()) {
      // Emptied by hand = "scratch that": the floor goes back (lib/floor).
      floorRef.current = false
      readNextRef.current()
    }
  }, [])

  /** The composer's Send button while the mode is on. */
  const sendNow = useCallback(() => {
    if (!activeRef.current) return
    const text = bufferRef.current.trim()
    if (!text) return
    setAutoSendCountdown(null)
    finishSend(text, genRef.current)
  }, [finishSend])

  /* ------------------------------ the loop ---------------------------- */

  /** One analyser frame. Split from the pump so the loop itself stays a plain
   *  self-scheduling function declaration. */
  /** May this parsed utterance skip the normal path? Only playback steering,
   *  and never while a card is waiting on an answer (a "yes"/"no" confirm or
   *  a focused card's own "Skip" button go through the card path). */
  const fastCommandOk = useCallback((u: Utterance): boolean => {
    if (!isFastKind(u.kind)) return false
    if (pendingCardRef.current || cardVoice.state.pending != null) return false
    if (u.kind === 'skip' && cardVoice.state.focus) return false
    if (u.kind === 'resume' && !cursorRef.current) return false
    return true
  }, [cardVoice])

  const fastCommand = useCallback((u: Utterance) => {
    if (!activeRef.current) return
    console.info(`[voice] fast command: ${u.kind}`)
    voiceRec.event('fast_command', { kind: u.kind, live: liveRef.current ? liveAll(liveRef.current.text()).slice(0, 200) : null })
    // The take IS the command: drop its audio and live words.
    discardCapture()
    setHearing(false)
    sawSpeechRef.current = false
    playbackCommand(u)
    if (activeRef.current && modeRef.current === 'idle') listen()
  }, [discardCapture, playbackCommand, listen])

  const frameStep = useCallback((dt: number) => {
    const a = analyserRef.current
    const buf = pcmRef.current
    const now = performance.now()
    if (!a || !buf) return
    a.getByteTimeDomainData(buf)
    let sum = 0
    for (let i = 0; i < buf.length; i++) {
      const v = (buf[i] - 128) / 128
      sum += v * v
    }
    const rms = Math.sqrt(sum / buf.length)
    // Not while Neo is talking: iOS voice processing can duck the mic to
    // nothing under its own playback.
    supRef.current?.noteZeros(modeRef.current === 'barge' ? null : analyserAllZero(a, zeroBufRef.current))
    if (document.visibilityState === 'visible') setMicLevel(rms, now)
    // The room is learned only while Neo is quiet.
    if (modeRef.current !== 'barge') stepAmbient(ambientRef.current, rms, dt)

    if (modeRef.current === 'barge') {
      const stream = streamRef.current
      if (stream) prerollRef.current.tick(now, () => newRecorder(stream))
      const tripped = stepBargeGate(bargeGateRef.current, rms, dt)
      if (voiceRec.recording) {
        for (const e of voiceRec.bargeTrace.feed(bargeGateRef.current, rms, tripped, now, ambientRef.current.level)) {
          voiceRec.event(e.type, { ...e, playing: !!audioRef.current && !audioRef.current.paused })
        }
      }
      if (tripped) {
        modeRef.current = 'idle'
        handlersRef.current?.bargeIn()
        voiceUserSpeech()
      }
      return
    }

    if (modeRef.current === 'utterance') {
      captureMsRef.current += dt
      const now = performance.now()
      const quietBefore = now - lastVoiceAtRef.current
      if (rms > speechRms(ambientRef.current)) {
        lastVoiceAtRef.current = now
        if (!sawSpeechRef.current && voiceRec.recording) {
          voiceRec.event('speech_start', { rms: Math.round(rms * 10_000) / 10_000, ambient: ambientRef.current.level, captureMs: Math.round(captureMsRef.current) })
        }
        if (!sawSpeechRef.current) setHearing(true)
        if (!sawSpeechRef.current) voiceUserSpeech()
        sawSpeechRef.current = true
        silentMsRef.current = 0
        if (!liveRef.current) handlersRef.current?.openLiveFor()
      } else if (rms < silenceRms(ambientRef.current) && sawSpeechRef.current) {
        silentMsRef.current += dt
      }
      // A reply held back by the quiet rule gets nothing else to wake it:
      // read it the frame the quiet window is reached.
      const quietNow = now - lastVoiceAtRef.current
      if (quietBefore < QUIET_BEFORE_SPEAKING_MS && quietNow >= QUIET_BEFORE_SPEAKING_MS) {
        readNextRef.current()
        if (modeRef.current !== 'utterance') return
      }
      // FAST COMMANDS (lib/readCursor): "next", "stop", "next paragraph",
      // "continue" act the moment the live transcript shows them and a short
      // pause follows — not after the full end-of-utterance silence plus the
      // transcript round trip (Avery: "it takes way too long").
      if (sawSpeechRef.current && liveRef.current && silentMsRef.current >= FAST_COMMAND_SILENCE_MS
          && silentMsRef.current < END_SILENCE_MS) {
        const said = liveAll(liveRef.current.text()).trim()
        const u = said && said.length <= 60 ? parseUtterance(said) : null
        if (u && fastCommandOk(u)) {
          modeRef.current = 'idle'
          handlersRef.current?.fastCommand(u)
          return
        }
      }
      if (sawSpeechRef.current && silentMsRef.current >= END_SILENCE_MS) {
        modeRef.current = 'idle'
        handlersRef.current?.endUtterance()
        return
      }
      if (sawSpeechRef.current && captureMsRef.current >= MAX_UTTERANCE_MS) {
        modeRef.current = 'idle'
        handlersRef.current?.endUtterance()
        return
      }
      if (!sawSpeechRef.current && bufferRef.current && !typedRef.current && !intentHoldRef.current
          && captureMsRef.current >= AUTO_SEND_SILENCE_MS) {
        // Nothing said since listening resumed, but there's a buffered
        // message sitting on an explicit "send" that may never come —
        // silence this long means send it anyway.
        modeRef.current = 'idle'
        handlersRef.current?.autoSend()
        return
      }
      if (!sawSpeechRef.current && captureMsRef.current >= IDLE_RECYCLE_MS) {
        // Silence only: throw the clip away and start a fresh one.
        discardCapture()
        startCapture()
      }
    }
  }, [discardCapture, startCapture, fastCommandOk])

  // Every frame: step the machine, then publish the auto-send countdown for
  // the Send button's ring (lib/autoSendCountdown). Same condition the loop
  // auto-sends on, so the ring is full exactly when the send fires; new
  // speech, a keystroke or Neo starting to read disarm it.
  const onFrame = useCallback((dt: number) => {
    frameStep(dt)
    const armed = countdownArmed({
      active: activeRef.current,
      capturing: modeRef.current === 'utterance',
      sawSpeech: sawSpeechRef.current,
      buffer: bufferRef.current,
      typed: typedRef.current || intentHoldRef.current,
    })
    setAutoSendCountdown(nextCountdown(
      getAutoSendCountdown(), armed, performance.now(), captureMsRef.current, AUTO_SEND_SILENCE_MS,
    ))
  }, [frameStep])

  // One supervisor tick (lib/micSupervisor): read the hardware, show the
  // truth, and run the heal it asks for. Ticked every CHECK_EVERY_MS by its own
  // interval (not the frame pump, so a dead pump is caught too) and at once on
  // every hardware event.
  const lastMicKeyRef = useRef('')
  const supervise = useCallback(() => {
    const sup = supRef.current
    if (!sup) return
    const track = streamRef.current?.getAudioTracks()[0] ?? null
    const ctx = ctxRef.current
    const rec = recRef.current
    const r = sup.tick({
      on: activeRef.current,
      owner: micOwner(),
      hidden: document.visibilityState !== 'visible',
      track: track ? { readyState: track.readyState, muted: track.muted, enabled: track.enabled } : null,
      ctxState: ctx?.state ?? null,
      ctxTime: ctx ? ctx.currentTime : null,
      pumpAt: pumpAtRef.current,
      wantsCapture: modeRef.current === 'utterance',
      capturing: !!rec && rec.state === 'recording',
    })
    if (!activeRef.current) return
    const st = toMicStatus(r.view)
    const key = JSON.stringify(st)
    // The recorder follows whatever stream hands-free owns right now (a heal
    // or a thread switch replaces it) — never a getUserMedia of its own.
    voiceRec.syncMic(streamRef.current)
    if (key !== lastMicKeyRef.current) {
      lastMicKeyRef.current = key
      voiceRec.event('mic_status', { status: st, track: track ? { readyState: track.readyState, muted: track.muted, enabled: track.enabled } : null, ctx: ctx?.state ?? null })
      setMicStatus(st)
      if (!st?.live) resetMicLevel()
    }
    if (r.action) healRef.current(r.action.action, r.action.token)
  }, [])
  const pokeMic = useCallback(() => superviseRef.current(), [])

  // A TIMER, not requestAnimationFrame: rAF freezes the moment the tab is
  // backgrounded, which silently killed listening when you switched away
  // ("keep listening when screen is closed"). A 50ms
  // timeout pump keeps the gate running in a hidden tab — Chrome exempts
  // pages holding a live mic from aggressive timer throttling — and 20Hz is
  // plenty for ms-accumulated VAD thresholds.
  const startLoop = useCallback(() => {
    if (loopTimerRef.current != null) return
    pumpAtRef.current = performance.now()
    let last = 0
    function pump() {
      const ts = performance.now()
      pumpAtRef.current = ts
      const dt = last ? Math.min(250, ts - last) : 0
      last = ts
      if (dt) frameRef.current(dt)
      // 20ms while Neo is talking so a talk-over stops it fast (Avery:
      // "set a threshold of twenty milliseconds"); 50ms otherwise.
      loopTimerRef.current = window.setTimeout(pump, modeRef.current === 'barge' ? 20 : 50)
    }
    loopTimerRef.current = window.setTimeout(pump, 50)
  }, [])



  /* -------------------------------- mic ------------------------------- */

  /** Drops just the mic half of a session (recorder, stream, AudioContext),
   *  leaving playback, the buffer and the session itself alone. */
  const releaseMic = useCallback(() => {
    salvageCapture()
    discardCapture()
    streamRef.current?.getTracks().forEach(t => t.stop())
    streamRef.current = null
    ctxRef.current?.close().catch(() => {})
    ctxRef.current = null
    analyserRef.current = null
    pcmRef.current = null
  }, [salvageCapture, discardCapture])

  /** Opens the mic + analyser for session `gen`. Resolves false if the mic
   *  was refused (or the session moved on). Called from `begin` inside the
   *  tap, and again by `heal` (lib/micSupervisor) whenever the supervisor finds a dead
   *  mic. Neo cancellation is what makes an open mic during playback
   *  workable at all on a laptop speaker. */
  const acquireMic = useCallback((gen: number): Promise<boolean> => {
    const seq = ++micSeqRef.current
    // Superseded (a newer open, a new session) or the record button took the
    // mic meanwhile: this stream must not be installed.
    const stale = () => gen !== genRef.current || seq !== micSeqRef.current || micOwner() === 'recorder'
    micErrRef.current = null
    // Arriving from a voice thread switch: adopt the mic the last thread's
    // session handed over (lib/voiceCarry) — no gesture needed, none asked.
    const carried = takeCarriedMic()
    const md = navigator.mediaDevices
    if (!carried && !md?.getUserMedia) {
      micErrRef.current = 'NotSupportedError'
      return Promise.resolve(false)
    }
    return (carried
      ? Promise.resolve(carried.stream)
      : md.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        }))
      .then(stream => {
        if (stale()) {
          if (carried?.ctx) carried.ctx.close().catch(() => {})
          stream.getTracks().forEach(t => t.stop())
          return false
        }
        // A heal can land here while an older stream is still installed.
        streamRef.current?.getTracks().forEach(t => t.stop())
        ctxRef.current?.close().catch(() => {})
        streamRef.current = stream
        const AC: typeof AudioContext =
          window.AudioContext ||
          (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext
        const ac = carried?.ctx ?? new AC()
        ctxRef.current = ac
        // Not awaited: a resume that never settles (iOS outside a gesture)
        // used to hold the whole rebuild for 1.5s. A context still asleep is
        // the supervisor's 'ctx-suspended' fault: it keeps resuming it and
        // asks for a tap if iOS insists.
        ac.resume().catch(() => {})
        // Hardware changes nobody else tells us about: another app taking the
        // audio (context 'interrupted', track muted), unplug / revoke (ended).
        const track = stream.getAudioTracks()[0]
        track?.addEventListener('ended', pokeMic)
        track?.addEventListener('mute', pokeMic)
        track?.addEventListener('unmute', pokeMic)
        ac.addEventListener?.('statechange', pokeMic)
        // An interruption (a call, Siri, CarPlay grabbing the route) leaves
        // the OUTPUT element on a dead route too: rebuild it when it ends.
        let wasInterrupted = false
        ac.addEventListener?.('statechange', () => {
          const st = ac.state as string
          voiceRec.event('audio_route', { ev: 'ctx_state', state: st, session: audioSessionType() })
          if (st === 'interrupted') wasInterrupted = true
          else if (st === 'running' && wasInterrupted) {
            wasInterrupted = false
            refreshOutputRef.current('interruption')
          }
        })
        supRef.current?.opened(ac.currentTime)
        prerollRef.current.reset()
        const src = ac.createMediaStreamSource(stream)
        const an = ac.createAnalyser()
        an.fftSize = 256
        src.connect(an)
        analyserRef.current = an
        pcmRef.current = new Uint8Array(new ArrayBuffer(an.frequencyBinCount))
        setMic(true)
        voiceRec.event('mic_open', { carried: !!carried, label: track?.label ?? '', settings: track?.getSettings?.() ?? null })
        voiceRec.syncMic(stream)
        // A RE-acquire (not the session's first open) is what broke the
        // output element in the recorder (NotSupportedError on the plain-wav
        // chime right after it): give playback a fresh pipeline now.
        if (micOpensRef.current++ > 0) refreshOutputRef.current('mic_reacquire')
        startLoop()
        // If reading already finished (or failed) while permission was still
        // pending, we parked speak-only. The mic is here now, so take the
        // floor rather than sitting mute until the next reply.
        if ((stateRef.current === 'waiting' || parkedForMicRef.current) && !recRef.current) {
          handlersRef.current?.listen()
        }
        pokeMic()
        return true
      })
      .catch((e: unknown) => {
        if (stale()) return false
        // Kept for the supervisor: NotAllowedError means "needs a tap".
        micErrRef.current = e instanceof DOMException ? e.name : 'error'
        voiceRec.event('mic_open_failed', { error: micErrRef.current, message: String((e as Error)?.message ?? e).slice(0, 200) })
        setMic(false)
        return false
      })
  }, [startLoop, pokeMic])

  /** Runs one heal the supervisor asked for, and reports back. Never decides
   *  WHETHER to heal — lib/micSupervisor owns that (and its tests). */
  const heal = useCallback((action: HealAction, token: number) => {
    const sup = supRef.current
    if (!sup || !activeRef.current) return
    const gen = genRef.current
    voiceRec.event('mic_heal', { action, token })
    const settle = (ok: boolean, err?: string | null) => {
      voiceRec.event('mic_heal_result', { action, token, ok, err: err ?? null })
      if (gen === genRef.current) sup.settle(token, ok, err ?? undefined)
    }
    switch (action) {
      case 'resume-ctx': {
        const ctx = ctxRef.current
        if (!ctx) return settle(false, 'no-context')
        void Promise.race([
          ctx.resume().catch(() => {}),
          new Promise(r => window.setTimeout(r, 500)),
        ]).then(() => settle(ctx.state === 'running', ctx.state))
        return
      }
      case 'enable-track': {
        const track = streamRef.current?.getAudioTracks()[0]
        if (track) track.enabled = true
        return settle(!!track)
      }
      case 'restart-loop':
        if (loopTimerRef.current != null) clearTimeout(loopTimerRef.current)
        loopTimerRef.current = null
        startLoop()
        return settle(true)
      case 'restart-capture':
        if (modeRef.current === 'utterance') startCapture()
        return settle(!!recRef.current)
      case 'reacquire':
        // Keeps what was being said (salvageCapture), drops the dead graph,
        // opens a new one. Capture resumes on the next tick if an utterance
        // wants it ('capture-stopped'), or via listen() from 'waiting'.
        releaseMic()
        void acquireMic(gen).then(ok => settle(ok, ok ? null : micErrRef.current))
    }
  }, [startLoop, startCapture, releaseMic, acquireMic])

  /* ------------------------------- start ------------------------------ */

  const begin = useCallback(
    (id: string | null, opts?: { carried?: boolean; baseline?: readonly Speakable[] }) => {
      // Jumping hands-free to another message mid-session: the old session
      // owns a live mic stream + AudioContext, so drop them rather than
      // orphaning them behind the new ones. It also owns a CALL — end that
      // too, or the restart leaks an envelope nobody will ever hang up.
      if (activeRef.current) {
        teardown()
        onSessionEndRef.current?.('user')
      }
      // One mic, one owner: a composer recording in progress is stopped and
      // transcribed into the composer (nothing said is lost) BEFORE we open
      // ours; tapping record later ends hands-free the same way (lib/micOwner).
      claimMic('handsfree', () => stopRef.current(), instanceRef.current)
      // Native shell only: other apps' audio ducks instead of stopping while
      // hands-free is on. No-op on the PWA.
      void handsFreeAudio(nativeAudioLog).hold('duck')
      audioBlockedRef.current = false
      supRef.current?.reset()
      lastMicKeyRef.current = ''
      setMicStatus({ live: false, reason: 'connecting' })
      const gen = ++genRef.current
      activeRef.current = true
      floorRef.current = false
      pendingUttRef.current = 0
      setPending(0)
      setHearing(false)
      setError(null)
      bufferRef.current = ''
      setBuffer('')
      typedRef.current = false
      setStateNow('starting')
      setCurrentId(id)
      sentAtRef.current = null
      onSessionStartRef.current?.()
      // Opt-in only: the server says whether this account records.
      void voiceRec.begin({ start: id === null ? 'listen' : 'read', item: id, ...(opts?.carried ? { carried: true } : {}) })

      // Keep the screen awake for the session — released in teardown.
      void acquireWakeLock()

      // Unlock the audio element INSIDE this tap (iOS) — everything after the
      // awaits below runs outside the gesture. When the session was started
      // from somewhere else entirely ("call Neo" on the home screen, which
      // had to mint a thread and navigate first), that tap parked an already
      // unlocked element for us; adopt it, or Neo would be mute until the
      // user tapped again. See lib/audioUnlock.
      //
      // A TAPPED start (not a carried jump) gets a BRAND NEW element whenever
      // it can: the old one survives stop(), and after a route change (CarPlay
      // app switch) it kept "playing" (clock advancing, ctx
      // running) to a dead route. Stop/Start reused it, so only quitting the
      // app brought Neo's voice back. A new element made inside this tap is
      // unlocked by it, so nothing is lost. Without a live gesture (an
      // auto-start on mount with no parked element) keep the old one: it is
      // the only element iOS will still let play.
      const adopted = takeAudioGesture()
      const prev = audioRef.current
      if (adopted) {
        if (prev && prev !== adopted) resetAudioElement(prev)
        audioRef.current = adopted
      } else if (!opts?.carried && (!prev || inUserGesture())) {
        if (prev) {
          resetAudioElement(prev)
          voiceRec.event('audio_heal', { why: 'start', action: 'new_element', attempt: 0 })
        }
        const fresh = new Audio(SILENT_SRC)
        try { fresh.setAttribute('playsinline', '') } catch { /* ignore */ }
        audioRef.current = fresh
      }
      if (!audioRef.current) audioRef.current = new Audio(SILENT_SRC)
      // A RE-start reuses the element, which still holds the last reply that
      // stop() merely paused. play() on it RESUMED that reply mid-sentence
      // while the engine sat in listen mode, where barge-in isn't armed, so
      // Neo read straight over you (Avery: "it just kept reading
      // under me"). Point it at silence first: unlockSrc decides.
      const el = audioRef.current
      const src = unlockSrc(el.currentSrc || el.src, SILENT_SRC)
      if (src !== null) el.src = src
      el.onended = null
      el.onpause = null
      playTokenRef.current++
      micOpensRef.current = 0
      audioHealRef.current = { key: '', n: 0 }
      // A CARRIED start (a thread jump) has no gesture to claim — the element
      // was unlocked by the tap that began the session. Playing the silent
      // clip here only raced the first real read on the same element (the
      // 'unlock' AbortError logged on arrival in 2294).
      // The "sent" chime rides the mic's own AudioContext; only warm its
      // bytes here — no second media element racing this one (lib/sentChime).
      primeSentChime({ context: false, element: false })
      if (opts?.carried) voiceRec.event('unlock_skipped', { why: 'carried' })
      else el.play().catch((e: unknown) => voiceRec.event('play_rejected', { what: 'unlock', name: (e as Error)?.name ?? '' }))

      // Start here: everything above this message is treated as already read.
      // id === null is LISTEN-FIRST (the header toggle): the whole backlog is
      // already read, you have the floor immediately; new replies still speak.
      spokenRef.current = new Set()
      // The caller's view of the thread when it has one (an arrival hands in
      // the items it rendered with): itemsRef is only published after render.
      const list = opts?.baseline ?? itemsRef.current
      const at = id === null ? list.length : list.findIndex(it => it.id === id)
      for (let i = 0; i < (at < 0 ? list.length : at); i++) spokenRef.current.add(list[i].id)
      const first = id === null ? undefined : at >= 0 ? list[at] : list[list.length - 1]

      // Mic in the same gesture (see acquireMic). Counted as the supervisor's
      // first attempt; if it fails, the supervisor keeps retrying.
      const token = supRef.current?.begin('reacquire') ?? 0
      void acquireMic(gen).then(ok => {
        if (gen !== genRef.current) return
        supRef.current?.settle(token, ok, ok ? undefined : micErrRef.current ?? undefined)
        superviseRef.current()
      })

      // The opening move. If the handlers aren't published yet (a caller that
      // beat the provider's own effects), PARK it: the publish runs it. A
      // dropped opening is exactly the "Starting… forever, live mic, nothing
      // transcribed" session.
      const h = handlersRef.current
      if (!h) {
        openingRef.current = { gen, first: first ?? null }
        voiceRec.event('opening_parked', { read: !!first })
      } else if (first) h.speak(first)
      else h.listen()
    },
    [teardown, acquireWakeLock, acquireMic, setStateNow],
  )

  const start = useCallback((id: string) => begin(id), [begin])
  const startListening = useCallback(() => begin(null), [begin])
  // Arriving by a carried jump (VoiceThreadBridge): listen-first with THIS
  // render's items as the baseline — every message already in the thread is
  // heard — and no unlock play (see begin).
  const arrive = useCallback(() => begin(null, { carried: true, baseline: items }), [begin, items])

  // The thread's items are published in the LAYOUT phase: a child's passive
  // effect (VoiceThreadBridge starting a session on arrival) runs before this
  // provider's passive effects, and used to see the PREVIOUS (empty) list —
  // so nothing was marked heard and the backlog's oldest message was read.
  useLayoutEffect(() => {
    itemsRef.current = items
  })

  // Published AFTER render (never written during it): the engine loop and every
  // async continuation reach the engine through these, so they always call the
  // current closure without the loop itself re-subscribing.
  // LAYOUT phase, not passive: a child that starts the session from its own
  // MOUNT effect (CallAutoStart, "call Neo" from the task list into a freshly
  // minted thread) runs its passive effect BEFORE this provider's. With a
  // passive publish it found handlersRef null, begin()'s listen() was a no-op,
  // and the session sat on "Hands-free · Starting…" with a live mic that
  // nothing transcribed. Layout effects all run
  // before any passive effect, so the handlers are always there first.
  useLayoutEffect(() => {
    handlersRef.current = { speak, advance, listen, bargeIn, endUtterance, autoSend, openLiveFor, fastCommand }
    onSendRef.current = onSend
    cardsRef.current = cards ?? []
    onCardActionRef.current = onCardAction
    onVoiceCommandRef.current = onVoiceCommand
    onNavAnswerRef.current = onNavAnswer
    onVoiceIntentRef.current = onVoiceIntent
    onSessionStartRef.current = onSessionStart
    onSessionEndRef.current = onSessionEnd
    onReplyHeardRef.current = onReplyHeard
    frameRef.current = onFrame
    superviseRef.current = supervise
    healRef.current = heal
    salvageRef.current = salvageUtterance
    stateRef.current = state
    // A session that started before these existed: run its opening now.
    const open = openingRef.current
    if (open) {
      openingRef.current = null
      if (open.gen === genRef.current && activeRef.current) {
        voiceRec.event('opening_resumed', { read: !!open.first })
        if (open.first) speak(open.first)
        else listen()
      }
    }
  })

  // Coming back to the app (unlock, app switch, tab switch) and hardware
  // changes (AirPods in/out): tick the supervisor NOW. iOS hands the page back
  // with the mic dead and nothing to tell us; the supervisor sees it on this
  // tick and starts healing within the same frame — no tap, no grace delay.
  // Keeping the mic alive with the screen OFF isn't possible in a home-screen
  // web app on iOS: the page itself is frozen then (the native app).
  useEffect(() => {
    let hiddenAt = 0
    const onHide = (e: Event) => {
      if (!activeRef.current) return
      if (e.type === 'pagehide' || document.visibilityState === 'hidden') {
        if (!hiddenAt) hiddenAt = Date.now()
        voiceRec.event('audio_route', { ev: e.type, vis: document.visibilityState, session: audioSessionType() })
      }
    }
    const onReturn = (e?: Event) => {
      if (document.visibilityState !== 'visible' || !activeRef.current) return
      if (hiddenAt) {
        const awayMs = Date.now() - hiddenAt
        hiddenAt = 0
        voiceRec.event('audio_route', { ev: e?.type ?? 'visible', vis: 'visible', awayMs, session: audioSessionType() })
        // Back from the background: the route may have moved under an idle
        // element; give the next read a fresh pipeline.
        refreshOutputRef.current('background', true)
      }
      // A reply that couldn't play (audio held by another app) gets another go.
      if (audioBlockedRef.current) {
        audioBlockedRef.current = false
        readNextRef.current()
      }
      // Wake locks auto-release when the page hides; take it back.
      if (!wakeLockRef.current) void acquireWakeLock()
      superviseRef.current()
    }
    const onDevices = () => {
      if (!activeRef.current) return
      voiceRec.event('audio_route', { ev: 'devicechange', session: audioSessionType() })
      superviseRef.current()
    }
    const md = navigator.mediaDevices
    document.addEventListener('visibilitychange', onHide)
    window.addEventListener('pagehide', onHide)
    document.addEventListener('visibilitychange', onReturn)
    window.addEventListener('pageshow', onReturn)
    window.addEventListener('focus', onReturn)
    md?.addEventListener?.('devicechange', onDevices)
    return () => {
      md?.removeEventListener?.('devicechange', onDevices)
      document.removeEventListener('visibilitychange', onHide)
      window.removeEventListener('pagehide', onHide)
      document.removeEventListener('visibilitychange', onReturn)
      window.removeEventListener('pageshow', onReturn)
      window.removeEventListener('focus', onReturn)
    }
  }, [acquireWakeLock])

  // The supervisor's own clock: every CHECK_EVERY_MS while the mode is on, in
  // every engine state (listening, speaking, barge, processing).
  const on = state !== 'off'
  useEffect(() => {
    if (!on) return
    const id = window.setInterval(() => superviseRef.current(), CHECK_EVERY_MS)
    return () => window.clearInterval(id)
  }, [on])

  /** A tap while the browser wants a gesture. Runs INSIDE the tap: iOS only
   *  lets a context resume / audio play / the mic reopen from one. */
  const resume = useCallback(() => {
    if (!activeRef.current) return
    void ctxRef.current?.resume().catch(() => {})
    const el = audioRef.current
    if (audioBlockedRef.current && el) {
      // Claim playback inside the gesture with a BRAND NEW element: the old
      // one may be the broken pipeline that put us here ("Tap to hear"), and
      // only a tap may unlock a fresh one on iOS. The reply itself follows.
      let next: HTMLAudioElement = el
      try {
        next = new Audio()
        next.setAttribute('playsinline', '')
      } catch { next = el }
      if (next !== el) resetAudioElement(el)
      playTokenRef.current++
      next.onended = null
      next.onpause = null
      next.src = SILENT_SRC
      next.play().catch(() => {})
      audioRef.current = next
      audioHealRef.current = { key: '', n: 0 }
      voiceRec.event('audio_heal', { why: 'tap', action: next !== el ? 'new_element' : 'reuse', attempt: 0 })
    }
    audioBlockedRef.current = false
    setError(null)
    // Retry now, synchronously, so a getUserMedia it starts is in the gesture.
    supRef.current?.gesture()
    superviseRef.current()
    readNextRef.current()
  }, [])
  useEffect(() => { resumeRef.current = resume }, [resume])

  // The browser wants a gesture: the NEXT touch ANYWHERE on the page is it,
  // not one particular button. pointerdown is first, but iOS only counts
  // touchend/click as activation for audio, so all three (until it heals).
  const needsTap = !!micStatus && !micStatus.live && !!micStatus.needsTap
  useEffect(() => {
    if (!needsTap) return
    const onTap = () => resumeRef.current()
    const opts = { capture: true, passive: true } as const
    for (const ev of ['pointerdown', 'touchend', 'click'] as const) document.addEventListener(ev, onTap, opts)
    return () => {
      for (const ev of ['pointerdown', 'touchend', 'click'] as const) document.removeEventListener(ev, onTap, opts)
    }
  }, [needsTap])

  /* -------- a reply landed: read it without being asked ---------------- */
  const readNextIfFree = useCallback(() => {
    if (!activeRef.current) return
    if (audioBlockedRef.current) return
    const st = stateRef.current
    if (st !== 'waiting' && st !== 'listening') return
    const floor = {
      speaking: sawSpeechRef.current,
      interrupted: floorRef.current,
      pendingUtterances: pendingUttRef.current,
      buffer: bufferRef.current,
      quietMs: performance.now() - lastVoiceAtRef.current,
    }
    // An interruption that produced no words was noise: give the floor back,
    // or the reply it cut off waits for a send that never comes (lib/floor).
    if (bargeWasNoise(floor)) {
      floorRef.current = false
      floor.interrupted = false
    }
    // The order lives in lib/readQueue (pickNextRead): nothing while they
    // hold the floor; a queued card-action ack (it answers something they
    // did); a reply parked by noise OR by their interjection — it was
    // mid-sentence, so it goes before anything newer (Neo's progress lines,
    // its answer to the interjection); then unread replies/alerts; and only
    // for a parked reply gone stale, the spoken "pick up where I left off?".
    const q = ackQueueRef.current
    while (q.length && Date.now() - q[0].at > ACK_STALE_MS) q.shift()
    const parked = cursorRef.current
    const pick = pickNextRead({
      hasAck: ackQueueRef.current.length > 0, parked, items: itemsRef.current,
      spoken: spokenRef.current, floor, now: Date.now(),
      navigatedAway: !!parked && !parked.item.id.startsWith('voice-') && !itemsRef.current.some(it => it.id === parked.item.id),
    })
    if (!pick) return
    discardCapture()
    if (pick.kind === 'ack') {
      const ack = popAck(ackQueueRef.current)
      if (ack) handlersRef.current?.speak({ id: `voice-say-ack-${nextId(sayIdRef)}`, text: ack })
      return
    }
    if (pick.kind === 'resume') {
      resumeCursor(undefined, pick.why)
      return
    }
    if (pick.kind === 'item') {
      handlersRef.current?.speak(pick.item)
      return
    }
    // Caught up and the parked reply is old: offer it back, once. "Continue"
    // / "yes" resumes it; the Resume button stays either way.
    if (parked) {
      setCursor({ ...parked, offer: false, afterSend: false })
      offeredAtRef.current = Date.now()
      handlersRef.current?.speak({ id: `voice-say-resume-${nextId(sayIdRef)}`, text: RESUME_OFFER })
    }
  }, [discardCapture, resumeCursor, setCursor])
  useEffect(() => { readNextRef.current = readNextIfFree }, [readNextIfFree])

  useEffect(() => {
    readNextIfFree()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [items, state])

  /* -------- mark the item being read, and keep it on screen ------------ */
  useEffect(() => {
    if (!currentId) return
    const el = document.querySelector(`[data-mid="${CSS.escape(currentId)}"]`)
    if (!el) return
    el.classList.add('handsfree-now')
    el.scrollIntoView({ block: 'center', behavior: 'smooth' })
    return () => el.classList.remove('handsfree-now')
    // `items` is in the deps so the marker is re-applied if the thread
    // re-renders the row out from under it.
  }, [currentId, items])

  /* -------- the cursor on screen: the paragraph being read / parked ----- */
  const markItem = reading?.itemId ?? (state !== 'off' ? cursorView?.item.id : undefined)
  const markText = reading?.text ?? cursorView?.segs[cursorView.para]
  const markCls = reading ? 'handsfree-para-now' : 'handsfree-para-cursor'
  // Parked on a word: that word gets the paused highlight, and the marker
  // under the paragraph names it ("Paused at “reach” · say continue").
  const pausedWord = !reading && state !== 'off' && cursorView?.words && cursorView.word != null ? cursorView.word : null
  useEffect(() => {
    if (!markItem || !markText) return
    const row = document.querySelector(`[data-mid="${CSS.escape(markItem)}"]`)
    if (!row) return
    const blocks = rowBlocks(row)
    const i = blockForParagraph(blocks.map(b => b.textContent || ''), markText)
    if (i < 0) return
    const el = blocks[i]
    el.classList.add(markCls)
    // Into view without fighting the person's own scroll (lib/wordCursor);
    // the word cursor takes over from here once words are sounding.
    if (markCls === 'handsfree-para-now') keepInView(el, lastUserScrollAtRef.current)
    let pausedEl: HTMLElement | null = null
    const words = cursorView?.words
    if (pausedWord != null && words && cursorView) {
      const wm = mapParagraph(markItem, markText, words.map(w => w.norm))
      const range = wm ? rangeFor(wm, pausedWord) : null
      if (range) {
        paintWord('handsfree-word-paused', range)
        pausedEl = wm!.block
        pausedEl.setAttribute('data-paused-word', (range.toString() || '').replace(/[^\p{L}\p{N}'’-]+$/u, ''))
      }
    }
    return () => {
      el.classList.remove(markCls)
      paintWord('handsfree-word-paused', null)
      pausedEl?.removeAttribute('data-paused-word')
    }
  }, [markItem, markText, markCls, items, pausedWord, cursorView])

  // The word cursor leaves no trace once reading stops.
  useEffect(() => {
    if (!reading) paintWord('handsfree-word', null)
  }, [reading])

  // The person's own scrolling: auto-scroll stands down for a few seconds
  // after any of these (programmatic scrolls fire none of them).
  const isOff = state === 'off'
  useEffect(() => {
    if (isOff) return
    const mark = () => { lastUserScrollAtRef.current = performance.now() }
    const onKey = (e: KeyboardEvent) => {
      if (['PageUp', 'PageDown', 'ArrowUp', 'ArrowDown', 'Home', 'End', ' '].includes(e.key)) mark()
    }
    const opts = { capture: true, passive: true } as const
    window.addEventListener('wheel', mark, opts)
    window.addEventListener('touchmove', mark, opts)
    window.addEventListener('keydown', onKey, opts)
    return () => {
      window.removeEventListener('wheel', mark, opts)
      window.removeEventListener('touchmove', mark, opts)
      window.removeEventListener('keydown', onKey, opts)
    }
  }, [isOff])

  const resumeReading = useCallback(() => {
    if (!activeRef.current || !cursorRef.current) return
    // A tap is a gesture: wake audio inside it, then read on.
    void ctxRef.current?.resume().catch(() => {})
    audioBlockedRef.current = false
    setError(null)
    discardCapture()
    resumeCursor()
  }, [discardCapture, resumeCursor])

  const value: HandsFree = {
    active: state !== 'off',
    state,
    currentId,
    buffer,
    interim,
    hearing,
    pending,
    liveDegraded: liveDegraded(),
    editBuffer,
    sendNow,
    handoff,
    mic,
    error,
    micStatus,
    recording,
    resume,
    start,
    startListening,
    arrive,
    offerReadLast,
    stop,
    reading: reading ? { itemId: reading.itemId, para: reading.para, total: reading.total } : null,
    cursor: cursorView ? {
      itemId: cursorView.item.id, para: cursorView.para, total: cursorView.segs.length,
      word: cursorView.words && cursorView.word != null ? cursorView.words[cursorView.word]?.text.replace(/[^\p{L}\p{N}'’-]+$/u, '') : undefined,
    } : null,
    resumeReading,
  }
  return <HandsFreeContext.Provider value={value}>{children}</HandsFreeContext.Provider>
}
