import { expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { DesktopAppPane, pickMacArch, hasDesktopDownloads, connectUrl } from './DesktopApp'
import { groupsForRole } from '../pages/settings/panes'

const FULL = {
  mac: true, win: true, win_installer: 'Neo-Setup.exe', version: '0.8.0',
  mac_zip_arm64: 'Neo-mac-AppleSilicon.zip', mac_zip_x64: 'Neo-mac-Intel.zip',
  mac_gatekeeper_steps: true,
}

it('picks Apple Silicon unless the browser says Intel', () => {
  expect(pickMacArch({})).toBe('arm64')
  expect(pickMacArch({ uaArch: 'arm' })).toBe('arm64')
  expect(pickMacArch({ uaArch: 'x86' })).toBe('x64')
  expect(pickMacArch({ gpu: 'Apple M2' })).toBe('arm64')
  expect(pickMacArch({ gpu: 'Apple GPU' })).toBe('arm64')
  expect(pickMacArch({ gpu: 'Intel(R) Iris(TM) Plus Graphics 655' })).toBe('x64')
  expect(pickMacArch({ gpu: 'AMD Radeon Pro 5500M' })).toBe('x64')
})

it('the big button is the detected Mac, and both Mac builds stay linked', () => {
  render(<DesktopAppPane initial={FULL} arch="x64" />)
  expect(screen.getByTestId('mac-primary').getAttribute('href'))
    .toBe('/static/desktop/Neo-mac-Intel.zip')
  expect(screen.getByTestId('mac-primary').textContent).toContain('Download Neo for Mac')
  const links = [...screen.getByTestId('mac-links').querySelectorAll('a')].map(a => a.getAttribute('href'))
  expect(links).toEqual(['/static/desktop/Neo-mac-Intel.zip', '/static/desktop/Neo-mac-AppleSilicon.zip'])
  expect(screen.getByTestId('win-download').getAttribute('href')).toBe('/static/desktop/Neo-Setup.exe')
})

it('falls back to the build the server has', () => {
  render(<DesktopAppPane initial={{ ...FULL, mac_zip_x64: null }} arch="x64" />)
  expect(screen.getByTestId('mac-primary').getAttribute('href'))
    .toBe('/static/desktop/Neo-mac-AppleSilicon.zip')
})

it('no assets: no download button, no connect button', () => {
  render(<DesktopAppPane initial={{ mac: false, win: false, win_installer: null }} arch="arm64" />)
  expect(screen.getByTestId('desktop-none')).toBeTruthy()
  expect(screen.queryByTestId('mac-primary')).toBeNull()
  expect(screen.queryByTestId('win-download')).toBeNull()
  expect(screen.queryByTestId('connect-mac')).toBeNull()
  expect(hasDesktopDownloads({})).toBe(false)
  expect(hasDesktopDownloads(null)).toBe(false)
})

it('numbered first-open steps for macOS 15+ and 14, with the one-line why', () => {
  render(<DesktopAppPane initial={FULL} arch="arm64" />)
  const gk = screen.getByTestId('gatekeeper-steps')
  expect(gk.textContent).toContain("Apple hasn't finished approving our developer account")
  expect(gk.textContent).toContain('macOS 15')
  expect(gk.textContent).toContain('macOS 14')
  expect(gk.textContent).toContain('Privacy & Security')
  expect(gk.textContent).toContain('Open Anyway')
  expect(gk.textContent).toContain('password')
  expect(gk.querySelectorAll('ol').length).toBe(2)
  const install = screen.getByTestId('mac-steps')
  expect(install.tagName).toBe('OL')
  expect(install.textContent).toContain('Applications')
})

it('the Gatekeeper steps disappear for a notarized build', () => {
  render(<DesktopAppPane initial={{ ...FULL, mac_gatekeeper_steps: false }} arch="arm64" />)
  expect(screen.queryByTestId('gatekeeper-steps')).toBeNull()
  expect(screen.getByTestId('mac-steps')).toBeTruthy()
})

it('Connect this Mac opens neo://connect for THIS origin', () => {
  render(<DesktopAppPane initial={FULL} arch="arm64" platform="mac" />)
  const a = screen.getByTestId('connect-mac')
  expect(a.textContent).toContain('Connect this Mac')
  expect(a.getAttribute('href')).toBe(connectUrl(window.location.origin))
  expect(connectUrl('https://neo.example.org'))
    .toBe('neo://connect?server=https%3A%2F%2Fneo.example.org')
})

it('on Windows the button and the hint say so, and no Mac-only promise is made', () => {
  render(<DesktopAppPane initial={FULL} arch="arm64" platform="windows" />)
  const a = screen.getByTestId('connect-mac')
  expect(a.textContent).toContain('Connect this PC')
  expect(a.textContent).not.toContain('Mac')
  expect(a.getAttribute('href')).toBe(connectUrl(window.location.origin))
  expect(screen.getByTestId('desktop-app-pane').textContent).toContain('it works on a Mac too')
  expect(screen.queryByTestId('old-echo-note')).toBeNull()
})

it('on Windows the big button is the Windows download, and Mac is the other one', () => {
  render(<DesktopAppPane initial={FULL} arch="arm64" platform="windows" />)
  const win = screen.getByTestId('win-download')
  expect(win.textContent).toContain('Download Neo for Windows')
  expect(win.getAttribute('href')).toBe('/static/desktop/Neo-Setup.exe')
  const mac = screen.getByTestId('mac-primary')
  expect(mac.textContent).not.toContain('Download Neo for Mac')
  expect(win.compareDocumentPosition(mac) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(screen.getByTestId('win-steps').textContent).toContain('installer')
})

it('on Windows without a Windows build the Mac download is still offered', () => {
  render(<DesktopAppPane initial={{ ...FULL, win: false, win_installer: null }} arch="arm64" platform="windows" />)
  expect(screen.getByTestId('mac-primary')).toBeTruthy()
  expect(screen.queryByTestId('win-steps')).toBeNull()
})

it.each(['ios', 'android', 'other'] as const)('on %s nothing is called this Mac or this PC, and there is no dead Connect button', platform => {
  render(<DesktopAppPane initial={FULL} arch="arm64" platform={platform} />)
  expect(screen.queryByTestId('connect-mac')).toBeNull()
  expect(screen.queryByTestId('old-echo-note')).toBeNull()
  const pane = screen.getByTestId('desktop-app-pane').textContent || ''
  expect(pane).not.toMatch(/this (Mac|PC)|this computer/)
  expect(screen.getByTestId('connect-elsewhere').textContent).toContain('Mac and Windows computers')
  // Both downloads stay, to fetch for another computer.
  expect(screen.getByTestId('mac-primary')).toBeTruthy()
  expect(screen.getByTestId('win-download')).toBeTruthy()
})

it('on a Mac the wording is unchanged', () => {
  render(<DesktopAppPane initial={FULL} arch="arm64" platform="mac" />)
  expect(screen.getByTestId('mac-primary').textContent).toContain('Download Neo for Mac')
  expect(screen.getByTestId('win-download').textContent).toContain('Download for Windows')
  expect(screen.queryByTestId('win-steps')).toBeNull()
  expect(screen.getByTestId('connect-mac').textContent).toContain('Connect this Mac')
  expect(screen.getByTestId('desktop-app-pane').textContent).toContain('it works on Windows too')
  expect(screen.getByTestId('old-echo-note')).toBeTruthy()
})

it('says Neo offers to remove older copies itself (no manual removal steps)', () => {
  render(<DesktopAppPane initial={FULL} arch="arm64" platform="mac" />)
  const note = screen.getByTestId('old-echo-note').textContent || ''
  expect(note).toContain('If an older Neo or Neo app is on this Mac, Neo will offer to remove it the first time it opens.')
  expect(note).not.toMatch(/quit it|delete it|drag/i)
})

it('is a Settings pane every member sees', () => {
  const panes = groupsForRole(false).flatMap(g => g.panes)
  expect(panes.find(p => p.slug === 'desktop')?.label).toBe('Desktop app')
})

it('no one-click Mac zip but the install script is here: Mac users get the Terminal line, not a dead end', () => {
  // Production: Echo-mac-*.tgz + install.sh published, no Neo-mac-*.zip.
  render(<DesktopAppPane initial={{ mac: true, win: true, win_installer: 'Echo-Setup.exe' }} arch="arm64" platform="mac" />)
  expect(screen.queryByTestId('desktop-none')).toBeNull()
  expect(screen.queryByTestId('mac-primary')).toBeNull()
  expect(screen.getByTestId('mac-script').textContent).toContain('/static/desktop/install.sh | bash')
  expect(screen.getByTestId('connect-mac')).toBeTruthy()
  expect(hasDesktopDownloads({ mac: true })).toBe(true)
})

it('a one-click Mac zip wins over the script', () => {
  render(<DesktopAppPane initial={{ mac: true, mac_zip_arm64: 'Neo-mac-AppleSilicon.zip' }} arch="arm64" />)
  expect(screen.getByTestId('mac-primary')).toBeTruthy()
  expect(screen.queryByTestId('mac-script')).toBeNull()
})

it('without a Windows build nothing says there is one', () => {
  const none = { ...FULL, win: false, win_installer: null }
  const { unmount } = render(<DesktopAppPane initial={none} arch="arm64" platform="mac" />)
  expect(screen.getByTestId('desktop-app-pane').textContent).not.toContain('Windows')
  unmount()
  render(<DesktopAppPane initial={none} arch="arm64" platform="ios" />)
  expect(screen.getByTestId('connect-elsewhere').textContent).toContain('Windows is coming soon')
})
