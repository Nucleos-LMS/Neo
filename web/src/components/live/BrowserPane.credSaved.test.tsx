import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

// The server sends {t:'cred_offer', action:'saved', id:''} when the password the
// person just typed is already stored. That is a notice, not an offer: it must
// never open the Save prompt (which would answer an empty id).
const src = readFileSync(join(dirname(fileURLToPath(import.meta.url)), 'BrowserPane.tsx'), 'utf8')

describe('BrowserPane cred_offer "saved" notice', () => {
  it('routes action saved to the saved line, before any offer is shown', () => {
    const at = src.indexOf("case 'cred_offer':")
    expect(at).toBeGreaterThan(0)
    const block = src.slice(at, src.indexOf('break', src.indexOf("m.action === 'saved'")) + 5)
    expect(block).toContain("m.action === 'saved'")
    expect(block).toContain('setCredOffer(null)')
    expect(block).toContain("already: true")
    expect(block.indexOf("m.action === 'saved'")).toBeLessThan(block.indexOf('setCredSaved({') + 1)
  })
})
