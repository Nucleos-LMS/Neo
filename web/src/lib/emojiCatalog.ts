/**
 * The full emoji catalog, grouped by category, for the reaction picker's
 * browse grid.
 *
 * Loaded LAZILY: the dataset is ~240 KB of JSON, so it is a dynamic import
 * that becomes its own chunk and is fetched only the first time someone
 * opens the picker — never on page load. The promise is cached, so every
 * later open is instant.
 *
 * Emoji newer than MAX_EMOJI_VERSION are dropped: those render as empty
 * boxes on any OS that hasn't shipped the font yet, which is worse than not
 * offering them. Search (searchEmojis) is unaffected.
 */

export type CatalogEmoji = { emoji: string; name: string }
export type CatalogCategory = { key: string; name: string; emojis: CatalogEmoji[] }

const MAX_EMOJI_VERSION = 15.0

/** The order the browse grid shows categories in (the dataset's own order,
 *  minus `custom` and `suggested`, which this app doesn't use). */
export const CATEGORY_ORDER = [
  'smileys_people',
  'animals_nature',
  'food_drink',
  'travel_places',
  'activities',
  'objects',
  'symbols',
  'flags',
] as const

/** One representative emoji per category, for the jump tabs. */
export const CATEGORY_ICONS: Record<string, string> = {
  smileys_people: '😀',
  animals_nature: '🐻',
  food_drink: '🍔',
  travel_places: '✈️',
  activities: '⚽',
  objects: '💡',
  symbols: '❤️',
  flags: '🏳️',
}

export function unifiedToNative(unified: string): string {
  return unified
    .split('-')
    .map(h => String.fromCodePoint(parseInt(h, 16)))
    .join('')
}

type RawEmoji = { n: string[]; u: string; a: string }
type RawData = {
  categories: Record<string, { name: string } | undefined>
  emojis: Record<string, RawEmoji[] | undefined>
}

export function buildCatalog(data: RawData): CatalogCategory[] {
  return CATEGORY_ORDER.map(key => {
    const raw = data.emojis[key] ?? []
    const label = data.categories[key]?.name ?? key
    return {
      key,
      name: label.charAt(0).toUpperCase() + label.slice(1),
      emojis: raw
        .filter(e => !(parseFloat(e.a) > MAX_EMOJI_VERSION))
        .map(e => ({ emoji: unifiedToNative(e.u), name: e.n[e.n.length - 1] ?? '' })),
    }
  }).filter(c => c.emojis.length > 0)
}

let pending: Promise<CatalogCategory[]> | null = null

export function loadEmojiCatalog(): Promise<CatalogCategory[]> {
  if (!pending) {
    pending = import('emoji-picker-react/data/emojis-en')
      .then(m => buildCatalog(m.default as unknown as RawData))
      .catch(err => {
        pending = null // let the next open retry
        throw err
      })
  }
  return pending
}
