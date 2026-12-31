import { Routes, Route, Navigate } from 'react-router-dom'
import { TaskListPage } from './pages/TaskListPage'
import { TaskDetailShell } from './components/TaskDetailShell'
import { SkillsPage } from './pages/SkillsPage'
import { AppPage } from './pages/AppPage'
import { AppsPage } from './pages/AppsPage'
import { AppSettingsPage } from './pages/AppSettingsPage'
import { HomePage } from './pages/HomePage'
import { OnboardingPage } from './pages/OnboardingPage'
import { IntegrationsPage } from './pages/IntegrationsPage'
import { SettingsPage } from './pages/SettingsPage'
import { SettingsLayout } from './pages/settings/SettingsLayout'
import { SettingsIndex } from './pages/settings/SettingsIndex'
import { BuildPage } from './pages/settings/BuildPage'
import { BuildBranchPage } from './pages/settings/BuildBranchPage'
import { OrgMembersPane, OrgGroupsPane, OrgAccessPane, OrgApprovalsPane, OrgModelsPane } from './pages/settings/OrgPanes'
import { ConnectProvidersPane } from './pages/settings/ConnectProvidersPane'
import { StoragePane } from './pages/settings/StoragePane'
import { SeatPane } from './pages/settings/SeatPane'
import { NeoUpdatesPane, NeoFleetPane, NeoInvitesPane, NeoReleasesPane } from './pages/settings/NeoUpdatesPane'
import { VaultPane } from './pages/settings/VaultPane'
import { FileViewPage } from './pages/FileViewPage'
import { NotificationsPage } from './pages/NotificationsPage'
import { BotsRoster, BotHome, LabsGate, NewBot } from './pages/bots'

/** The route tree — shared by the single-view router and each ⌘L split pane. */
export function AppRoutes() {
  return (
    <Routes>
      <Route path="/" element={<HomePage />} />
      <Route path="/onboarding" element={<OnboardingPage />} />
      <Route path="/tasks" element={<TaskListPage />} />
      {/* Wide screens render master–detail (list lane + drawer); phones single-view. */}
      <Route path="/tasks/:taskNumber" element={<TaskDetailShell />} />
      {/* Apps: one grid for Skills (built in), Neo apps and connected apps.
          /skills and /integrations stay as the pages a tile opens. */}
      <Route path="/apps" element={<AppsPage />} />
      <Route path="/skills" element={<SkillsPage />} />
      {/* An app's own UI, framed from its own origin. */}
      <Route path="/apps/:slug" element={<AppPage />} />
      {/* Everything about an app that is not the app: link, who sees it,
          its Home card, its entitlements. */}
      <Route path="/apps/:slug/settings" element={<AppSettingsPage />} />
      <Route path="/integrations" element={<IntegrationsPage />} />
      {/* Every notification, filter by type / open-closed, sort by age. */}
      <Route path="/notifications" element={<NotificationsPage />} />
      {/* Bots (Labs): only for users with labs_bots; LabsGate fails closed. */}
      <Route path="/bots" element={<LabsGate><BotsRoster /></LabsGate>} />
      <Route path="/bots/new" element={<LabsGate><NewBot /></LabsGate>} />
      <Route path="/bots/:slug" element={<LabsGate><BotHome /></LabsGate>} />
      {/* A Neo file opened in its own tab from a long-pressed link. */}
      <Route path="/view" element={<FileViewPage />} />
      {/* The standalone Organization page became Settings subpages;
          old links keep working. */}
      <Route path="/organization" element={<Navigate to="/settings/members" replace />} />
      {/* Settings is a section, not a page: a collapsible rail of groups with
          one pane per route. /settings keeps working — on
          a phone the index IS the menu, GitHub-style. */}
      <Route path="/settings" element={<SettingsLayout />}>
        <Route index element={<SettingsIndex />} />
        <Route path="general" element={<SettingsPage pane="general" />} />
        <Route path="email" element={<SettingsPage pane="email" />} />
        <Route path="notifications" element={<SettingsPage pane="notifications" />} />
        <Route path="threads" element={<SettingsPage pane="threads" />} />
        <Route path="devices" element={<SettingsPage pane="devices" />} />
        {/* Settings → Desktop app. Its rail row shipped
            without this route, so the click fell through to "*" and bounced to
            General. AppRoutes.test.tsx now checks every rail row has a route. */}
        <Route path="desktop" element={<SettingsPage pane="desktop" />} />
        <Route path="vault" element={<VaultPane />} />
        {/* One entry, opened and scrolled to: a link you can bookmark, share
            to your own devices, or pin to Apps. */}
        <Route path="vault/:entryId" element={<VaultPane />} />
        <Route path="build" element={<BuildPage />} />
        {/* The branch name is the rest of the path — selfmod/… contains a
            slash, so this is a splat, and the exact "build" above still wins
            for the list itself. */}
        <Route path="build/*" element={<BuildBranchPage />} />
        <Route path="members" element={<OrgMembersPane />} />
        <Route path="groups" element={<OrgGroupsPane />} />
        <Route path="access" element={<OrgAccessPane />} />
        <Route path="storage" element={<StoragePane />} />
        <Route path="approvals" element={<OrgApprovalsPane />} />
        <Route path="sign-in-apps" element={<ConnectProvidersPane />} />
        <Route path="models" element={<OrgModelsPane />} />
        <Route path="updates" element={<NeoUpdatesPane />} />
        <Route path="fleet" element={<NeoFleetPane />} />
        <Route path="invites" element={<NeoInvitesPane />} />
        <Route path="releases" element={<NeoReleasesPane />} />
        <Route path="seat" element={<SeatPane />} />
        <Route path="*" element={<Navigate to="/settings/general" replace />} />
      </Route>
      {/* Home is now the default; keep old links working. Files folded into the
          in-app file surfaces, so /files redirects out. */}
      <Route path="/home" element={<Navigate to="/" replace />} />
      <Route path="/files" element={<Navigate to="/" replace />} />
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  )
}
