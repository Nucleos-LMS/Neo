/**
 * Barge-in pre-roll: the start of what you said OVER Neo's voice.
 *
 * The barge gate needs ~60ms+ of sustained voice to trip, and only THEN did
 * capture start — so the first syllables of an interruption were never
 * recorded, and a short "stop" said over a reply could transcribe as nothing
 * (Avery: "stop" didn't stop it).
 *
 * A compressed MediaRecorder stream can't have audio spliced onto its front,
 * so instead of a PCM ring buffer we keep recorders ROLLING while Neo speaks:
 * a new one starts every `windowMs`, and at most two overlap. When the barge
 * trips we ADOPT the one that has been running at least `windowMs` (so the
 * utterance starts 0.5-1s before the trip) and drop the other. Without a barge,
 * they're thrown away — that audio was only Neo's own (echo-cancelled) voice.
 */
export const PREROLL_MS = 500

/** Pure: given segment start times (oldest first), should a new segment start
 *  now, and which (indices) should be dropped? */
export function prerollPlan(starts: number[], now: number, windowMs = PREROLL_MS): { start: boolean; drop: number[] } {
  const newest = starts.length ? starts[starts.length - 1] : -Infinity
  const start = now - newest >= windowMs
  // After starting, keep at most two: the one about to be adoptable and the new one.
  const keep = start ? 1 : 2
  const excess = Math.max(0, starts.length - keep)
  return { start, drop: Array.from({ length: excess }, (_, i) => i) }
}

/** Pure: which segment to adopt on a barge — the NEWEST one that already holds
 *  a full window of pre-roll; failing that, the oldest (most audio we have). */
export function prerollPick(starts: number[], now: number, windowMs = PREROLL_MS): number {
  if (!starts.length) return -1
  for (let i = starts.length - 1; i >= 0; i--) if (now - starts[i] >= windowMs) return i
  return 0
}

export type RecLike = {
  state: string
  start: (timeslice?: number) => void
  stop: () => void
  ondataavailable: ((e: { data: Blob }) => void) | null
  onstop: (() => void) | null
}

export type PreRollSeg = { rec: RecLike; chunks: Blob[]; startedAt: number }

export class PreRoll {
  private segs: PreRollSeg[] = []
  /** A recorder that refused to start once won't be retried every frame. */
  private broken = false

  private readonly windowMs: number

  constructor(windowMs = PREROLL_MS) {
    this.windowMs = windowMs
  }

  get size(): number {
    return this.segs.length
  }

  /** Call every frame while Neo is speaking. `make` opens a recorder on the
   *  live stream (null = no stream). */
  tick(now: number, make: () => RecLike | null): void {
    if (this.broken) return
    const plan = prerollPlan(this.segs.map(s => s.startedAt), now, this.windowMs)
    if (plan.drop.length) {
      const dropping = new Set(plan.drop)
      this.segs.filter((_, i) => dropping.has(i)).forEach(discard)
      this.segs = this.segs.filter((_, i) => !dropping.has(i))
    }
    if (!plan.start) return
    let rec: RecLike | null = null
    try {
      rec = make()
      if (!rec) throw new Error('no recorder')
      const seg: PreRollSeg = { rec, chunks: [], startedAt: now }
      rec.ondataavailable = e => { if (e.data && e.data.size > 0) seg.chunks.push(e.data) }
      rec.start(250)  // 250ms: an adopted segment streams to the live transcript
      this.segs.push(seg)
    } catch {
      if (rec) discard({ rec, chunks: [], startedAt: now })
      // e.g. a platform that allows one recorder per stream: no pre-roll,
      // barge-in still works exactly as it did before.
      this.broken = true
    }
  }

  /** The barge tripped: hand over the segment to continue as the utterance
   *  (still recording) and drop the rest. Null when there is none. */
  take(now: number): PreRollSeg | null {
    const i = prerollPick(this.segs.map(s => s.startedAt), now, this.windowMs)
    const seg = i >= 0 ? this.segs[i] : null
    this.segs.forEach(s => { if (s !== seg) discard(s) })
    this.segs = []
    if (seg && seg.rec.state === 'inactive') return null
    return seg
  }

  /** Neo finished (or was skipped) with no barge: nothing here is yours. */
  clear(): void {
    this.segs.forEach(discard)
    this.segs = []
  }

  /** A new mic stream: give the recorder another chance. */
  reset(): void {
    this.clear()
    this.broken = false
  }
}

function discard(s: PreRollSeg): void {
  s.rec.ondataavailable = null
  s.rec.onstop = null
  try {
    if (s.rec.state !== 'inactive') s.rec.stop()
  } catch { /* already gone */ }
  s.chunks.length = 0
}
