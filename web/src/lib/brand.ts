/** Product + assistant naming for the SPA.
 *
 *  The product is "Neo". The assistant's display name is per deployment
 *  (org setting `assistant_name`, served on /api/me as `org.assistant_name`)
 *  and defaults to the product name. getMe() records it here the first time
 *  /api/me answers, so any render after sign-in names the assistant the way
 *  the org configured it; before that (or offline) it reads "Neo". */
export const PRODUCT_NAME = 'Neo'

let _assistant = PRODUCT_NAME

export function assistantName(): string {
  return _assistant
}

export function setAssistantName(name: string | null | undefined): void {
  const n = (name || '').trim()
  _assistant = n || PRODUCT_NAME
}
