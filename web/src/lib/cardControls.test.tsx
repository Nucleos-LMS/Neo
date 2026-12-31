import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { render, cleanup, act, fireEvent } from '@testing-library/react'
import { useState } from 'react'

import { EditableEmailDraftCard } from '../components/live/EditableEmailDraftCard'
import { DraftCard } from '../components/live/DraftCard'
import { ActionConfirmCard } from '../components/live/ActionConfirmCard'
import { VoiceCardRoot } from '../components/live/MessageList'
import {
  scanCard, findCardRoot, needsScreen, setFieldValue, chooseOption, activate, newPopup, popupSnapshot,
  buttonName, isHidden,
} from './cardControls'

// The real cards, rendered in jsdom, scanned with zero knowledge of their type.

vi.mock('./api', async importOriginal => {
  const orig = await importOriginal<typeof import('./api')>()
  return {
    ...orig,
    getDraftStatus: vi.fn(async () => ({})),
    getDraftAttachments: vi.fn(async () => ({ attachments: [] })),
    getMe: vi.fn(async () => ({ email: 'owner@example.com', name: 'Avery' })),
  }
})

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })))
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const names = (root: Element, kind?: string) =>
  scanCard(root).filter(c => !kind || c.kind === kind).map(c => c.name)

describe('scanCard on real cards', () => {
  it('the email draft: its real buttons Discard / Schedule / Send and its fields', async () => {
    render(
      <VoiceCardRoot id="AAMk-email-1" taskNumber={3740}>
        <EditableEmailDraftCard
          taskNumber={3740}
          draftId="AAMk-email-1"
          meta={{ type: 'email', subject: 'Sample waiver', to: ['robin.abel@example.com'], body: 'Hi Robin' } as never}
          onSend={async () => {}}
          onDiscard={async () => {}}
        />
      </VoiceCardRoot>,
    )
    await act(async () => { await Promise.resolve() })
    const root = findCardRoot('AAMk-email-1')!
    expect(root).not.toBeNull()
    expect(root.getAttribute('data-voice-task')).toBe('3740')
    const btns = names(root, 'button')
    // The three actions Avery sees, in footer order. (Attach and per-recipient
    // Remove are real buttons too — the scan is honest about what's there.)
    const footer = btns.filter(b => ['Discard', 'Schedule', 'Send'].includes(b))
    expect(footer).toEqual(['Discard', 'Schedule', 'Send'])
    const send = scanCard(root).find(c => c.name === 'Send')!
    expect(send.primary).toBe(true)
    expect(scanCard(root).find(c => c.name === 'Discard')!.primary).toBe(false)
    const fields = scanCard(root).filter(c => c.kind === 'text' || c.kind === 'select')
    const fnames = fields.map(f => f.name)
    expect(fnames).toEqual(expect.arrayContaining(['From', 'To', 'Cc', 'Bcc', 'Subject', 'Email body']))
    expect(fields.find(f => f.name === 'Subject')!.value).toBe('Sample waiver')
    expect(fields.find(f => f.name === 'To')!.aliases).toContain('add recipient')
    expect(fields.find(f => f.name === 'Email body')!.multiline).toBe(true)
    // The send-as picker lists its options.
    const from = scanCard(root).find(c => c.name === 'From')!
    expect(from.kind).toBe('select')
    expect(from.options!.length).toBe(2)
  })

  it('the selfmod approval card: "Approve & ship"', () => {
    render(
      <VoiceCardRoot id="selfmod--x" taskNumber={3740}>
        <DraftCard
          meta={{ type: 'selfmod', branch: 'selfmod/voice-card-controls-2026-11-18', title: 'Voice cards', commits: ['x'] } as never}
          sending={false}
          sent={false}
          onSend={() => {}}
          taskNumber={3740}
          draftId="selfmod--x"
        />
      </VoiceCardRoot>,
    )
    const root = findCardRoot('selfmod--x')!
    const btns = scanCard(root).filter(c => c.kind === 'button')
    expect(btns.map(b => b.name)).toContain('Approve & ship')
    expect(btns.find(b => b.name === 'Approve & ship')!.primary).toBe(true)
  })

  it('the action confirm card: No thanks / Confirm', () => {
    render(
      <VoiceCardRoot id="act-1" taskNumber={3740}>
        <ActionConfirmCard taskNumber={3740} actionId="act-1" body="Share the thread with Shiloh?" onConfirm={async () => {}} />
      </VoiceCardRoot>,
    )
    expect(names(findCardRoot('act-1')!, 'button')).toEqual(['No thanks', 'Confirm'])
  })

  it('an answered action card has nothing to press', () => {
    render(
      <VoiceCardRoot id="act-2" taskNumber={3740}>
        <ActionConfirmCard taskNumber={3740} actionId="act-2" body="x" confirmed onConfirm={async () => {}} />
      </VoiceCardRoot>,
    )
    expect(scanCard(findCardRoot('act-2')!)).toEqual([])
  })
})

describe('scanCard rules', () => {
  it('drops disabled, hidden, icon-only and ignored buttons; dedups; keeps DOM order', () => {
    const { container } = render(
      <div data-voice-card="c">
        <button>Second</button>
        <button disabled>Gone</button>
        <button aria-label="Named icon"><svg /></button>
        <button><svg /></button>
        <button>×</button>
        <button hidden>Hidden</button>
        <span className="hidden"><button>In hidden</button></span>
        <div aria-hidden="true"><button>Aria hidden</button></div>
        <button data-voice-ignore>Pin</button>
        <button>Second</button>
        <button aria-disabled="true">Aria disabled</button>
        <div role="button">Role button</div>
      </div>,
    )
    const root = container.querySelector('[data-voice-card]')!
    expect(names(root)).toEqual(['Second', 'Named icon', 'Role button'])
  })

  it('labels fields from aria-labelledby, <label for>, wrapping label, row label, aria-label, placeholder', () => {
    const { container } = render(
      <div data-voice-card="c">
        <span id="lbl">Title</span><input aria-labelledby="lbl" />
        <label htmlFor="n">Notes</label><textarea id="n" defaultValue="old" />
        <label>Amount <input type="number" /></label>
        <div><span>Where</span><div><input /></div></div>
        <input aria-label="Search people" />
        <input placeholder="Add Cc recipient" />
        <input type="password" aria-label="Password" />
        <input type="file" />
        <input type="hidden" value="x" />
        <div contentEditable suppressContentEditableWarning aria-label="Body">Hello</div>
      </div>,
    )
    const cs = scanCard(container.querySelector('[data-voice-card]')!)
    expect(cs.map(c => `${c.kind}:${c.name}`)).toEqual([
      'text:Title', 'text:Notes', 'text:Amount', 'text:Where', 'text:Search people',
      'text:Add Cc recipient', 'password:Password', 'text:Body',
    ])
    expect(cs[1].value).toBe('old')
    expect(cs[5].aliases).toContain('cc')
    expect(cs[7].value).toBe('Hello')
  })

  it('selects, radio groups, listboxes and checkboxes become pickers with their options', () => {
    const { container } = render(
      <div data-voice-card="c">
        <select aria-label="Timezone" defaultValue="b"><option value="a">Pacific</option><option value="b">Eastern</option></select>
        <input type="radio" name="when" aria-label="Morning" /><input type="radio" name="when" aria-label="Afternoon" defaultChecked />
        <div role="listbox" aria-label="Suggestions">
          <button role="option">Robin Abel</button><button role="option">Robin Adams</button>
        </div>
        <label><input type="checkbox" /> Include history</label>
      </div>,
    )
    const cs = scanCard(container.querySelector('[data-voice-card]')!)
    expect(cs.map(c => c.kind)).toEqual(['select', 'choice', 'choice', 'checkbox'])
    expect(cs[0].options!.map(o => o.name)).toEqual(['Pacific', 'Eastern'])
    expect(cs[0].value).toBe('Eastern')
    expect(cs[1].options!.map(o => o.name)).toEqual(['Morning', 'Afternoon'])
    expect(cs[1].value).toBe('Afternoon')
    expect(cs[2].name).toBe('Suggestions')
    expect(cs[2].options!.map(o => o.name)).toEqual(['Robin Abel', 'Robin Adams'])
    expect(cs[3].name).toBe('Include history')
  })

  it('buttonName: aria-label wins; no letters = unnamed', () => {
    const b = document.createElement('button')
    b.textContent = '  Send  now '
    expect(buttonName(b)).toBe('Send now')
    b.setAttribute('aria-label', 'Send email')
    expect(buttonName(b)).toBe('Send email')
    const i = document.createElement('button')
    i.textContent = '…'
    expect(buttonName(i)).toBe('')
  })

  it('isHidden honours inline display:none', () => {
    const root = document.createElement('div')
    const b = document.createElement('button')
    b.style.display = 'none'
    root.appendChild(b)
    expect(isHidden(b, root)).toBe(true)
  })

  it('needsScreen: a password field or a data-voice-screen root', () => {
    const a = document.createElement('div')
    a.innerHTML = '<input type="password"><button>Save</button>'
    expect(needsScreen(a)).toBe(true)
    const b = document.createElement('div')
    b.setAttribute('data-voice-screen', '')
    expect(needsScreen(b)).toBe(true)
    const c = document.createElement('div')
    c.innerHTML = '<button>Send</button>'
    expect(needsScreen(c)).toBe(false)
  })

  it('findCardRoot finds the root by id and returns null when absent', () => {
    render(<VoiceCardRoot id="weird&id" taskNumber={1}><button>X</button></VoiceCardRoot>)
    expect(findCardRoot('weird&id')).not.toBeNull()
    expect(findCardRoot('nope')).toBeNull()
    expect(findCardRoot('')).toBeNull()
  })

  it('VoiceCardRoot marks screen-only cards and is a no-op without an id', () => {
    const { container } = render(
      <>
        <VoiceCardRoot id="s" taskNumber={9} screen><span /></VoiceCardRoot>
        <VoiceCardRoot id={null} taskNumber={9}><span id="bare" /></VoiceCardRoot>
      </>,
    )
    expect(container.querySelector('[data-voice-card="s"]')!.hasAttribute('data-voice-screen')).toBe(true)
    expect(container.querySelector('#bare')!.parentElement).toBe(container)
  })
})

describe('acting through the card\'s own handlers', () => {
  it('setFieldValue fires React onChange (controlled input) and appends', () => {
    function Card() {
      const [v, setV] = useState('Hello')
      return <div data-voice-card="c"><input aria-label="Subject" value={v} onChange={e => setV(e.target.value)} /><p>{`val:${v}`}</p></div>
    }
    const { container, getByText } = render(<Card />)
    const ctl = scanCard(container.querySelector('[data-voice-card]')!)[0]
    act(() => { setFieldValue(ctl, 'Lunch Thursday') })
    expect(getByText('val:Lunch Thursday')).toBeInTheDocument()
    act(() => { setFieldValue(ctl, 'at noon', 'append') })
    expect(getByText('val:Lunch Thursday at noon')).toBeInTheDocument()
  })

  it('setFieldValue refuses a password field', () => {
    const spy = vi.fn()
    const { container } = render(<div data-voice-card="c"><input type="password" aria-label="Password" onChange={spy} /></div>)
    const ctl = scanCard(container.querySelector('[data-voice-card]')!)[0]
    expect(ctl.kind).toBe('password')
    expect(setFieldValue(ctl, 'hunter2')).toBe(false)
    expect((container.querySelector('input') as HTMLInputElement).value).toBe('')
    // Even if mislabelled as text, the element type is checked again.
    expect(setFieldValue({ ...ctl, kind: 'text' }, 'hunter2')).toBe(false)
    expect(spy).not.toHaveBeenCalled()
  })

  it('setFieldValue writes a contenteditable and fires input', () => {
    const onInput = vi.fn()
    const { container } = render(
      <div data-voice-card="c"><div contentEditable suppressContentEditableWarning aria-label="Body" onInput={onInput}>old</div></div>,
    )
    const ctl = scanCard(container.querySelector('[data-voice-card]')!)[0]
    setFieldValue(ctl, 'new text')
    expect(ctl.el.textContent).toBe('new text')
    expect(onInput).toHaveBeenCalled()
  })

  it('chooseOption on a select fires onChange', () => {
    const onChange = vi.fn()
    const { container } = render(
      <div data-voice-card="c"><select aria-label="Tz" defaultValue="a" onChange={e => onChange(e.target.value)}>
        <option value="a">Pacific</option><option value="b">Eastern</option></select></div>,
    )
    const ctl = scanCard(container.querySelector('[data-voice-card]')!)[0]
    chooseOption(ctl, ctl.options![1])
    expect(onChange).toHaveBeenCalledWith('b')
  })

  it('activate presses an onMouseDown option (autocomplete) and an onClick button', () => {
    const down = vi.fn(); const click = vi.fn()
    const { container } = render(
      <div><button role="option" onMouseDown={down}>A</button><button onClick={click}>B</button></div>,
    )
    const [a, b] = Array.from(container.querySelectorAll('button')) as HTMLElement[]
    activate(a); activate(b)
    expect(down).toHaveBeenCalledTimes(1)
    expect(click).toHaveBeenCalledTimes(1)
  })

  it('newPopup sees a dialog a click opened (the Schedule button on the real email card)', async () => {
    render(
      <VoiceCardRoot id="AAMk-2" taskNumber={1}>
        <EditableEmailDraftCard taskNumber={1} draftId="AAMk-2"
          meta={{ type: 'email', subject: 's', to: ['mailbox939@mail.example'], body: 'b' } as never} onSend={async () => {}} />
      </VoiceCardRoot>,
    )
    await act(async () => { await Promise.resolve() })
    const root = findCardRoot('AAMk-2')!
    const sched = scanCard(root).find(c => c.name === 'Schedule')!
    const before = popupSnapshot()
    act(() => { fireEvent.click(sched.el) })
    const pop = newPopup(before, sched.el)
    expect(pop).not.toBeNull()
    expect(pop!.getAttribute('aria-label')).toBe('Schedule send')
    const inner = scanCard(pop!)
    expect(inner.filter(c => c.kind === 'button').map(c => c.name)).toEqual(['Cancel', 'Schedule send'])
    expect(inner.map(c => c.name)).toEqual(expect.arrayContaining(['Send at', 'Timezone']))
  })
})
