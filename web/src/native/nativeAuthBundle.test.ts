// @vitest-environment node
/**
 * /app/native-auth.js must load NOTHING but the native sign-in code.
 *
 * The server-rendered /login page loads it inside the iOS app. When main.tsx
 * reached nativeAuth through a dynamic import(), the bundler put the namespace
 * helper that import needs in the MAIN chunk, so native-auth.js began with
 * `import ... from "./main-<hash>.js"`. Loading /login then booted the whole
 * SPA, its first /api call got a 401, api.ts sent the page to /login, and the
 * TestFlight app flashed black about every 300 ms, signed out, before a tap.
 *
 * This builds the real bundle (vite.config.ts, nothing written to disk) and
 * walks native-auth.js's static imports.
 */
import { describe, expect, it } from 'vitest'
import { build } from 'vite'
import { fileURLToPath } from 'node:url'
import path from 'node:path'

interface OutChunk { type: 'chunk' | 'asset'; fileName: string; name?: string; isEntry?: boolean;
  imports?: string[]; dynamicImports?: string[]; code?: string }

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..')

describe('native-auth.js bundle', () => {
  it('never pulls in the SPA entry chunk', async () => {
    const out = (await build({
      root: ROOT, configFile: path.join(ROOT, 'vite.config.ts'), logLevel: 'silent',
      build: { write: false, emptyOutDir: false },
    })) as unknown as { output: OutChunk[] } | { output: OutChunk[] }[]
    const outputs = (Array.isArray(out) ? out : [out]).flatMap((o) => o.output)
    const byName = new Map(outputs.map((c) => [c.fileName, c]))
    const entry = byName.get('native-auth.js')
    expect(entry, 'native-auth.js must be emitted under its stable name').toBeTruthy()
    const main = outputs.find((c) => c.type === 'chunk' && c.isEntry && c.name === 'main')
    expect(main).toBeTruthy()
    const seen = new Set<string>()
    const walk = (f: string) => {
      if (seen.has(f)) return
      seen.add(f)
      for (const i of byName.get(f)?.imports ?? []) walk(i)
    }
    walk('native-auth.js')
    expect([...seen]).not.toContain(main!.fileName)
    // Nothing it loads may talk to the API (a 401 there is what redirects).
    for (const f of seen) expect(byName.get(f)?.code ?? '').not.toMatch(/\/api\//)
  }, 120_000)
})
