import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'

/** The one build stamp, computed once. It is BOTH written to dist/version.json
 *  (what the server serves as the currently-deployed version) AND compiled
 *  into the bundle as __NEO_BUILD_VERSION__ (what THIS window is running).
 *
 *  UpdateToast used to learn its own version by fetching version.json on
 *  mount and remembering the first successful answer. If that first fetch
 *  failed — offline for a moment, a blip at load — the next poll adopted
 *  whatever was live as the baseline, so a window open across a deploy could
 *  never tell it was stale: no toast, no refresh, indefinitely.
 *  A bundle that knows its own version has no such race. */
const BUILD_VERSION = String(Date.now())

function buildVersion(): Plugin {
  return {
    name: 'echo-build-version',
    generateBundle() {
      this.emitFile({
        type: 'asset',
        fileName: 'version.json',
        source: JSON.stringify({ v: BUILD_VERSION }),
      })
    },
  }
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [react(), buildVersion()],
  // The running bundle's own identity — compared against the deployed
  // version.json. Must stay in sync with the plugin above (same constant).
  define: { __NEO_BUILD_VERSION__: JSON.stringify(BUILD_VERSION) },
  // Production app is served from <host>/app/ (the old Jinja app
  // stays at root during migration). All asset URLs are rewritten to /app/.
  base: '/app/',
  build: {
    rollupOptions: {
      input: {
        main: 'index.html',
        // iOS app only (M1b): the server-rendered /login page loads
        // /app/native-auth.js inside the app so its Google / Microsoft buttons
        // open the native auth sheet. A STABLE name (no hash) because a Jinja
        // template links it; everything else keeps the hashed default.
        'native-auth': 'src/native/nativeAuthEntry.ts',
      },
      output: {
        entryFileNames: (chunk) =>
          chunk.name === 'native-auth' ? 'native-auth.js' : 'assets/[name]-[hash].js',
      },
    },
  },
  server: {
    // Dev convenience: proxy the JSON API to the local backend so the
    // same-origin `/api` fetches work under `vite dev`.
    proxy: {
      '/api': 'http://localhost:8000',
      '/auth': 'http://localhost:8000',
    },
  },
})
