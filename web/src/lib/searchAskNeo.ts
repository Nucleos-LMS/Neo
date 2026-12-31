/* "Search with AI — Ask Neo" on an empty task search (Avery:
 * "if nothing's found, it should show an 'Ask Neo / Search with AI'
 * button, which opens a new thread to do the search"). The thread is opened
 * by useStartNeoTask (pages/home/shared) — the same seeded, force_new chat
 * Home's Ask Neo buttons use. */

/** Ask Neo appears only for a finished search that found nothing: never for an
 *  empty box, never while a search is still in flight. */
export function showAskNeo(
  query: string,
  searchResults: number[] | null,
  searching: boolean,
  shown: number,
): boolean {
  return !!query.trim() && searchResults !== null && !searching && shown === 0
}

/** The opening message of an Ask Neo search thread. */
export function askNeoSearchPrompt(query: string): string {
  return `Search my tasks, mail and notes for: "${query.trim()}"`
}

