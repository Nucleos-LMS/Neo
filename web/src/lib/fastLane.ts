/**
 * The hands-free FAST LANE step (Avery: "a separate, very fast
 * brain that's just listening for commands, like jumping, in front of the
 * other response").
 *
 * HandsFreeProvider calls this for an utterance nothing local took, BEFORE
 * the words go into the buffer. While it runs, `hold.current` is true, and the
 * provider's auto-send loop waits on it, so an earlier buffer can't go out
 * under a pending jump either. A `true` result means the utterance was a jump:
 * the provider MUST stop there. The words never reach the buffer or the brain.
 * Anything else (none, slow, failed, threw) is `false`, and the words carry on
 * exactly as before. The fast lane can only save time; it never eats speech.
 */
export type FastLaneOutcome = {
  handled: boolean
  ms: number
  result: string
  task?: number
  candidates?: number[]
}

export type FastLaneCtx = { say: (text: string) => void; buffer: string }

export async function fastLaneStep(
  intent: ((text: string, ctx: FastLaneCtx) => Promise<FastLaneOutcome>) | undefined,
  text: string,
  ctx: FastLaneCtx,
  hold: { current: boolean },
  route: (r: string, extra?: Record<string, unknown>) => void,
): Promise<boolean> {
  if (!intent) return false
  hold.current = true
  let fi: FastLaneOutcome | null = null
  try {
    fi = await intent(text, ctx)
  } catch (e) {
    fi = { handled: false, ms: 0, result: `error: ${String((e as Error)?.message ?? e).slice(0, 120)}` }
  } finally {
    hold.current = false
  }
  if (fi && fi.result !== 'skipped') {
    route('fast_intent', { ms: fi.ms, result: fi.result, handled: fi.handled, task: fi.task ?? null, candidates: fi.candidates ?? null })
  }
  return !!fi?.handled
}
