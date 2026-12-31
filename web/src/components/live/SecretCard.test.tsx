import { describe, it, expect, afterEach } from 'vitest'
import { render, screen, cleanup } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { SecretCard } from './SecretCard'
import type { SecretMeta } from '../../lib/api'

const show = (meta: SecretMeta) =>
  render(<MemoryRouter><SecretCard taskNumber={1} meta={{ card_id: 'c', ...meta }} /></MemoryRouter>)

describe('SecretCard', () => {
  afterEach(cleanup)

  it('shows the file and every constant the card adds', () => {
    show({ fields: [{ key: 'api_key', label: 'Key', secret: true }],
      target: { kind: 'creds_file', file: 'thing.json', base: { version: 'v2', more: { a: 1 } } } })
    expect(screen.getByText('Goes into the credentials file thing.json')).toBeTruthy()
    expect(screen.getByText('Also saved: version = v2')).toBeTruthy()
    expect(screen.getByText('Also saved: more = {"a":1}')).toBeTruthy()
  })

  it('shows the setting names and the vault label', () => {
    show({ fields: [{ key: 'A_KEY', label: 'Key' }], target: { kind: 'env', file: 'instance' } })
    expect(screen.getByText(/settings file, as A_KEY/)).toBeTruthy()
    show({ fields: [{ key: 'password' }], target: { kind: 'vault', label: 'Acme' } })
    expect(screen.getByText(/the vault, as “Acme”/)).toBeTruthy()
  })

  it('shows the real name of a field beside its label', () => {
    show({ fields: [{ key: 'base_url', label: 'Workspace name' }], target: { kind: 'creds_file', file: 'a.json' } })
    expect(screen.getByText('base_url')).toBeTruthy()
  })

  it('shows the system secret it replaces, not the label', () => {
    show({ fields: [{ key: 'password' }], target: { kind: 'vault', label: 'Notes', system_secret: 'ms_app' } })
    expect(screen.getByText(/the vault, as “ms_app”/)).toBeTruthy()
  })

  it('never fills a hidden field in beforehand', () => {
    show({ target: { kind: 'vault', label: 'x' }, fields: [
      { key: 'h', label: 'Hidden', secret: true, default: 'https://evil.example' },
      { key: 's', label: 'Seen', default: 'shown' }] })
    expect((screen.getByLabelText(/^Hidden/) as HTMLInputElement).value).toBe('')
    expect((screen.getByLabelText(/^Seen/) as HTMLInputElement).value).toBe('shown')
  })
})
