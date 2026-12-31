/**
 * One microphone, one owner.
 *
 * The composer's record button (useAudioRecorder) and hands-free mode
 * (HandsFreeProvider) each open their own getUserMedia stream. On iOS only one
 * capture is live at a time, so whichever started second silently deafened the
 * first, while Neo's voice (a separate playback path) kept talking — "one
 * starts and the other kinda continues". On desktop both
 * could hear you and transcribe the same words twice.
 *
 * The rule: starting one STOPS the other. Each side calls
 * `claimMic(me, onPreempt)` before it opens the mic; the previous owner's
 * `onPreempt` runs synchronously first, so the takeover is always visible and
 * nobody keeps a muted stream. `releaseMicOwner(me)` on stop.
 */
export type MicOwner = 'recorder' | 'handsfree'

let current: { owner: MicOwner; preempt: () => void; instance?: object } | null = null

/**
 * `instance` (optional) identifies WHICH hands-free/recorder. Two of the same
 * kind can be mounted at once (the thread page plus the task side panel), and
 * on iOS the second capture silently deafens the first, so a different
 * instance of the same kind preempts too. Re-claiming by the same
 * instance (or without one) never preempts itself.
 */
export function claimMic(owner: MicOwner, onPreempt: () => void, instance?: object): void {
  const prev = current
  current = { owner, preempt: onPreempt, instance }
  const otherInstance = !!(instance && prev?.instance && prev.instance !== instance)
  if (prev && (prev.owner !== owner || otherInstance)) {
    try {
      prev.preempt()
    } catch {
      /* a broken preempt must not block the new owner */
    }
  }
}

export function releaseMicOwner(owner: MicOwner, instance?: object): void {
  if (current?.owner !== owner) return
  // A preempted instance releasing on its way out must not clear its
  // successor's claim of the same kind.
  if (instance && current.instance && current.instance !== instance) return
  current = null
}

export function micOwner(): MicOwner | null {
  return current?.owner ?? null
}

/** Tests only. */
export function _resetMicOwner(): void {
  current = null
}
