import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'

const getSettings = vi.fn()
const updateSettings = vi.fn()
vi.mock('../lib/api', () => ({
  getSettings: (...a: unknown[]) => getSettings(...a),
  updateSettings: (...a: unknown[]) => updateSettings(...a),
}))

import { HandsFreeSettings } from './HandsFreeSettings'
import { threadAlertsSetting } from '../lib/threadAlerts'
import { dictationAutoSendSetting, dictationKeepListeningSetting } from '../lib/dictationAutoSend'
import { sentChimeSetting } from '../lib/sentChime'
import { voiceMediaHooksSetting } from '../lib/voiceHooks'

describe('HandsFreeSettings', () => {
  beforeEach(() => {
    localStorage.clear()
    getSettings.mockReset()
    updateSettings.mockReset()
  })

  it('shows the toggle ON by default (setting absent)', async () => {
    getSettings.mockResolvedValue({ settings: {} })
    render(<HandsFreeSettings />)
    const sw = await screen.findByRole('switch', { name: 'Alerts from other threads in hands-free' })
    expect(sw.getAttribute('aria-checked')).toBe('true')
  })

  it('flipping it PATCHes handsfree_thread_alerts and updates the cache', async () => {
    getSettings.mockResolvedValue({ settings: { handsfree_thread_alerts: true } })
    updateSettings.mockResolvedValue({ ok: true, settings: { handsfree_thread_alerts: false } })
    render(<HandsFreeSettings />)
    const sw = await screen.findByRole('switch', { name: 'Alerts from other threads in hands-free' })
    fireEvent.click(sw)
    await waitFor(() => expect(sw.getAttribute('aria-checked')).toBe('false'))
    expect(updateSettings).toHaveBeenCalledWith({ handsfree_thread_alerts: false })
    expect(threadAlertsSetting()).toBe(false)
  })

  it('reflects a stored OFF', async () => {
    getSettings.mockResolvedValue({ settings: { handsfree_thread_alerts: false } })
    render(<HandsFreeSettings />)
    const sw = await screen.findByRole('switch', { name: 'Alerts from other threads in hands-free' })
    expect(sw.getAttribute('aria-checked')).toBe('false')
    expect(threadAlertsSetting()).toBe(false)
  })

  it('Auto-send in mic mode: OFF by default; flipping it PATCHes dictation_auto_send', async () => {
    getSettings.mockResolvedValue({ settings: {} })
    updateSettings.mockResolvedValue({ ok: true, settings: { dictation_auto_send: true } })
    render(<HandsFreeSettings />)
    const sw = await screen.findByRole('switch', { name: 'Auto-send in mic mode' })
    expect(sw.getAttribute('aria-checked')).toBe('false')
    expect(dictationAutoSendSetting()).toBe(false)
    fireEvent.click(sw)
    await waitFor(() => expect(sw.getAttribute('aria-checked')).toBe('true'))
    expect(updateSettings).toHaveBeenCalledWith({ dictation_auto_send: true })
    expect(dictationAutoSendSetting()).toBe(true)
  })

  it('Keep listening: disabled with a hint while auto-send is off, and never PATCHes', async () => {
    getSettings.mockResolvedValue({ settings: { dictation_auto_send: false, dictation_keep_listening: true } })
    render(<HandsFreeSettings />)
    const sw = await screen.findByRole('switch', { name: 'Keep listening after auto-send' })
    expect((sw as HTMLButtonElement).disabled).toBe(true)
    // The stored value is kept (shown), just inert.
    expect(sw.getAttribute('aria-checked')).toBe('true')
    expect(screen.getByTestId('keep-listening-desc').textContent).toBe('Turn on Auto-send first')
    fireEvent.click(sw)
    expect(updateSettings).not.toHaveBeenCalled()
  })

  it('Keep listening: enabled once auto-send is on; flipping it PATCHes dictation_keep_listening', async () => {
    getSettings.mockResolvedValue({ settings: { dictation_auto_send: true } })
    updateSettings.mockResolvedValue({ ok: true, settings: { dictation_auto_send: true, dictation_keep_listening: true } })
    render(<HandsFreeSettings />)
    const sw = await screen.findByRole('switch', { name: 'Keep listening after auto-send' })
    expect((sw as HTMLButtonElement).disabled).toBe(false)
    expect(sw.getAttribute('aria-checked')).toBe('false')
    fireEvent.click(sw)
    await waitFor(() => expect(sw.getAttribute('aria-checked')).toBe('true'))
    expect(updateSettings).toHaveBeenCalledWith({ dictation_keep_listening: true })
    expect(dictationKeepListeningSetting()).toBe(true)
  })

  it('Keep listening: turning auto-send off greys it out again', async () => {
    getSettings.mockResolvedValue({ settings: { dictation_auto_send: true, dictation_keep_listening: true } })
    updateSettings.mockResolvedValue({ ok: true, settings: { dictation_auto_send: false, dictation_keep_listening: true } })
    render(<HandsFreeSettings />)
    const keep = await screen.findByRole('switch', { name: 'Keep listening after auto-send' })
    expect((keep as HTMLButtonElement).disabled).toBe(false)
    fireEvent.click(screen.getByRole('switch', { name: 'Auto-send in mic mode' }))
    await waitFor(() => expect((keep as HTMLButtonElement).disabled).toBe(true))
    expect(keep.getAttribute('aria-checked')).toBe('true')
  })

  it('Play a sound when a message sends: ON by default; flipping it PATCHes sent_chime', async () => {
    getSettings.mockResolvedValue({ settings: {} })
    updateSettings.mockResolvedValue({ ok: true, settings: { sent_chime: false } })
    render(<HandsFreeSettings />)
    const sw = await screen.findByRole('switch', { name: 'Play a sound when a message sends' })
    expect(sw.getAttribute('aria-checked')).toBe('true')
    expect(sentChimeSetting()).toBe(true)
    fireEvent.click(sw)
    await waitFor(() => expect(sw.getAttribute('aria-checked')).toBe('false'))
    expect(updateSettings).toHaveBeenCalledWith({ sent_chime: false })
    expect(sentChimeSetting()).toBe(false)
  })

  it('Let apps react when Neo speaks: OFF by default; flipping it PATCHes voice_media_hooks', async () => {
    getSettings.mockResolvedValue({ settings: {} })
    updateSettings.mockResolvedValue({ ok: true, settings: { voice_media_hooks: true } })
    render(<HandsFreeSettings />)
    const sw = await screen.findByRole('switch', { name: 'Let apps react when Neo speaks' })
    expect(sw.getAttribute('aria-checked')).toBe('false')
    expect(voiceMediaHooksSetting()).toBe(false)
    fireEvent.click(sw)
    await waitFor(() => expect(sw.getAttribute('aria-checked')).toBe('true'))
    expect(updateSettings).toHaveBeenCalledWith({ voice_media_hooks: true })
    expect(voiceMediaHooksSetting()).toBe(true)
  })
})
