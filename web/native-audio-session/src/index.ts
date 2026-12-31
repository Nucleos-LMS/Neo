/**
 * neo-audio-session: Capacitor 6 plugin entry. The app's web bundle uses the
 * self-contained mirror in ../../src/native/NeoAudioSession.ts; this file
 * exists so the package is a complete plugin. Keep the interface in lockstep.
 * Native halves: ios/NeoAudioSessionPlugin.swift, android/.../NeoAudioSessionPlugin.kt
 */
import { registerPlugin } from '@capacitor/core'

export type AudioMixMode = 'duck' | 'mix'

export interface AudioSessionStatus {
  held: boolean
  mode: AudioMixMode | null
  category?: string
  ducksOthers?: boolean
  mixesWithOthers?: boolean
  otherAudioPlaying?: boolean
  route?: string[]
  reasserts?: number
}

export interface NeoAudioSessionPlugin {
  configure(options: { mode: AudioMixMode }): Promise<AudioSessionStatus>
  release(): Promise<AudioSessionStatus>
  status(): Promise<AudioSessionStatus>
}

export const NeoAudioSession = registerPlugin<NeoAudioSessionPlugin>('NeoAudioSession')
