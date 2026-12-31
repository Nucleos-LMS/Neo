import type { ModelOption } from './api'

/** The rows a picker shows, and which one is selected. When the default row
 *  runs a model that is also listed, the two would read as the same model
 *  twice, so the listed one folds into the default row; a value pinned to that
 *  id selects it. With no default row on offer (the org's allowlist dropped
 *  it), or a default that is not listed, every row stays. */
export function foldDefaultRow(options: ModelOption[], value: string): { rows: ModelOption[]; selected: string } {
  const dflt = options.find(o => o.id === '')
  const twin = dflt?.resolves_to ? options.find(o => o.id === dflt.resolves_to) : undefined
  if (!twin) return { rows: options, selected: value }
  return {
    rows: options.filter(o => o !== twin)
      .map(o => (o === dflt ? { ...o, label: twin.label, provider: twin.provider } : o)),
    selected: value === twin.id ? '' : value,
  }
}
