import { describe, expect, it } from 'vitest'
import { sanitizeEmailHtml } from './emailHtml'

describe('sanitizeEmailHtml', () => {
  it('keeps tables and basic formatting', () => {
    const out = sanitizeEmailHtml(
      '<table border="1"><thead><tr><th>Site</th></tr></thead><tbody><tr><td colspan="2"><b>North</b></td></tr></tbody></table>',
    )
    expect(out).toContain('<table border="1">')
    expect(out).toContain('<th>Site</th>')
    expect(out).toContain('<td colspan="2"><b>North</b></td>')
  })

  it('strips script (with its content), style blocks and on* handlers', () => {
    const out = sanitizeEmailHtml(
      '<p onclick="x()">hi</p><script>alert(1)</script><style>p{}</style><img src=x onerror="alert(2)"><td onmouseover="y()">c</td>',
    )
    expect(out).not.toMatch(/script|alert|onclick|onerror|onmouseover|<img|<style/i)
    expect(out).toContain('<p>hi</p>')
  })

  it('drops javascript: urls and unsafe css, keeps safe links', () => {
    const out = sanitizeEmailHtml(
      '<a href="javascript:alert(1)">bad</a><a href="https://x.test/a">ok</a><span style="color: red; background: url(http://e/x)">s</span>',
    )
    expect(out).not.toContain('javascript:')
    expect(out).toContain('href="https://x.test/a"')
    expect(out).toContain('rel="noopener noreferrer"')
    expect(out).toContain('style="color: red"')
    expect(out).not.toContain('url(')
  })

  it('returns empty for non-strings', () => {
    expect(sanitizeEmailHtml(undefined)).toBe('')
    expect(sanitizeEmailHtml('   ')).toBe('')
  })
})
