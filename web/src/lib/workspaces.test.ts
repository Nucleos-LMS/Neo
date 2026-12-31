import { beforeEach, describe, expect, it } from 'vitest'
import {
  STORAGE_KEY, addWorkspace, listWorkspaces, normalizeWorkspaceUrl, rememberCurrent,
  removeWorkspace, workspaceHref,
} from './workspaces'

beforeEach(() => localStorage.clear())

describe('normalizeWorkspaceUrl', () => {
  it('turns a bare host or a deep link into its https origin', () => {
    expect(normalizeWorkspaceUrl('neo.example.com')).toBe('https://neo.example.com')
    expect(normalizeWorkspaceUrl(' https://neo.example.com/app/tasks/12 ')).toBe('https://neo.example.com')
  })
  it('refuses anything that is not a real https workspace', () => {
    expect(normalizeWorkspaceUrl('')).toBe('')
    expect(normalizeWorkspaceUrl('http://neo.example.com')).toBe('')
    expect(normalizeWorkspaceUrl('javascript:alert(1)')).toBe('')
    expect(normalizeWorkspaceUrl('ftp://neo.example.com')).toBe('')
    expect(normalizeWorkspaceUrl('https://user:pw@neo.example.com')).toBe('')
    expect(normalizeWorkspaceUrl('notahost')).toBe('')
  })
  it('allows plain http only for a loopback dev server', () => {
    expect(normalizeWorkspaceUrl('http://localhost:8443')).toBe('http://localhost:8443')
    expect(normalizeWorkspaceUrl('http://127.0.0.1:8443/app/')).toBe('http://127.0.0.1:8443')
  })
})

describe('the device workspace list', () => {
  it('adds, dedups by origin (newest first) and removes', () => {
    addWorkspace('neo.example.com', 'Example')
    addWorkspace('other.example.org')
    addWorkspace('https://neo.example.com/app/')
    const list = listWorkspaces()
    expect(list.map(w => w.origin)).toEqual(['https://neo.example.com', 'https://other.example.org'])
    expect(list[0].label).toBe('Example')        // a re-add keeps the known name
    expect(list[1].label).toBe('other.example.org')
    removeWorkspace('https://neo.example.com')
    expect(listWorkspaces().map(w => w.origin)).toEqual(['https://other.example.org'])
  })
  it('refuses a bad address without touching the list', () => {
    expect(addWorkspace('javascript:alert(1)')).toBeNull()
    expect(listWorkspaces()).toEqual([])
  })
  it('remembers the current workspace with its name and signed-in address', () => {
    const w = rememberCurrent('https://neo.example.com', 'Example Org', 'alex@example.com')
    expect(w?.label).toBe('Example Org')
    expect(w?.email).toBe('alex@example.com')
    expect(typeof w?.lastUsed).toBe('number')
  })
  it('drops tampered entries that are not openable origins', () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify([
      { origin: 'javascript:alert(1)', label: 'x' },
      { origin: 'https://ok.example.com', label: 'OK' },
      'junk',
    ]))
    expect(listWorkspaces().map(w => w.origin)).toEqual(['https://ok.example.com'])
  })
  it('opens a workspace at its app root', () => {
    expect(workspaceHref({ origin: 'https://neo.example.com' })).toBe('https://neo.example.com/app/')
  })
})
