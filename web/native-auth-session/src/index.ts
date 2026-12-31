/**
 * neo-auth-session: Capacitor 6 plugin entry (iOS only). The app's web code
 * uses the self-contained caller in ../../src/native/nativeAuth.ts (which
 * reaches the plugin through window.Capacitor so it also runs on the
 * server-rendered /login page); this file exists so the package is a complete
 * plugin. Keep the interface in lockstep. Native half: ios/NeoAuthSessionPlugin.swift
 */
import { registerPlugin } from '@capacitor/core'

export interface NeoAuthSessionPlugin {
  /** Open `url` (https only) in ASWebAuthenticationSession; resolves with the
   *  callback URL once the flow redirects to `callbackScheme`://. Rejects with
   *  code "canceled" when the user closes the sheet. */
  start(options: { url: string; callbackScheme: string; ephemeral?: boolean }): Promise<{ url: string }>
}

export const NeoAuthSession = registerPlugin<NeoAuthSessionPlugin>('NeoAuthSession')
