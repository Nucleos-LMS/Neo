import { useMemo, useState } from 'react'
import { autoIcon } from '../lib/appIcon'

// Official multi-color brand logos, self-hosted at /app/logos/*.svg (CSP-safe).
// Matched by keyword, specific before generic, so "Google Drive" hits drive
// (not google) and "Microsoft Graph" hits microsoft. Lifted out of
// IntegrationsPage so the Home dashboard cards share the exact same icon
// treatment as the connections list.
const LOGO_RULES: [RegExp, string][] = [
  [/slack/, 'slack'],
  [/notion/, 'notion'],
  [/figma/, 'figma'],
  [/clickup/, 'clickup'],
  [/quickbooks|intuit/, 'quickbooks'],
  [/hubspot/, 'hubspot'],
  [/salesforce/, 'salesforce'],
  [/webflow/, 'webflow'],
  [/teams/, 'teams'],
  [/onedrive/, 'onedrive'],
  [/drive/, 'drive'],
  [/calendar/, 'calendar'],
  [/gmail/, 'gmail'],
  [/outlook|microsoft|m365|o365|graph/, 'microsoft'],
  [/google/, 'google'],
  // Superhuman + SharePoint have no fetchable official logo here — they fall
  // through to the pipeline logo or a glyph rather than borrowing Gmail's /
  // OneDrive's (which would be wrong).
]

export function logoFor(slug: string, name: string): string | null {
  const k = `${slug} ${name}`.toLowerCase()
  for (const [re, file] of LOGO_RULES) if (re.test(k)) return file
  return null
}

// The same shape gate the server applies (neo/web/org_logos.judge), checked
// again on the LOADED pixels: a logo cached by an older build, or a URL that
// now answers with something else, must not render as a speck or a squashed
// wordmark (Avery: "make sure it actually gets it right").
export const MIN_SIDE = 32
export const MAX_ASPECT = 1.45

export function looksLikeMark(w: number, h: number): boolean {
  if (!w || !h) return true // unknown size (some engines report 0): don't punish
  return Math.min(w, h) >= MIN_SIDE && Math.max(w, h) / Math.min(w, h) <= MAX_ASPECT
}

/** An app's icon. Candidates in order: the bundled official svg, the logo
 *  pipeline's verified image, then a glyph. A candidate that fails to load,
 *  or loads in the wrong shape, falls through to the next one; the last
 *  resort is a glyph, never a letter. `small` renders the 32px row variant
 *  (Home picker rows); default is the 44px app-icon tile. */
export function AppLogo({
  slug,
  name,
  iconUrl,
  small,
}: {
  slug: string
  name: string
  iconUrl?: string | null
  small?: boolean
}) {
  // Bundled first: the pipeline once returned WORDMARKS for
  // some brands (microsoft.com is a 250x54 grey "Microsoft").
  const bundled = logoFor(slug, name)
  const candidates = useMemo(() => {
    const out: string[] = []
    if (bundled) out.push(`${import.meta.env.BASE_URL}logos/${bundled}.svg`)
    if (iconUrl) out.push(iconUrl)
    return out
  }, [bundled, iconUrl])
  const [failed, setFailed] = useState<string[]>([])
  const src = candidates.find(c => !failed.includes(c)) ?? null
  const fail = (c: string) => setFailed(f => (f.includes(c) ? f : [...f, c]))

  const tile = small
    ? 'grid size-8 shrink-0 place-items-center overflow-hidden rounded-xl'
    : 'grid size-11 shrink-0 place-items-center overflow-hidden rounded-2xl'
  if (src) {
    return (
      <span className={`${tile} bg-paper shadow-soft ring-1 ring-line`}>
        <img
          key={src}
          src={src}
          alt=""
          className={small ? 'size-5 object-contain' : 'size-7 object-contain'}
          loading="lazy"
          onError={() => fail(src)}
          onLoad={e => {
            // Bundled svgs are hand-checked; only pipeline rasters are judged.
            if (src !== iconUrl) return
            const img = e.currentTarget
            if (!looksLikeMark(img.naturalWidth, img.naturalHeight)) fail(src)
          }}
        />
      </span>
    )
  }
  const ic = autoIcon({ slug, display_name: name })
  const Icon = ic.kind === 'glyph' ? ic.Icon : null
  return (
    <span data-testid="app-logo-glyph" className={`${tile} ${ic.tone} shadow-soft ring-1 ring-line`}>
      {Icon && <Icon size={small ? 18 : 26} weight="duotone" />}
    </span>
  )
}
