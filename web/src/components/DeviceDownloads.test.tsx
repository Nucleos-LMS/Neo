import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { DeviceDownloads, deviceDownloadRows, type DesktopAvailability } from './DesktopApp'

const AV: DesktopAvailability = {
  mac: true, win: true, win_installer: 'Echo-Setup.exe', version: '0.8.3',
  mac_zip_arm64: 'Neo-mac-AppleSilicon.zip', mac_zip_x64: 'Neo-mac-Intel.zip',
}

describe('deviceDownloadRows', () => {
  it('lists every device type, with downloads for the computers', () => {
    const rows = deviceDownloadRows(AV, 'ios', 'arm64')
    expect(rows.map(r => r.key).sort()).toEqual(['android', 'ios', 'mac_arm64', 'mac_x64', 'windows'])
    expect(rows.find(r => r.key === 'mac_arm64')!.href).toBe('/static/desktop/Neo-mac-AppleSilicon.zip')
    expect(rows.find(r => r.key === 'mac_x64')!.href).toBe('/static/desktop/Neo-mac-Intel.zip')
    expect(rows.find(r => r.key === 'windows')!.href).toBe('/static/desktop/Echo-Setup.exe')
    expect(rows.find(r => r.key === 'ios')!.href).toBeUndefined()
  })
  it('marks this device and puts it first', () => {
    expect(deviceDownloadRows(AV, 'mac', 'x64')[0]).toMatchObject({ key: 'mac_x64', thisDevice: true })
    expect(deviceDownloadRows(AV, 'mac', 'arm64')[0]).toMatchObject({ key: 'mac_arm64', thisDevice: true })
    expect(deviceDownloadRows(AV, 'windows', 'arm64')[0]).toMatchObject({ key: 'windows', thisDevice: true })
    expect(deviceDownloadRows(AV, 'android', 'arm64')[0]).toMatchObject({ key: 'android', thisDevice: true })
    expect(deviceDownloadRows(AV, 'other', 'arm64').some(r => r.thisDevice)).toBe(false)
  })
  it('a Mac still gets a marked row when only one chip build exists', () => {
    const rows = deviceDownloadRows({ ...AV, mac_zip_x64: null }, 'mac', 'x64')
    expect(rows[0]).toMatchObject({ key: 'mac_arm64', thisDevice: true })
  })
  it('no desktop builds: phone rows only', () => {
    expect(deviceDownloadRows({}, 'mac', 'arm64').map(r => r.key)).toEqual(['ios', 'android'])
  })
})

describe('DeviceDownloads', () => {
  it('renders a Download link per computer and marks this Mac', () => {
    render(<MemoryRouter><DeviceDownloads initial={AV} platform="mac" arch="arm64" /></MemoryRouter>)
    expect(screen.getByTestId('dl-mac_arm64-btn').getAttribute('href')).toBe('/static/desktop/Neo-mac-AppleSilicon.zip')
    expect(screen.getByTestId('dl-mac_x64-btn').getAttribute('href')).toBe('/static/desktop/Neo-mac-Intel.zip')
    expect(screen.getByTestId('dl-windows-btn').getAttribute('href')).toBe('/static/desktop/Echo-Setup.exe')
    expect(screen.getByTestId('dl-ios')).toBeTruthy()
    expect(screen.getByTestId('dl-android')).toBeTruthy()
    expect(screen.getAllByTestId('this-device')).toHaveLength(1)
    expect(screen.getByTestId('dl-mac_arm64').contains(screen.getByTestId('this-device'))).toBe(true)
  })
})
