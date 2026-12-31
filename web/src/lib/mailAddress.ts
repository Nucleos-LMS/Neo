/**
 * Who a recipient field names, read exactly as the server reads it before it
 * sends (`mail_people` in neo/core/card_view.py). Both are tested with
 * neo/web/tests/mail_address_cases.json: change them together.
 */

export type MailPerson = {
  /** The one address the mail goes to; null when it is not plainly one. */
  address: string | null
  name: string
  /** What to show: the address, or the entry as written when unreadable. */
  raw: string
}

const PLAIN = /^[^\s@<>,;:"()[\]\\]+@[^\s@<>,;:"()[\]\\]+$/
const NAMED = /^([^<>]*)<([^<>]*)>$/
const HIDDEN = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u
const strip = (s: string) => s.replace(/^[ \t\r\n]+|[ \t\r\n]+$/g, '')

function person(text: string, name = ''): MailPerson {
  const raw = strip(text.replace(/[ \t\r\n]+/g, ' '))
  const m = NAMED.exec(raw)
  const address = m ? strip(m[2]) : raw
  let ok = PLAIN.test(address) && !HIDDEN.test(address)
  const names = [m ? m[1] : '', name].map(n => n.replace(/^[ "']+|[ "']+$/g, ''))
  // A name that is itself another address is how a card gets misread.
  if (names.some(n => n.includes('@') && n.toLowerCase() !== address.toLowerCase())) ok = false
  const shown = name && raw ? `${name} <${raw}>` : raw || name
  return {
    address: ok ? address : null,
    name: names.find(Boolean) ?? '',
    raw: ok ? address : strip(shown.replace(/\s+/g, ' ')),
  }
}

/** Split at "," and ";", keeping 'Last, First <a@b>' together. */
function peopleIn(text: string): MailPerson[] {
  let parts: string[] = []
  if (!text.includes('@')) parts = [text]
  else {
    for (const piece of text.split(/[,;]/)) {
      const last = parts[parts.length - 1]
      if (last !== undefined && strip(last) && !last.includes('@') && piece.includes('<')) {
        parts[parts.length - 1] += `,${piece}`
      } else parts.push(piece)
    }
  }
  return parts.filter(p => strip(p)).map(p => person(p))
}

export function mailPeople(value: unknown): MailPerson[] {
  if (value == null) return []
  if (typeof value === 'string' && !value.includes('@')) {
    return value.split(/[,;]/).filter(p => strip(p)).map(p => person(p))
  }
  return (Array.isArray(value) ? value : [value]).flatMap((v: unknown): MailPerson[] => {
    if (v == null) return []
    if (typeof v !== 'object') return peopleIn(String(v))
    const o = v as Record<string, unknown>
    const at = strip(String(o.email || o.address || ''))
    const name = strip(String(o.name || ''))
    if (at) return [person(at, name)]
    return name ? peopleIn(name) : []
  })
}

/** The domain the mail really goes to. */
export function mailDomain(address: string): string {
  return address.slice(address.lastIndexOf('@') + 1).toLowerCase()
}
