// Landing screenshots: same as vite.preview.config.ts, but the api stub is the
// FICTIONAL landingStub.ts (the landing is public). Open /preview-landing.html.
// PREVIEW-ONLY vite config. `vite --config vite.preview.config.ts` serves
// preview.html, which mounts ONE component against a hand-written stub of
// ../lib/api, so a UI change can be LOOKED AT without a logged-in session.
//
// Why this exists: the only way to see a change in this SPA was
// the real app, which needs a session cookie; mine expires, and stubbing
// /api/** wholesale trips the app's error boundary on shapes it does not
// recognise. So UI work kept shipping on "it builds and the nesting is
// right", which is how a control ends up invisible in production (the card
// footer regressed three times in one day that way). It is not part of the
// product build: `npm run build` reads index.html and never sees this file.
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  // Any component importing '../lib/api' gets the stub instead, so the
  // preview needs no server, no session and no network.
  resolve: { alias: [
    { find: /^\.\.\/lib\/api$/, replacement: '/src/__preview__/landingStub.ts' },
    { find: /^\.\.\/\.\.\/lib\/api$/, replacement: '/src/__preview__/landingStub.ts' },
  ] },
  server: { host: '127.0.0.1', port: 5198, strictPort: true },
})
