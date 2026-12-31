/**
 * A card's controls, read from the LIVE DOM — the screen-reader half of
 * hands-free card voice (Avery: "You need a shape that looks at the
 * options on the card and reads them … support them all and future cards").
 *
 * Nothing here knows what an email card or an approval card is. Every card
 * root in the thread carries `data-voice-card="<draft or action id>"`
 * (components/live/MessageList.tsx, one place), and `scanCard` lists what a
 * sighted user could press or fill inside it: enabled visible buttons, text
 * fields, pickers, checkboxes. A new card is voice-operable the day it ships,
 * with zero voice code.
 *
 * Acting is the same handler as tapping BY CONSTRUCTION: a picked button gets
 * `element.click()` (the card's own onClick), a field gets the native value
 * setter + input/change events (the card's own onChange / autosave).
 *
 * Password inputs are recorded only so the caller can say "needs the screen";
 * they are never read out and never filled.
 */

export type ControlKind = 'button' | 'text' | 'select' | 'choice' | 'checkbox' | 'password'

export type ControlOption = { name: string; el: HTMLElement }

export type CardControl = {
  kind: ControlKind
  /** What Neo says for it ("Send", "Subject"). */
  name: string
  /** Other names it answers to ("Add recipient" → also "To"). Lower-cased. */
  aliases: string[]
  el: HTMLElement
  /** Text fields: the current value. Selects/choices: the selected option. */
  value?: string
  /** Selects, radio groups, listboxes, menus. */
  options?: ControlOption[]
  /** Buttons styled as the card's primary/accent action. */
  primary?: boolean
  checked?: boolean
  multiline?: boolean
}

const CONTROL_SELECTOR = [
  'button', '[role="button"]', 'input', 'textarea', 'select',
  '[contenteditable=""]', '[contenteditable="true"]', '[role="textbox"]',
  '[role="radiogroup"]', '[role="listbox"]', '[role="menu"]',
  '[role="radio"]', '[role="option"]', '[role="menuitem"]', '[role="menuitemradio"]',
  '[role="checkbox"]', '[role="switch"]',
].join(',')

const GROUP_ROLES = new Set(['radiogroup', 'listbox', 'menu'])
const ITEM_ROLES = new Set(['radio', 'option', 'menuitem', 'menuitemradio'])
const TEXT_TYPES = new Set(['', 'text', 'email', 'search', 'url', 'tel', 'number',
  'date', 'time', 'datetime-local', 'month', 'week'])

/** Solid fills the design system uses for a card's main action (AccentButton's
 *  ACCENT_FILL, SendButton, ActionConfirmCard's bg-ink). A tint like
 *  `bg-blue/15` is a secondary pill, so the token must match exactly. */
const PRIMARY_FILL = /(?:^|\s)(?:bg-(?:ink|blue|echo|echo-deep|red|teal|green|amber|purple|molten|orange)|text-on-[a-z-]+)(?=\s|$)/

export function squash(s: string | null | undefined): string {
  return (s || '').replace(/\s+/g, ' ').trim()
}

function role(el: Element): string {
  return (el.getAttribute('role') || '').toLowerCase()
}

/** Hidden to a sighted user: `hidden`, aria-hidden, display:none, the
 *  tailwind `hidden`/`sr-only` utilities, or (in a real browser) not rendered. */
export function isHidden(el: Element, root: Element): boolean {
  for (let n: Element | null = el; n; n = n.parentElement) {
    if (n.hasAttribute('hidden') || n.getAttribute('aria-hidden') === 'true') return true
    if (n.hasAttribute('data-voice-ignore')) return true
    const h = n as HTMLElement
    if (h.style && (h.style.display === 'none' || h.style.visibility === 'hidden')) return true
    const cls = typeof h.className === 'string' ? ` ${h.className} ` : ''
    if (cls.includes(' hidden ') || cls.includes(' invisible ')) return true
    // An sr-only control is still operable by a screen reader, but sr-only
    // TEXT (a <label>) is what we see on fields — buttons are never sr-only.
    if (n === root) break
  }
  const cv = (el as HTMLElement & { checkVisibility?: () => boolean }).checkVisibility
  if (typeof cv === 'function') {
    try { if (!cv.call(el)) return true } catch { /* old engine */ }
  }
  return false
}

function isDisabled(el: Element): boolean {
  if ((el as HTMLButtonElement).disabled) return true
  if (el.getAttribute('aria-disabled') === 'true') return true
  const fs = el.closest('fieldset')
  return Boolean(fs && (fs as HTMLFieldSetElement).disabled)
}

/** Visible text of an element, without the text of nested form controls. */
function ownText(el: Element): string {
  return squash(el.textContent)
}

/** A button's accessible name: aria-label, else its text. Names with no
 *  letters (a lone icon, "×", "…") are not something you can say. */
export function buttonName(el: Element): string {
  const raw = squash(el.getAttribute('aria-label')) || ownText(el) || squash(el.getAttribute('title'))
  return /[a-z]/i.test(raw) ? raw : ''
}

function byIdText(doc: Document, ids: string): string {
  return squash(ids.split(/\s+/).map(id => doc.getElementById(id)?.textContent || '').join(' '))
}

function cssEscape(s: string): string {
  const C = (globalThis as { CSS?: { escape?: (v: string) => string } }).CSS
  return C?.escape ? C.escape(s) : s.replace(/["\\]/g, '\\$&')
}

/** The short text label sitting BEFORE a field in its row ("Subject",
 *  "To"), the way a sighted user reads a form. Walks a few ancestors up and
 *  takes the nearest preceding sibling that is a short, control-free leaf. */
function rowLabel(el: Element, root: Element): string {
  let n: Element | null = el
  for (let depth = 0; n && n !== root && depth < 4; depth++, n = n.parentElement) {
    for (let p = n.previousElementSibling; p; p = p.previousElementSibling) {
      if (p.querySelector(CONTROL_SELECTOR) || p.matches(CONTROL_SELECTOR)) break
      const t = squash(p.textContent)
      if (t && t.length <= 24 && /[a-z]/i.test(t)) return t
    }
  }
  return ''
}

/** Every name a field answers to, best first. */
export function fieldNames(el: Element, root: Element): string[] {
  const doc = el.ownerDocument
  const out: string[] = []
  const add = (s: string) => { const t = squash(s); if (t && !out.includes(t)) out.push(t) }
  const lb = el.getAttribute('aria-labelledby')
  if (lb) add(byIdText(doc, lb))
  const id = el.getAttribute('id')
  if (id) {
    const l = doc.querySelector(`label[for="${cssEscape(id)}"]`)
    if (l) add(l.textContent || '')
  }
  const wrap = el.closest('label')
  if (wrap && root.contains(wrap)) add(squash(wrap.textContent))
  add(rowLabel(el, root))
  add(el.getAttribute('aria-label') || '')
  add(el.getAttribute('placeholder') || '')
  add(el.getAttribute('title') || '')
  return out
}

/** "Add Cc recipient" → also "cc"; "Email body" → also "body". Generic word
 *  trimming, no per-card table. */
function aliasesFor(names: string[]): string[] {
  const out = new Set<string>()
  for (const n of names) {
    const l = n.toLowerCase()
    out.add(l)
    const trimmed = l.replace(/^(?:add|enter|type|choose|select|pick)\s+(?:an?\s+|the\s+)?/, '')
      .replace(/\s+(?:recipients?|address(?:es)?|field|here)$/, '').trim()
    if (trimmed) out.add(trimmed)
  }
  return [...out]
}

function fieldValue(el: HTMLElement): string {
  if (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement) return el.value
  return squash(el.textContent)
}

function itemName(el: Element): string {
  return buttonName(el) || squash(el.getAttribute('value'))
}

/** Every control a sighted user could operate inside `root`, in DOM order.
 *  Pure over the DOM node — no React, no globals — so jsdom tests drive it. */
export function scanCard(root: Element): CardControl[] {
  const out: CardControl[] = []
  const seenEls = new Set<Element>()
  const seenButtonNames = new Set<string>()
  const radioGroups = new Map<string, CardControl>()
  const nodes = Array.from(root.querySelectorAll(CONTROL_SELECTOR))
  if (root.matches(CONTROL_SELECTOR)) nodes.unshift(root)

  for (const el of nodes) {
    if (seenEls.has(el)) continue
    if (isHidden(el, root)) continue
    const r = role(el)
    const tag = el.tagName.toLowerCase()
    const h = el as HTMLElement

    // A group (radiogroup / listbox / menu) is ONE picker whose items are its
    // options; the items are not separate buttons.
    if (GROUP_ROLES.has(r)) {
      const items = Array.from(el.querySelectorAll('[role="radio"],[role="option"],[role="menuitem"],[role="menuitemradio"]'))
        .filter(i => !isHidden(i, root) && !isDisabled(i))
      items.forEach(i => seenEls.add(i))
      const options = items.map(i => ({ name: itemName(i), el: i as HTMLElement })).filter(o => o.name)
      if (!options.length) continue
      const names = fieldNames(el, root)
      const sel = items.find(i => i.getAttribute('aria-selected') === 'true' || i.getAttribute('aria-checked') === 'true')
      out.push({
        kind: 'choice', name: names[0] || (r === 'menu' ? 'Menu' : 'Choices'),
        aliases: aliasesFor(names), el: h, options,
        value: sel ? itemName(sel) : undefined,
      })
      continue
    }
    if (isDisabled(el)) continue

    if (tag === 'select') {
      const s = el as HTMLSelectElement
      const options = Array.from(s.options).filter(o => !o.disabled)
        .map(o => ({ name: squash(o.textContent), el: o as unknown as HTMLElement })).filter(o => o.name)
      const names = fieldNames(el, root)
      out.push({
        kind: 'select', name: names[0] || 'Picker', aliases: aliasesFor(names), el: h, options,
        value: squash(s.selectedOptions?.[0]?.textContent),
      })
      continue
    }

    if (tag === 'input') {
      const i = el as HTMLInputElement
      const type = (i.getAttribute('type') || '').toLowerCase()
      const names = fieldNames(el, root)
      if (type === 'password') {
        out.push({ kind: 'password', name: names[0] || 'Password', aliases: [], el: h })
        continue
      }
      if (type === 'checkbox' || type === 'radio') {
        if (type === 'radio' && i.name) {
          const g = radioGroups.get(i.name)
          const opt = { name: names[0] || squash(i.value), el: h }
          if (g) { g.options!.push(opt); if (i.checked) g.value = opt.name; continue }
          const ctl: CardControl = {
            kind: 'choice', name: i.name, aliases: aliasesFor([i.name]), el: h,
            options: [opt], value: i.checked ? opt.name : undefined,
          }
          radioGroups.set(i.name, ctl)
          out.push(ctl)
          continue
        }
        out.push({ kind: 'checkbox', name: names[0] || 'Checkbox', aliases: aliasesFor(names), el: h, checked: i.checked })
        continue
      }
      if (type === 'submit' || type === 'button') {
        const name = squash(i.value) || names[0] || ''
        if (name && !seenButtonNames.has(name.toLowerCase())) {
          seenButtonNames.add(name.toLowerCase())
          out.push({ kind: 'button', name, aliases: [name.toLowerCase()], el: h, primary: PRIMARY_FILL.test(i.className) })
        }
        continue
      }
      if (!TEXT_TYPES.has(type)) continue  // file, hidden, range, color…
      out.push({ kind: 'text', name: names[0] || 'Field', aliases: aliasesFor(names), el: h, value: i.value })
      continue
    }

    if (tag === 'textarea' || el.getAttribute('contenteditable') !== null || r === 'textbox') {
      // A contenteditable's inner nodes are its text, not more controls.
      el.querySelectorAll(CONTROL_SELECTOR).forEach(c => seenEls.add(c))
      const names = fieldNames(el, root)
      out.push({
        kind: 'text', name: names[0] || 'Text', aliases: aliasesFor(names), el: h,
        value: fieldValue(h), multiline: true,
      })
      continue
    }

    if (r === 'checkbox' || r === 'switch') {
      const name = buttonName(el)
      if (name) out.push({ kind: 'checkbox', name, aliases: aliasesFor([name]), el: h, checked: el.getAttribute('aria-checked') === 'true' })
      continue
    }

    // Buttons, role=button, and lone items outside a group.
    if (tag === 'button' || r === 'button' || ITEM_ROLES.has(r)) {
      const name = buttonName(el)
      if (!name) continue
      const key = name.toLowerCase()
      if (seenButtonNames.has(key)) continue
      seenButtonNames.add(key)
      const cls = typeof h.className === 'string' ? h.className : ''
      out.push({
        kind: 'button', name, aliases: [key], el: h,
        primary: PRIMARY_FILL.test(cls) || h.hasAttribute('data-voice-primary'),
      })
    }
  }
  return out
}

/* ------------------------------------------------------------------ */
/* Finding cards                                                       */
/* ------------------------------------------------------------------ */

/** The thread's card root for a draft / action id, or null when it isn't on
 *  screen (then the caller falls back to the old onCardAction path). The
 *  pinned dock may render a second copy; the thread's own copy wins. */
export function findCardRoot(id: string, doc: Document = document): HTMLElement | null {
  if (!id) return null
  // Compare attributes directly: draft ids carry "+", "/", "=" and worse, and
  // an escaping bug here would silently mean "card not on screen".
  for (const el of Array.from(doc.querySelectorAll<HTMLElement>('[data-voice-card]'))) {
    if (el.getAttribute('data-voice-card') === id) return el
  }
  return null
}

/** Cards that can only be finished on screen: a password field, or a root the
 *  thread marked `data-voice-screen` (connect, secret, browser, cart). */
export function needsScreen(root: Element, controls?: CardControl[]): boolean {
  if (root.hasAttribute('data-voice-screen')) return true
  const cs = controls ?? scanCard(root)
  if (cs.some(c => c.kind === 'password')) return true
  return Boolean(root.querySelector('input[type="password"]'))
}

/* ------------------------------------------------------------------ */
/* Acting — the card's own handlers, nothing parallel                  */
/* ------------------------------------------------------------------ */

/** Press a control exactly as a tap would. Options in an autocomplete list
 *  commonly pick on mousedown (so the input's blur doesn't win), so items get
 *  the pointer sequence first; a plain button gets `click()` alone. */
export function activate(el: HTMLElement): void {
  const r = role(el)
  if (ITEM_ROLES.has(r)) {
    const opts = { bubbles: true, cancelable: true }
    el.dispatchEvent(new MouseEvent('mousedown', opts))
    el.dispatchEvent(new MouseEvent('mouseup', opts))
  }
  el.click()
}

function nativeSetter(el: HTMLElement): ((v: string) => void) | null {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype
    : el instanceof HTMLInputElement ? HTMLInputElement.prototype
    : el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : null
  if (!proto) return null
  const d = Object.getOwnPropertyDescriptor(proto, 'value')
  return d?.set ? (v: string) => d.set!.call(el, v) : null
}

/** Set a field the way typing would, so React's onChange (and the card's
 *  autosave) fires: the PROTOTYPE value setter (React tracks the instance
 *  setter and would swallow the event), then input + change.
 *  `mode: 'append'` adds to what's there. Passwords are refused. */
export function setFieldValue(ctl: CardControl, text: string, mode: 'replace' | 'append' = 'replace'): boolean {
  if (ctl.kind === 'password') return false
  const el = ctl.el
  if ((el as HTMLInputElement).type === 'password') return false
  const fire = () => {
    el.dispatchEvent(new Event('input', { bubbles: true }))
    el.dispatchEvent(new Event('change', { bubbles: true }))
  }
  const set = nativeSetter(el)
  if (set) {
    const cur = (el as HTMLInputElement).value || ''
    const next = mode === 'append' && cur ? `${cur}${/\s$/.test(cur) ? '' : (ctl.multiline ? '\n' : ' ')}${text}` : text
    el.focus?.()
    set(next)
    fire()
    return true
  }
  if (el.isContentEditable || el.getAttribute('contenteditable') !== null) {
    // A rich editor (ProseMirror) owns its DOM: go through the browser's own
    // editing command so the editor sees a real input, falling back to a
    // plain text write + input event where execCommand is absent (jsdom).
    el.focus?.()
    const doc = el.ownerDocument
    const sel = doc.getSelection?.()
    let done = false
    try {
      if (sel) {
        const range = doc.createRange()
        range.selectNodeContents(el)
        if (mode === 'append') range.collapse(false)
        sel.removeAllRanges()
        sel.addRange(range)
      }
      const prefix = mode === 'append' && squash(el.textContent) ? '\n' : ''
      done = typeof doc.execCommand === 'function' && doc.execCommand('insertText', false, prefix + text)
    } catch { done = false }
    if (!done) {
      const cur = el.textContent || ''
      el.textContent = mode === 'append' && cur.trim() ? `${cur}\n${text}` : text
      el.dispatchEvent(new Event('input', { bubbles: true }))
    }
    return true
  }
  return false
}

/** Pick one option of a select / choice group by its control + option. */
export function chooseOption(ctl: CardControl, opt: ControlOption): boolean {
  if (ctl.kind === 'select') {
    const s = ctl.el as HTMLSelectElement
    const o = opt.el as unknown as HTMLOptionElement
    const set = nativeSetter(s)
    if (set) set(o.value)
    else s.value = o.value
    s.dispatchEvent(new Event('input', { bubbles: true }))
    s.dispatchEvent(new Event('change', { bubbles: true }))
    return true
  }
  if (ctl.kind === 'choice') {
    activate(opt.el)
    return true
  }
  return false
}

export function toggleCheckbox(ctl: CardControl, on?: boolean): boolean {
  if (ctl.kind !== 'checkbox') return false
  const cur = ctl.el instanceof HTMLInputElement ? ctl.el.checked : ctl.el.getAttribute('aria-checked') === 'true'
  if (on !== undefined && cur === on) return true
  ctl.el.click()
  return true
}

/* ------------------------------------------------------------------ */
/* Popups                                                              */
/* ------------------------------------------------------------------ */

const POPUP_SELECTOR = '[role="dialog"],[role="alertdialog"],[role="menu"],[role="listbox"]'

export function popupSnapshot(doc: Document = document): Set<Element> {
  return new Set(Array.from(doc.querySelectorAll(POPUP_SELECTOR)))
}

/** The dialog / menu / listbox a click just opened, if any: one that wasn't
 *  in `before`, or the one the clicked control now says it expanded. */
export function newPopup(before: Set<Element>, clicked: Element | null, doc: Document = document): HTMLElement | null {
  const now = Array.from(doc.querySelectorAll<HTMLElement>(POPUP_SELECTOR)).filter(e => !isHidden(e, e))
  const fresh = now.filter(e => !before.has(e))
  if (fresh.length) return fresh[fresh.length - 1]
  if (clicked && clicked.getAttribute('aria-expanded') === 'true') {
    const ctl = clicked.getAttribute('aria-controls')
    const target = ctl ? doc.getElementById(ctl) : null
    if (target) return target
  }
  return null
}
