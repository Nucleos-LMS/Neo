/**
 * The Settings pane registry — one place that knows what Settings contains.
 *
 * Settings was a single 800-line scroll with nine stacked cards, the last two
 * of which were the entire self-modification surface. The owner: "it's
 * a bit overwhelming ... can it get its own sub page in settings? And can
 * there be tabs? I think the GitHub settings with a big left menu that is
 * collapsible is a nice implementation."
 *
 * So: groups in a left rail, one pane per route. Adding a pane means adding a
 * row here — the nav, the routes and the mobile picker all read this list.
 */

export type SettingsPane = 'general' | 'email' | 'threads' | 'devices' | 'desktop' | 'notifications'

export type PaneDef = {
  /** URL segment under /settings. */
  slug: string
  label: string
  /** Shown under the label in the mobile picker. */
  blurb: string
  /** Panes rendered by SettingsPage; 'build' has its own page. */
  pane?: SettingsPane
  /** Org-management panes: hidden from (and 403'd for) non-admins. */
  adminOnly?: boolean
  /** Neo publisher panes (Fleet, Invites): shown only when the org setting
   *  publisher_enabled is on — every other instance never sees them. */
  publisherOnly?: boolean
}

export type PaneGroup = { id: string; title: string; panes: PaneDef[] }

export const SETTINGS_GROUPS: PaneGroup[] = [
  {
    id: 'personal',
    title: 'Your account',
    panes: [
      { slug: 'general', label: 'General', pane: 'general',
        blurb: 'Start page, appearance, phone, your account' },
      { slug: 'email', label: 'Email', pane: 'email',
        blurb: 'Draft confirmations and Cc' },
      { slug: 'notifications', label: 'Notifications', pane: 'notifications',
        blurb: 'The bell: channels and what notifies you' },
      { slug: 'threads', label: 'Threads', pane: 'threads',
        blurb: 'New thread defaults, cost display, contacts and mirroring' },
      { slug: 'devices', label: 'Devices', pane: 'devices',
        blurb: 'Paired desktops and browsers' },
      // Download + connect the desktop app from THIS server.
      { slug: 'desktop', label: 'Desktop app', pane: 'desktop',
        blurb: 'Download Neo for Mac or Windows' },
      // The credential vault's manager UI — logins, cards and secure notes,
      // scoped to the signed-in user's own entries ('vault' has its own page
      // like 'build'; the API enforces ownership regardless).
      { slug: 'vault', label: 'Vault', blurb: 'Logins, cards and secure notes' },
      // Your own Claude seat, used before the org API key.
      // Personal because a seat is licensed to a person: only they can
      // volunteer theirs, and only for their own turns.
      { slug: 'seat', label: 'Claude seat', blurb: 'Use your own seat before the API key' },
    ],
  },
  {
    id: 'org',
    title: 'Organization',
    panes: [
      // Not super-admin-gated: everyone has build requests of their own, and
      // hiding the page from them would leave those unanswered. The PAGE shows you what is yours; the
      // branch half of it renders for a super admin only.
      { slug: 'build', label: 'Build',
        blurb: 'Self-improvement and build requests' },
      // The rest of the old standalone /organization page, as subpages.
      // Admin-gated like the Org tab was.
      { slug: 'members', label: 'Members', adminOnly: true,
        blurb: 'People, roles and invites' },
      // Named sets of people you can share with as one unit.
      // Apps share with groups today; tasks deliberately not yet.
      { slug: 'groups', label: 'Groups', adminOnly: true,
        blurb: 'Teams of people you can share with' },
      { slug: 'access', label: 'Access', adminOnly: true,
        blurb: 'Open access, allowed domains, app scratch space' },
      { slug: 'storage', label: 'Storage', adminOnly: true,
        blurb: 'Space for temporary files, cleaning, room for uploads' },
      { slug: 'approvals', label: 'Approvals', adminOnly: true,
        blurb: 'Teams approval holds' },
      // Which models the org permits, and what a new thread is born on.
      // Each sign-in provider's app, registered once for the org:
      // Microsoft 365, Google, Slack. Saving is super admin only.
      { slug: 'sign-in-apps', label: 'Sign-in apps', adminOnly: true,
        blurb: 'Microsoft 365, Google and Slack set up once for everyone' },
      { slug: 'models', label: 'Models', adminOnly: true,
        blurb: 'Allowed models and the new-thread default' },
      // Neo release updates — every instance (version, channel, window,
      // install, rollback history, opt-in anonymized stats).
      { slug: 'updates', label: 'Updates', adminOnly: true,
        blurb: 'Version, update channel and stats sharing' },
      // Publisher side of the feed: only on the instance that publishes.
      { slug: 'fleet', label: 'Fleet', adminOnly: true, publisherOnly: true,
        blurb: 'Instances that share stats with this publisher' },
      { slug: 'invites', label: 'Invites', adminOnly: true, publisherOnly: true,
        blurb: 'One-time codes that enroll a new instance' },
      { slug: 'releases', label: 'Releases', adminOnly: true, publisherOnly: true,
        blurb: 'Cut a beta, publish to stable, release jobs' },
    ],
  },
]

export const ALL_PANES: PaneDef[] = SETTINGS_GROUPS.flatMap(g => g.panes)

export function paneForSlug(slug: string | undefined): PaneDef | undefined {
  return ALL_PANES.find(p => p.slug === slug)
}

/** The groups one user actually sees: admin-only panes drop out for members,
 *  and a group with nothing left in it disappears entirely. */
export function groupsForRole(isAdmin: boolean, publisher = false): PaneGroup[] {
  return SETTINGS_GROUPS
    .map(g => ({ ...g, panes: g.panes.filter(p =>
      (!p.adminOnly || isAdmin) && (!p.publisherOnly || publisher)) }))
    .filter(g => g.panes.length > 0)
}
