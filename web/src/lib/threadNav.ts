import { createContext, useContext } from 'react'

/**
 * How a card in this thread moves you to another one (hooks/useVoiceThreads
 * provides it; components/live/ThreadCard reads it).
 *
 * `go` is the SAME path a spoken "go to task N" takes, so a tap or an
 * auto-click while hands-free is on hands the live mic and the unlocked audio
 * element to the next thread (lib/voiceCarry) instead of hanging up. A plain
 * <Link> unmounted the session with no hand-off — the thread you landed in was
 * deaf until you tapped again.
 */
export type PendingAutoNav = {
  /** Once-only key of the card row being followed (lib/navCard autoNavKey). */
  key: string
  target: number
  /** 'armed' = counting down; 'held' = the user spoke, waiting on "go";
   *  'ask' = hands-free asked "Task N, … Jump there?" and waits for yes /
   *  cancel (the fast lane and every spoken jump — never a timer). */
  phase: 'armed' | 'held' | 'ask'
}

export type ThreadNav = {
  /** Switch to `to`, keeping a running hands-free session alive. */
  go: (to: number) => void
  /** The card currently counting down to an auto-navigation, if any. */
  autoNav: PendingAutoNav | null
  /** Stand the countdown down (the card's "Stay here"). */
  cancelAutoNav: () => void
}

export const ThreadNavContext = createContext<ThreadNav | null>(null)

/** Null outside a thread page — cards then fall back to a plain link. */
export function useThreadNav(): ThreadNav | null {
  return useContext(ThreadNavContext)
}
