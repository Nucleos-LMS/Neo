import { expect, it } from 'vitest'
import { detectPlatform, hasNativeApp, isNativeShell, isStandaloneApp, clientSurface } from './platform'

const MAC = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15'

it('iPad in desktop mode (Mac UA + touch) is iOS, a real Mac is mac', () => {
  expect(detectPlatform({ ua: MAC, maxTouchPoints: 5 })).toBe('ios')
  expect(detectPlatform({ ua: MAC, maxTouchPoints: 0 })).toBe('mac')
  expect(detectPlatform({ ua: MAC + ' Neo/0.8.3 Electron/33.0.0', maxTouchPoints: 0 })).toBe('mac')
})

it('iPhone, Android, Windows, Linux', () => {
  expect(detectPlatform({ ua: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)', maxTouchPoints: 5 })).toBe('ios')
  expect(detectPlatform({ ua: 'Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile', maxTouchPoints: 5 })).toBe('android')
  expect(detectPlatform({ ua: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', maxTouchPoints: 10 })).toBe('windows')
  expect(detectPlatform({ ua: 'Mozilla/5.0 (X11; Linux x86_64)', maxTouchPoints: 0 })).toBe('other')
})

it('only Mac and Windows have a native app to offer', () => {
  expect(hasNativeApp('mac')).toBe(true)
  expect(hasNativeApp('windows')).toBe(true)
  expect(hasNativeApp('ios')).toBe(false)
  expect(hasNativeApp('other')).toBe(false)
})


// Avery: the TestFlight app was shown the iOS PWA "Add to Home Screen" card.
it('the native Capacitor shell counts as installed, not an iPad browser', () => {
  const w = window as unknown as { Capacitor?: unknown }
  expect(isNativeShell()).toBe(false)
  w.Capacitor = { isNativePlatform: () => true }
  try {
    expect(isNativeShell()).toBe(true)
    expect(isStandaloneApp()).toBe(true)
    expect(clientSurface()).toBe('native')
  } finally { delete w.Capacitor }
  // Capacitor's web build reports isNativePlatform() false: still a browser.
  w.Capacitor = { isNativePlatform: () => false }
  try { expect(isNativeShell()).toBe(false) } finally { delete w.Capacitor }
})
