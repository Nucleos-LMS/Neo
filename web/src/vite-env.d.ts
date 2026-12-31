/// <reference types="vite/client" />

/** Build stamp compiled in by vite.config.ts's `define`. Identifies the
 *  version THIS bundle is, so UpdateToast can compare it against the
 *  deployed /app/version.json without having to guess its own identity. */
declare const __NEO_BUILD_VERSION__: string
