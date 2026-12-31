/**
 * NeoAudioSession: the hands-free audio session in the native shell.
 *
 * Why it exists: in Safari/the PWA, opening the mic stops
 * whatever else is playing. Inside the native shell, the neo-audio-session
 * plugin (../../native-audio-session) owns the iOS AVAudioSession / Android
 * audio focus, so other apps' audio DUCKS (or MIXES) while hands-free is on,
 * and comes back to full volume when it ends.
 *
 * Self-contained on purpose, like NeoBrowserCapture.ts: the web bundle never
 * imports the plugin package, and on the plain PWA every call here is a no-op,
 * so the web build behaves exactly as before. Mirror interface changes in
 * native-audio-session/src/index.ts.
 */
import { Capacitor, registerPlugin } from '@capacitor/core'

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

type Log = (ev: string, data: Record<string, unknown>) => void

/** Holds the session for hands-free; idempotent, never throws. */
export function createHandsFreeAudio(
  plugin: NeoAudioSessionPlugin | null,
  log: Log = () => {},
) {
  let held: AudioMixMode | null = null
  return {
    /** Native shell only. False on the PWA, where nothing here runs. */
    get available() { return plugin !== null },
    get held() { return held },
    async hold(mode: AudioMixMode = 'duck'): Promise<AudioSessionStatus | null> {
      if (!plugin || held === mode) return null
      held = mode
      try {
        const st = await plugin.configure({ mode })
        log('native_audio_session', { op: 'hold', ...st })
        return st
      } catch (e) {
        held = null
        log('native_audio_session', { op: 'hold', error: String((e as Error)?.message ?? e) })
        return null
      }
    },
    async release(): Promise<AudioSessionStatus | null> {
      if (!plugin || held === null) return null
      held = null
      try {
        const st = await plugin.release()
        log('native_audio_session', { op: 'release', ...st })
        return st
      } catch (e) {
        log('native_audio_session', { op: 'release', error: String((e as Error)?.message ?? e) })
        return null
      }
    },
  }
}

function nativePlugin(): NeoAudioSessionPlugin | null {
  try {
    if (!Capacitor.isNativePlatform() || !Capacitor.isPluginAvailable('NeoAudioSession')) return null
    return registerPlugin<NeoAudioSessionPlugin>('NeoAudioSession')
  } catch {
    return null
  }
}

let shared: ReturnType<typeof createHandsFreeAudio> | null = null
/** The app-wide instance. `log` is bound on first use. */
export function handsFreeAudio(log?: Log) {
  if (!shared) shared = createHandsFreeAudio(nativePlugin(), log)
  return shared
}
