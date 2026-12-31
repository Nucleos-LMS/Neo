/**
 * Pure logic for the "Phone numbers" settings section (PSTN auth slice 2).
 * A registered + VERIFIED number signs you in when you call your org's
 * line; verification is a 6-digit code we CALL you with by default (SMS from
 * our numbers is undeliverable to US mobiles until 10DLC), or text on
 * request. The server is the authority — this
 * mirrors its normalization only so the input can say "that's not a number"
 * before a round trip, and maps its machine codes to human copy.
 */

/** Same rule as neo/channels/voice/phone_auth.normalize: E.164, US-biased. */
export function normalizeE164(raw: string): string | null {
  const s = (raw || '').trim()
  if (!s) return null
  const digits = s.replace(/\D/g, '')
  if (!digits) return null
  if (s.startsWith('+')) return digits.length >= 7 && digits.length <= 15 ? `+${digits}` : null
  if (digits.length === 10) return `+1${digits}`
  if (digits.length === 11 && digits.startsWith('1')) return `+${digits}`
  return null
}

/** "+14135550100" → "+1 (413) 555-0100"; anything else is shown as stored. */
export function formatPhone(e164: string): string {
  const m = /^\+1(\d{3})(\d{3})(\d{4})$/.exec(e164)
  return m ? `+1 (${m[1]}) ${m[2]}-${m[3]}` : e164
}

/** Digits only, at most 6 — what the code box keeps as you type/paste. */
export function cleanCode(raw: string): string {
  return (raw || '').replace(/\D/g, '').slice(0, 6)
}

export function codeComplete(code: string): boolean {
  return /^\d{6}$/.test(code)
}

/** Human copy for a /api/phone error code. */
export function phoneErrorCopy(code: string | undefined, payload?: unknown): string {
  const p = (payload && typeof payload === 'object' ? payload : {}) as Record<string, unknown>
  const retry = typeof p.retry_after === 'number' ? p.retry_after : undefined
  const wait = retry
    ? retry >= 3600
      ? ` Try again in about ${Math.ceil(retry / 3600)} h.`
      : retry >= 60
        ? ` Try again in ${Math.ceil(retry / 60)} min.`
        : ` Try again in ${retry} s.`
    : ''
  switch (code) {
    case 'invalid_number':
      return 'That doesn’t look like a phone number. Use the full number, e.g. +14135550100.'
    case 'number_taken':
      return 'That number is already connected to another account.'
    case 'throttled':
    case 'rate_limited':
      return `Too many tries.${wait || ' Try again later.'}`
    case 'send_failed':
      return p.channel === 'sms'
        ? 'We couldn’t send the text. Check the number, or have us call you instead.'
        : 'We couldn’t place the call. Check the number and try again.'
    case 'invalid_channel':
      return 'Pick a call or a text.'
    case 'wrong_code': {
      const left = typeof p.attempts_left === 'number' ? p.attempts_left : undefined
      return left !== undefined
        ? `That code isn’t right. ${left} ${left === 1 ? 'try' : 'tries'} left.`
        : 'That code isn’t right.'
    }
    case 'expired':
      return 'That code expired. Send a new one.'
    case 'too_many_attempts':
      return 'Too many wrong codes — that one is dead. Send a new one.'
    case 'no_code':
      return 'No code is waiting for this number. Send a new one.'
    case 'malformed':
      return 'Codes are 6 digits.'
    case 'not_found':
      return 'That number isn’t on your account.'
    default:
      return 'Something went wrong. Please try again.'
  }
}

export type PhoneNumberRow = {
  number: string
  verified: boolean
  created_at: number
  pending?: { expires_at: number; attempts_left: number } | null
}

/** Unverified rows first (they need action), then by when they were added. */
export function sortNumbers(rows: PhoneNumberRow[]): PhoneNumberRow[] {
  return [...rows].sort((a, b) =>
    a.verified === b.verified ? a.created_at - b.created_at : a.verified ? 1 : -1,
  )
}

/** How the code is delivered. "call" is the default (and the primary button). */
export type VerifyChannel = 'call' | 'sms'

/** What we're about to do, said BEFORE the tap. */
export function sendCodeCopy(number: string, channel: VerifyChannel): string {
  const n = formatPhone(number)
  return channel === 'sms'
    ? `We'll text ${n} a 6-digit code.`
    : `We'll call ${n} and read you a 6-digit code.`
}

/** What just happened, said AFTER the server confirmed the send. */
export function codeSentCopy(number: string, channel: VerifyChannel | undefined): string {
  const n = formatPhone(number)
  return channel === 'sms'
    ? `We texted a code to ${n}. Enter it below.`
    : `We're calling ${n} now. Enter the code you hear.`
}
