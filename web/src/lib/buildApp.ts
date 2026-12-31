/** The seeded first message of a "build me a Neo app" task. Shared by the
 *  Build built-in app (Apps grid) and + Add app → Build a Neo app, so the two
 *  doors can never start differently-scoped tasks. */
export const BUILD_APP_PROMPT =
  'I want to build a new Neo app. Ask me what it should do and who should ' +
  'be able to use it, then build it as a Neo app owned by me ' +
  '(a runtime app record with its own UI, no change to Neo itself).'
