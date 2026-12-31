/** The glass variant of an internal app's logo URL. The server turns a drawn
 *  logo's full-bleed background see-through and leaves the mark solid; a
 *  shipped raster comes back unchanged. */
export function glassLogo(url: string): string {
  return url + (url.includes('?') ? '&' : '?') + 'glass=1'
}

/** "device_lab" -> "Device Lab": what to call an app before its record has
 *  loaded, instead of showing the raw slug. */
export function prettySlug(slug: string): string {
  return slug.split(/[_-]+/).filter(Boolean).map(w => w[0].toUpperCase() + w.slice(1)).join(' ') || slug
}
