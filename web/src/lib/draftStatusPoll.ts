/**
 * Cadence of the email draft card's /status poll.
 *
 * 5 s while the card is on screen; 15 s while the tab is hidden (nobody is
 * looking, and every poll is a Microsoft Graph round). A pending scheduled
 * send keeps the fast cadence even when hidden, so the card never lags a send
 * it is waiting on. Polling never stops for a hidden tab, only slows.
 */
export const DRAFT_STATUS_POLL_MS = 5_000
export const DRAFT_STATUS_HIDDEN_POLL_MS = 15_000

export function draftStatusHiddenPollMs(scheduledAt: number | null | undefined): number {
  return scheduledAt != null ? DRAFT_STATUS_POLL_MS : DRAFT_STATUS_HIDDEN_POLL_MS
}
