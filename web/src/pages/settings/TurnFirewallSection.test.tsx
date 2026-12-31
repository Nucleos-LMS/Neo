// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { TurnFirewallSection } from './NeoUpdatesPane'

describe('the turn firewall on Settings > Updates', () => {
  it('lists what an administrator opened and what is refused', () => {
    const html = renderToStaticMarkup(<TurnFirewallSection fw={{
      on: true, allowed: ['10.0.0.5 port 443'], refused_ports: [5432], own_ports: [21000, 21999],
      problems: ['tool.corp: not an address'],
    }} />)
    for (const t of ['10.0.0.5 port 443', 'ports 5432', 'ports 21000 to 21999, each member', 'tool.corp: not an address']) expect(html).toContain(t)
    expect(html).not.toContain('Not on')
  })
  it('says plainly when it is not on, and why', () => {
    const html = renderToStaticMarkup(<TurnFirewallSection fw={{ on: false, why: 'nftables is not installed here' }} />)
    expect(html).toContain('Not on: nftables is not installed here')
    expect(html).toContain('can reach this server&#x27;s inner network')
  })
})
