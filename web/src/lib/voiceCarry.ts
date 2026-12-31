/**
 * Keep a hands-free session alive across a voice thread switch.
 *
 * "/tasks/:n" remounts the thread page (and its HandsFreeProvider) per task,
 * and an unmount tears the session down: the mic tracks stop, the analyser's
 * AudioContext closes, the call ends. Re-opening those on the other side is
 * not free on iOS — getUserMedia and AudioContext want a user gesture, and a
 * voice command is not one — so a switch would leave Neo deaf, or mute,
 * until the user tapped.
 *
 * So a switch is announced here FIRST (`requestCarry`), the unmounting
 * provider hands its live mic stream + AudioContext over (`stashMic`) instead
 * of closing them, and the provider that mounts in the new thread adopts them
 * (`takeCarriedMic`) and resumes listening (`takeArrival`). The audio element
 * travels through lib/audioUnlock's existing hand-off.
 *
 * Module memory only: a page reload drops all of it, so a refresh can never
 * silently reopen the mic. Anything not adopted within CARRY_MS is released.
 */

export const CARRY_MS = 10_000

type Pending = { from: number; to: number; at: number; arrived: boolean }
let pending: Pending | null = null
let mic: { stream: MediaStream; ctx: AudioContext | null; at: number } | null = null
let expiry: ReturnType<typeof setTimeout> | null = null

function now(): number {
  return Date.now()
}

/** A voice command is about to navigate `from` → `to`. Call BEFORE navigate. */
export function requestCarry(from: number, to: number): void {
  pending = { from, to, at: now(), arrived: false }
}

/** True while a switch is in flight — the unmounting provider checks this.
 *  Pass the unmounting thread's number: only the thread being LEFT hands its
 *  mic over (the arriving thread unmounting later must not stash).
 *
 *  ORDERING (the reason jumps "still didn't work"): React renders
 *  the NEW thread page before it runs the OLD page's unmount cleanup, and the
 *  new page takes its arrival during that render. takeArrival used to CLEAR
 *  `pending`, so by the time the old HandsFreeProvider asked this, the answer
 *  was false — it stopped the mic and closed the unlocked audio element, and
 *  the new thread came up deaf and mute on iOS. The arrival is now only
 *  MARKED; the switch stays visible to the leaving thread until the mic is
 *  adopted or CARRY_MS passes.
 *
 *  `from` is REQUIRED (undefined = "any switch", for a provider that does not
 *  know its thread): dropping it at the call site would let the ARRIVED
 *  thread, unmounting before it adopts the mic, stash it for nobody. */
export function carryPending(from: number | undefined): boolean {
  if (!pending || now() - pending.at >= CARRY_MS) return false
  return from == null || pending.from === from
}

/** The new thread's page: did a voice switch bring us here? Single-use, and
 *  only for the thread the switch was aimed at. Safe to call during render:
 *  it marks the arrival, it does not end the switch (see carryPending). */
export function takeArrival(task: number): { from: number } | null {
  const p = pending
  if (!p || p.to !== task || p.arrived || now() - p.at >= CARRY_MS) return null
  p.arrived = true
  return { from: p.from }
}

function release(m: NonNullable<typeof mic>): void {
  try { m.stream.getTracks().forEach(t => t.stop()) } catch { /* gone */ }
  try { void m.ctx?.close().catch(() => {}) } catch { /* gone */ }
}

/** The unmounting provider parks its live mic here instead of stopping it. */
export function stashMic(stream: MediaStream | null, ctx: AudioContext | null): void {
  if (mic) release(mic)
  mic = null
  if (expiry) clearTimeout(expiry)
  expiry = null
  if (!stream) {
    try { void ctx?.close().catch(() => {}) } catch { /* gone */ }
    return
  }
  mic = { stream, ctx, at: now() }
  // Never leave a hot mic behind a switch that didn't land.
  expiry = setTimeout(() => {
    if (mic) release(mic)
    mic = null
    expiry = null
  }, CARRY_MS)
}

/** The new provider adopts the parked mic, if it is fresh and still live. */
export function takeCarriedMic(): { stream: MediaStream; ctx: AudioContext | null } | null {
  const m = mic
  mic = null
  // Adoption completes the switch (or there was nothing to adopt).
  if (pending?.arrived) pending = null
  if (expiry) clearTimeout(expiry)
  expiry = null
  if (!m) return null
  const live = m.stream.getAudioTracks().some(t => t.readyState === 'live')
  if (!live || now() - m.at >= CARRY_MS) {
    release(m)
    return null
  }
  const ctx = m.ctx && m.ctx.state !== 'closed' ? m.ctx : null
  return { stream: m.stream, ctx }
}

/** Test hook: forget everything (releases a parked mic). */
export function resetCarry(): void {
  if (mic) release(mic)
  mic = null
  pending = null
  if (expiry) clearTimeout(expiry)
  expiry = null
}
