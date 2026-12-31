import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

/* Separate from vite.config.ts on purpose.
 *
 * vite.config.ts is what builds the bundle that ships to prod (and what the
 * deploy runbook invokes as a bare `npx vite build`). Hanging a `test` key
 * off it would put the test toolchain in the production build's dependency
 * path for no gain; a wrong move there breaks the deploy, not just the
 * suite. The BUILD_VERSION plugin is deliberately absent here — tests have
 * no business minting a build stamp.
 */
export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test/setup.ts'],
    include: ['src/**/*.{test,spec}.{ts,tsx}'],
    css: false,
    // The page suite mounts the full app chrome; 5s was not enough on a
    // loaded box and the file failed ~1 run in 3 for timing, not markup.
    testTimeout: 20000,
  },
})
