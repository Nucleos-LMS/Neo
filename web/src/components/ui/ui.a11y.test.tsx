import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { AccentButton, GhostButton, StatePill, IconButton } from './index'
import { ACCENTS, ACCENT_FILL, PILL_TONES, PILL_TINT } from './accents'
import { expectNoAxeViolations } from '../../test/axe'

describe('AccentButton', () => {
  it('is a real button with an accessible name', async () => {
    const { container } = render(<AccentButton>Send</AccentButton>)
    const btn = screen.getByRole('button', { name: 'Send' })
    expect(btn.tagName).toBe('BUTTON')
    await expectNoAxeViolations(container)
  })

  it('defaults to type="button"', () => {
    // A bare <button> inside a <form> submits it. Every call site this
    // replaced wrote type="button" by hand; one of them forgetting is the
    // regression this pins.
    render(<AccentButton>Save</AccentButton>)
    expect(screen.getByRole('button', { name: 'Save' })).toHaveAttribute('type', 'button')
  })

  it.each(ACCENTS)('pairs bg-%s with its own AA label', accent => {
    render(<AccentButton accent={accent}>Go</AccentButton>)
    const cls = screen.getByRole('button', { name: 'Go' }).className
    for (const token of ACCENT_FILL[accent].split(' ')) {
      expect(cls).toContain(token)
    }
  })

  it('cannot be talked out of its label colour by className', () => {
    // The whole point of the component. If a call site could pass
    // `text-white`, this would be decoration rather than a guarantee.
    render(<AccentButton className="shrink-0">Go</AccentButton>)
    const cls = screen.getByRole('button', { name: 'Go' }).className
    expect(cls).toContain('text-on-blue')
    expect(cls).not.toMatch(/\btext-white\b/)
  })

  it('renders an anchor when given href, and keeps the link role', async () => {
    const { container } = render(<AccentButton href="/apps">Connect</AccentButton>)
    const link = screen.getByRole('link', { name: 'Connect' })
    expect(link).toHaveAttribute('href', '/apps')
    expect(link.className).toContain('text-on-blue')
    await expectNoAxeViolations(container)
  })

  it('does not fire onClick while disabled', async () => {
    const onClick = vi.fn()
    render(<AccentButton disabled onClick={onClick}>Send</AccentButton>)
    await userEvent.click(screen.getByRole('button', { name: 'Send' }))
    expect(onClick).not.toHaveBeenCalled()
  })

  it('is operable from the keyboard', async () => {
    const onClick = vi.fn()
    render(<AccentButton onClick={onClick}>Send</AccentButton>)
    await userEvent.tab()
    expect(screen.getByRole('button', { name: 'Send' })).toHaveFocus()
    await userEvent.keyboard('{Enter}')
    await userEvent.keyboard(' ')
    expect(onClick).toHaveBeenCalledTimes(2)
  })

  it('drops the brightness hover when the call site brings its own', () => {
    render(<AccentButton hover="none" className="hover:opacity-90">Go</AccentButton>)
    expect(screen.getByRole('button', { name: 'Go' }).className)
      .not.toContain('hover:brightness-110')
  })

  it.each([['pill', 'rounded-pill'], ['card', 'rounded-card'], ['lg', 'rounded-lg']] as const)(
    'shape=%s emits exactly one radius class',
    (shape, expected) => {
      render(<AccentButton shape={shape}>Go</AccentButton>)
      const cls = screen.getByRole('button', { name: 'Go' }).className
      expect(cls).toContain(expected)
      // Two radius classes would resolve by stylesheet order, not by intent.
      expect(cls.match(/\brounded-(pill|card|lg)\b/g)).toHaveLength(1)
    },
  )
})

describe('GhostButton', () => {
  it('is a button with an accessible name and no axe violations', async () => {
    const { container } = render(<GhostButton>Cancel</GhostButton>)
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeInTheDocument()
    await expectNoAxeViolations(container)
  })

  it('renders beside an AccentButton without violations', async () => {
    const { container } = render(
      <div>
        <AccentButton>Send</AccentButton>
        <GhostButton>Cancel</GhostButton>
      </div>,
    )
    await expectNoAxeViolations(container)
  })

  it.each(['soft', 'strong', 'muted', 'danger'] as const)(
    'tone=%s emits exactly one text colour',
    tone => {
      render(<GhostButton tone={tone}>Cancel</GhostButton>)
      const cls = screen.getByRole('button', { name: 'Cancel' }).className
      // Two `text-*` bases (or two `hover:text-*`) would resolve by
      // stylesheet order rather than by intent — the reason tone is a prop.
      expect(cls.match(/(?<!hover:)\btext-ink(-soft|-muted)?\b/g)).toHaveLength(1)
      expect((cls.match(/\bhover:text-[\w-]+/g) ?? []).length).toBeLessThanOrEqual(1)
    },
  )

  it('paints no background, so it sits on any surface', () => {
    // Every call site it replaced was transparent over a card, a canvas or
    // a bubble. A default bg-paper would have been a visual change at all
    // of them.
    render(<GhostButton>Cancel</GhostButton>)
    expect(screen.getByRole('button', { name: 'Cancel' }).className)
      .not.toMatch(/\bbg-/)
  })
})

describe('StatePill', () => {
  it.each(PILL_TONES)('tone=%s uses an AA-safe label', tone => {
    const { container } = render(<StatePill tone={tone}>Active</StatePill>)
    const cls = (container.firstChild as HTMLElement).className
    for (const token of PILL_TINT[tone].split(' ')) {
      expect(cls).toContain(token)
    }
  })

  it('is a span, not a control', () => {
    // A status is not a button. Rendering one as a <button> puts it in the
    // tab order and promises a click that does nothing.
    const { container } = render(<StatePill tone="green">Shipped</StatePill>)
    expect((container.firstChild as HTMLElement).tagName).toBe('SPAN')
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('has no axe violations', async () => {
    const { container } = render(<StatePill tone="blue">3 waiting</StatePill>)
    await expectNoAxeViolations(container)
  })
})

describe('IconButton', () => {
  it('always has an accessible name', async () => {
    const { container } = render(
      <IconButton label="Dismiss notification"><svg aria-hidden="true" /></IconButton>,
    )
    expect(screen.getByRole('button', { name: 'Dismiss notification' })).toBeInTheDocument()
    await expectNoAxeViolations(container)
  })

  it('an icon-only button with no name is the violation this prevents', async () => {
    // Prove axe would actually catch it — otherwise the test above passes
    // for the wrong reason.
    const { container } = render(
      <button type="button"><svg aria-hidden="true" /></button>,
    )
    await expect(expectNoAxeViolations(container)).rejects.toThrow(/button-name/)
  })
})
