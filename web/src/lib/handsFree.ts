import { createContext, useContext } from 'react'
import type { MicStatus } from './micState'

/**
 * The hands-free session's shape and the hook that reads it. Separate from the
 * provider component so that consumers (SpeakButton, the status bar) import a
 * hook from a module that exports no components — the React Fast Refresh rule,
 * and also the honest layering: this is state, the provider is the machine.
 *
 * See components/HandsFreeProvider for what the states mean and how they move.
 */

export type HandsFreeState =
  | 'off'
  | 'starting'
  | 'speaking'
  | 'listening'
  | 'transcribing'
  | 'sending'
  | 'waiting'

export type HandsFree = {
  active: boolean
  state: HandsFreeState
  /** data-mid of the item being read right now (drives the play icon and the
   *  "now reading" highlight), or null when nobody is being read. */
  currentId: string | null
  /** Transcribed-but-unsent speech, accumulated across utterances. This IS
   *  the composer's text while the mode is on: the composer
   *  shows it in the input and edits there write back through editBuffer. */
  buffer: string
  /** Words heard in the utterance(s) not yet folded into `buffer` — the live
   *  transcript, shown lighter after the buffer as it streams. Voice commands
   *  ("send", "scratch that") are parsed when an utterance ends, so they can
   *  appear here for a beat before they act. */
  interim: string
  /** Voice detected in the current capture (for the composer's "Hearing
   *  you…" hint while no live words have come back — lib/processingHint). */
  hearing?: boolean
  /** Finished utterances still being transcribed ("Processing…"). */
  pending?: number
  /** Live words are cooling down after repeated failures: text lands only
   *  when each utterance ends (lib/liveTranscript). */
  liveDegraded?: boolean
  /** The composer was edited by hand: this text replaces the buffer. Typed
   *  text never auto-sends on silence — you typed it, you tap Send. */
  editBuffer: (text: string) => void
  /** Send the buffer now (the composer's Send button while the mode is on). */
  sendNow: () => void
  /** Unsent words handed back when the session ended, for the composer to
   *  keep (`seq` changes on every hand-off). Nothing said is lost to a Stop. */
  handoff: { text: string; seq: number } | null
  /** True once the mic is live; false means speak-only (permission refused). */
  mic: boolean
  error: string | null
  /** What the mic is ACTUALLY doing (lib/micState), not what the engine meant.
   *  Null before a mic was ever asked for. */
  micStatus?: MicStatus | null
  /** This session is being recorded for debugging (opt-in, lib/voiceRecorder). */
  recording?: boolean
  /** Tap-to-resume: wake audio + rebuild the mic. Call from a user gesture. */
  resume?: () => void
  /** Enter the mode reading `id`. MUST be called from a user gesture. */
  start: (id: string) => void
  /** Enter the mode listening first — nothing already in the thread is read
   *  back (new replies still are). MUST be called from a user gesture. */
  startListening: () => void
  /** Resume after a CARRIED thread jump (lib/voiceCarry): listen-first with
   *  every message this thread has rendered marked as already heard, and no
   *  unlock play (there is no gesture to claim). Never reads the backlog. */
  arrive?: () => void
  /** Open the "Want me to read the last message?" answer window: a yes in it
   *  reads the thread's newest Neo message, a no just closes it. */
  offerReadLast?: () => void
  stop: () => void
  /** The paragraph being read right now (lib/readCursor). */
  reading?: { itemId: string; para: number; total: number } | null
  /** Where reading was PARKED by an interruption; resumable. */
  cursor?: { itemId: string; para: number; total: number; /** the word it resumes from */ word?: string } | null
  /** Read on from the parked cursor. Call from a tap. */
  resumeReading?: () => void
}

export const HandsFreeContext = createContext<HandsFree | null>(null)

/** Null outside a provider — SpeakButton then falls back to one-off playback. */
export function useHandsFree(): HandsFree | null {
  return useContext(HandsFreeContext)
}
