/**
 * How a self-modification reads to the human approving it.
 *
 * Two misreads came from the same root: a
 * promotion was labelled with ONE commit subject and nothing else.
 *
 *  - "it doesn't say it promoted" — the Recently shipped list titled every
 *    row with its first commit subject, so a batch that PROMOTED at 10:29 and
 *    the stale duplicate card RETIRED at 11:48 rendered near-identical lines.
 *    A row's identity is its branch; the subjects are detail underneath.
 *  - "why does it want root permissions" — a card headlined with the raw
 *    subject "disk reaper: let the worktree stage actually run as root" read
 *    as a privilege REQUEST. A commit subject is written for the log, not for
 *    an approver, so it must be presented AS a commit, never as the headline.
 *
 * Shared between the thread card (live/DraftCard.tsx) and the Settings panel
 * (NeoUpdates.tsx) so the two screens cannot drift apart again.
 */

const BRANCH_DATE = /(?:-\d{4}-\d{2}-\d{2})+$/

/** The branch name as a sentence — mirrors `branch_title` in
 *  neo/web/routes/selfmod.py. The fallback headline when no plain-language
 *  title was written for this change. */
export function branchTitle(branch: string): string {
  const name = branch.split('/').pop()!.replace(BRANCH_DATE, '').replace(/-/g, ' ').trim()
  return name ? name[0].toUpperCase() + name.slice(1) : branch
}

/**
 * The card headline: a plain-language "what this changes" line.
 *
 * `title` is only a headline when somebody WROTE it as one. The emitter falls
 * back to the first commit subject when the model emitted a bare marker, and
 * `title_from: 'commit'` records that. Legacy cards predate the flag, so a
 * title that is literally the first commit subject is treated the same way —
 * that is exactly the case misread as a root-permission request.
 */
export function cardHeadline(
  branch: string,
  title?: string | null,
  commits?: string[] | null,
  titleFrom?: string | null,
): string {
  const t = (title ?? '').trim()
  if (!t) return branchTitle(branch)
  if (titleFrom === 'commit') return branchTitle(branch)
  if (!titleFrom && commits?.some(c => c.trim() === t)) return branchTitle(branch)
  return t
}

/** True when the headline is the branch name, so the commit subjects below it
 *  are the only description of the change and need their own label. */
export function headlineIsFallback(
  branch: string,
  title?: string | null,
  commits?: string[] | null,
  titleFrom?: string | null,
): boolean {
  return cardHeadline(branch, title, commits, titleFrom) === branchTitle(branch)
}

/** The outcome word a human reads, not the ledger's enum. "promoted" is the
 *  one the owner looked for and could not find, so it stays the literal word. */
export function outcomeLabel(status: string): string {
  if (status === 'promoted') return 'Promoted'
  if (status === 'superseded') return 'Already shipped'
  if (status === 'rolled_back') return 'Rolled back'
  if (status === 'retired') return 'Retired'
  if (status === 'refused') return 'Refused'
  if (status === 'killed') return 'Killed mid-run'
  if (status === 'approved') return 'Approved'
  if (status === 'asked') return 'Waiting'
  return status
}

/** Green: it shipped. Red: something went wrong. Muted: it never shipped and
 *  nothing is wrong — 'superseded' means the branch had already shipped, so a
 *  red row would be a lie about a healthy branch. */
export function outcomeTone(status: string): string {
  if (status === 'promoted') return 'text-sage-deep'
  if (status === 'rolled_back' || status === 'refused' || status === 'killed') return 'text-red'
  return 'text-ink-muted'
}

/** A row that did NOT ship is dimmed as a whole, so "promoted" and "retired"
 *  on the SAME branch cannot be mistaken for each other at a glance — which is
 *  precisely what happened (same subject, 10:29 vs 11:48). */
export function rowIsInert(status: string): boolean {
  return status === 'retired' || status === 'superseded'
}

/** Hold reasons, as data from the server (mirrors api.ts AutoShipHold; kept
 *  structural here so this module stays import-free). */
export type AutoShipHoldLike = {
  reason: string
  until?: number | null
  batch?: number
  waiting?: number
  load?: number | null
  max_load?: number | null
  error?: string
  detail?: string
}

function clockTime(epochSecs: number): string {
  return new Date(epochSecs * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
}

const SKIP_ERRORS: Record<string, string> = {
  branch_moved: 'the branch moved past this commit',
  nothing_to_ship: 'nothing new to ship',
}

/** WHY an auto-ship card is waiting, in one line (cards sat for
 *  hours and nothing said why). ``nowSecs`` is passed in so a test can pin
 *  the clock. Returns null when there is nothing to say. */
export function autoShipHoldText(hold: AutoShipHoldLike | null | undefined, nowSecs: number): string | null {
  if (!hold) return null
  const at = (t?: number | null) => (t && t > nowSecs ? clockTime(t) : null)
  switch (hold.reason) {
    case 'window': {
      const by = at(hold.until)
      return by
        ? `Waiting for the batch window, ships by ${by}${hold.batch ? ` or at ${hold.batch} cards` : ''}.`
        : 'Batch window reached, ships on the next check.'
    }
    case 'promoting':
      return 'Held: another promotion is running, ships right after it.'
    case 'load': {
      const load = hold.load != null && hold.max_load != null
        ? `box load ${hold.load.toFixed(2)} > ${hold.max_load}`
        : 'the box is busy'
      const by = at(hold.until)
      return `Held: ${load}, ${by ? `ships when it drops, by ${by} at the latest` : 'ships on the next check'}.`
    }
    case 'skipped': {
      const why = SKIP_ERRORS[hold.error ?? ''] ?? (hold.detail || hold.error || 'the gate skipped it')
      return `Skipped: ${why}. Push a new commit to retry.`
    }
    case 'refused':
      return `Refused: ${hold.detail || 'the gate refused it'}. Needs Neo to resolve.`
    // Auto-ship's own resolve hand-off.
    case 'resolving':
      return 'Neo is resolving this branch; auto-ship picks up the fresh card.'
    case 'stuck':
      return hold.error === 'conflict'
        ? 'Behind and would conflict: auto-ship is handing it to Neo first.'
        : 'Its card was already used; auto-ship is handing it to Neo for a fresh one.'
    case 'needs_you':
      return `Auto-resolve tried twice, needs you: ${hold.detail || 'see the thread'}.`
    case 'retired':
      return 'Gone from origin (superseded); retired.'
    case 'approved_idle':
      return 'Approved, not running: joins the next auto-ship batch (approval kept).'
    case 'retrying':
      return 'Environment problem on the box; retrying once automatically.'
    case 'environment':
      return 'Environment problem on the box; super admins notified and Neo has the error.'
    default:
      return null
  }
}

/** When a branch was last touched, as a full local stamp with the zone:
 * "Dec 10, 12:21 AM PST". "today" / "3 days ago" said nothing about WHEN,
 * and a phone reader can't hover for a tooltip. */
export function touchedStamp(epoch: number): string {
  return new Date(epoch * 1000).toLocaleString(undefined, {
    month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
  })
}
