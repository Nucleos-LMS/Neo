import { afterEach, describe, expect, it } from 'vitest'
import { ASK_MESSAGE_TYPE, appOrigin, askFromAppMessage, prefillComposer } from './askNeo'

const APP = 'https://acme.apps.example.com/t/abc123/index.html'
const frame = { name: 'the app frame' }
const other = { name: 'some other window' }
const msg = (over: Partial<{ origin: string; data: unknown; source: unknown }> = {}) => ({
  origin: 'https://acme.apps.example.com',
  data: { type: ASK_MESSAGE_TYPE, text: '  how many rows are overdue?  ' },
  source: frame,
  ...over,
}) as unknown as Pick<MessageEvent, 'origin' | 'data' | 'source'>

describe('askFromAppMessage', () => {
  it('accepts the app frame on the app origin and trims the text', () => {
    expect(askFromAppMessage(msg(), APP, frame)).toBe('how many rows are overdue?')
  })
  it('ignores another origin, even a sibling app subdomain', () => {
    expect(askFromAppMessage(msg({ origin: 'https://evil.apps.example.com' }), APP, frame)).toBeNull()
    expect(askFromAppMessage(msg({ origin: 'http://acme.apps.example.com' }), APP, frame)).toBeNull()
    expect(askFromAppMessage(msg({ origin: 'null' }), APP, frame)).toBeNull()
  })
  it('ignores a message from any window but the app frame', () => {
    expect(askFromAppMessage(msg({ source: other }), APP, frame)).toBeNull()
    expect(askFromAppMessage(msg({ source: null }), APP, null)).toBeNull()
  })
  it('ignores the wrong shape', () => {
    expect(askFromAppMessage(msg({ data: { type: 'neo:snapshot', text: 'x' } }), APP, frame)).toBeNull()
    expect(askFromAppMessage(msg({ data: 'neo:ask' }), APP, frame)).toBeNull()
    expect(askFromAppMessage(msg({ data: null }), APP, frame)).toBeNull()
  })
  it('opens the panel with no text when text is missing, and caps long text', () => {
    expect(askFromAppMessage(msg({ data: { type: ASK_MESSAGE_TYPE } }), APP, frame)).toBe('')
    const long = 'a'.repeat(5000)
    expect(askFromAppMessage(msg({ data: { type: ASK_MESSAGE_TYPE, text: long } }), APP, frame)).toHaveLength(2000)
  })
  it('refuses everything when there is no minted app URL', () => {
    expect(askFromAppMessage(msg(), null, frame)).toBeNull()
    expect(appOrigin('javascript:alert(1)')).toBeNull()
    expect(appOrigin(APP)).toBe('https://acme.apps.example.com')
  })
})

describe('prefillComposer', () => {
  afterEach(() => localStorage.clear())
  it('writes the thread composer draft key', () => {
    expect(prefillComposer(42, 'hello')).toBe(true)
    expect(localStorage.getItem('echo-compose:task-42')).toBe('hello')
  })
  it('never clobbers a draft already typed, and ignores empty text', () => {
    localStorage.setItem('echo-compose:task-7', 'my own words')
    expect(prefillComposer(7, 'from the app')).toBe(false)
    expect(localStorage.getItem('echo-compose:task-7')).toBe('my own words')
    expect(prefillComposer(8, '')).toBe(false)
    expect(localStorage.getItem('echo-compose:task-8')).toBeNull()
  })
})
