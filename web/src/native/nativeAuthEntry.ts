// Built as /app/native-auth.js (vite.config.ts) for the server-rendered /login
// page, which loads it only inside the iOS app (login.html, native_app).
import { installNativeSignIn } from './nativeAuth'
import { installServerChoice } from './serverChoice'

installNativeSignIn()
// "Use a different server" -- only when the build listed NEO_ALT_BASE_URLS.
installServerChoice()
