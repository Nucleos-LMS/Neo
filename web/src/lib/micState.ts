/**
 * Is hands-free ACTUALLY hearing you right now — derived from the hardware,
 * not from what the engine meant to do.
 *
 * Previously, the bar said "Listening" whenever the engine's state was
 * 'listening'. That is intent. iOS can take the mic away without telling the
 * page — another app starts music (the AudioContext goes 'interrupted'), a call
 * or Siri mutes the track, headphones get unplugged (the track ends), the
 * permission is revoked — and the bar kept saying "Listening" over a deaf mic
 * (Avery: "I'm talking and I'm like, is this listening or not?").
 *
 * So the bar reads from THIS: "listening" only when a live, unmuted track is
 * feeding a RUNNING AudioContext AND the analyser is actually getting frames.
 * Anything else shows its reason, and lib/micSupervisor is already healing it
 * (never a resting "paused" state).
 */
export type PauseReason =
  | 'recorder' // the composer's record button has the mic (lib/micOwner)
  | 'background' // the page is hidden / app backgrounded
  | 'denied' // mic permission refused (speak-only session)
  | 'connecting' // opening the mic; not yet hearing
  | 'ended' // the track ended: unplugged, revoked, or iOS killed it
  | 'interrupted' // another app took audio (ctx 'interrupted' or track muted)
  | 'asleep' // AudioContext suspended (needs a tap on iOS)
  | 'no-frames' // everything claims to be fine but no audio is arriving

/** `healing`: lib/micSupervisor is already fixing it (it never parks).
 *  `needsTap`: the browser wants a gesture — any touch on the page resumes. */
export type MicStatus =
  | { live: true }
  | { live: false; reason: PauseReason; healing?: boolean; needsTap?: boolean }

export function pauseReasonText(r: PauseReason): string {
  switch (r) {
    case 'recorder': return 'The record button has the mic'
    case 'background': return 'The app was in the background'
    case 'denied': return 'Mic permission is off'
    case 'connecting': return 'Opening the mic'
    case 'ended': return 'The mic was disconnected'
    case 'interrupted': return 'Another app took the audio'
    case 'asleep': return 'Audio went to sleep'
    case 'no-frames': return 'No sound is reaching the mic'
  }
}

/** Every sample exactly zero (a wedged source, not a quiet room). */
export function allZero(samples: ArrayLike<number>): boolean {
  for (let i = 0; i < samples.length; i++) if (samples[i] !== 0) return false
  return samples.length > 0
}

/* --------------------------- the bar's words --------------------------- */

export type BarView = {
  /** 'paused' gets the distinct look. */
  tone: 'paused' | 'speaking' | 'listening' | 'busy' | 'waiting'
  label: string
}

/**
 * What the bar says, from the engine's state AND the mic truth. The engine
 * state only picks the label when the mic is genuinely live (or still opening
 * for the first time). A broken mic is never a resting "paused": it reads
 * "Reconnecting mic…" while lib/micSupervisor heals it, and asks for a tap
 * only when the browser itself demands a gesture. The only true pauses are the
 * user's own choices (the record button) and the app being in the background.
 */
export function barView(engine: string, mic: MicStatus | null, buffer: string): BarView {
  if (engine === 'starting') return { tone: 'busy', label: 'Starting…' }
  if (mic && !mic.live && mic.reason !== 'connecting') {
    if (mic.reason === 'recorder' || mic.reason === 'background') return { tone: 'paused', label: 'Mic paused' }
    if (mic.needsTap) return { tone: 'paused', label: 'Tap anywhere to resume the mic' }
    return { tone: 'busy', label: 'Reconnecting mic…' }
  }
  switch (engine) {
    case 'speaking': return { tone: 'speaking', label: 'Reading aloud' }
    case 'listening':
      if (!mic || !mic.live) return { tone: 'busy', label: 'Opening the mic…' }
      return { tone: 'listening', label: buffer ? 'Listening · say "send" to send' : 'Listening' }
    case 'transcribing': return { tone: 'busy', label: 'Got it…' }
    case 'sending': return { tone: 'busy', label: 'Sending' }
    default: return { tone: 'waiting', label: 'Waiting for Neo' }
  }
}
