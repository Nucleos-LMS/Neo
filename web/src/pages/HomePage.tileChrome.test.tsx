/* Home card chrome must never sit over the top bar or over a card's header
 * text (Avery, iPad: ✕/grip/expand painted over and took taps from
 * the nav bar while scrolling; ✨ + cluster covered "18 live · as of …"). */
import { afterEach, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { CardGrid } from './HomePage'
import { TileAsk } from './home/tileChrome'

afterEach(cleanup)

const Titled = () => (
  <section>
    <h2>Inbox flags <TileAsk /></h2>
  </section>
)
const Bare = () => <section><p>no title slot</p></section>

function grid(render_: (id: string) => React.ReactNode) {
  return render(
    <MemoryRouter>
      <CardGrid
        cards={[{ id: 'triage' }, { id: 'devices' }] as never}
        onChange={() => {}}
        onAdd={() => {}}
        renderCard={c => render_(c.id)}
      />
    </MemoryRouter>,
  )
}

it('isolates the grid so tile chrome cannot outrank the sticky top bar', () => {
  const { container } = grid(() => <Bare />)
  const g = container.querySelector('[data-card-grid]')!
  expect(g.className.split(/\s+/)).toContain('isolate')
})

it('a card with TileAsk gets Ask Neo beside its title, and only there', () => {
  grid(id => (id === 'triage' ? <Titled /> : <Bare />))
  const asks = screen.getAllByTestId('card-ask-neo')
  // one per card: triage's in its h2, devices' (no slot) in the frame
  expect(asks).toHaveLength(2)
  const by = (l: string) => asks.find(a => a.getAttribute('aria-label') === l)!
  const sec = by('Ask Neo about Inbox flags')
  expect(sec.closest('h2')).not.toBeNull()
  const dev = by('Ask Neo about Connected devices')
  expect(dev.closest('h2')).toBeNull()
})

it('a claimed tile reserves less header room than an unclaimed one', () => {
  const { container } = grid(id => (id === 'triage' ? <Titled /> : <Bare />))
  const sec = container.querySelector('[data-tile="triage"]')!.className
  const dev = container.querySelector('[data-tile="devices"]')!.className
  expect(sec).toContain('[--tile-chrome:3.5rem]')
  expect(dev).toContain('[--tile-chrome:5.25rem]')
})

it('TileAsk outside a grid renders nothing', () => {
  render(<Titled />)
  expect(screen.queryByTestId('card-ask-neo')).toBeNull()
})
