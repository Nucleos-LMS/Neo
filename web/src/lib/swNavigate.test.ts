import { describe, expect, it } from 'vitest'
import { appPath } from './swNavigate'

describe('appPath', () => {
  it('strips the router basename', () => {
    expect(appPath('/app/tasks/2984', '/app')).toBe('/tasks/2984')
    expect(appPath('/app', '/app')).toBe('/')
    expect(appPath('/app/', '/app/')).toBe('/')
    expect(appPath('/app?x=1', '/app')).toBe('/?x=1')
  })
  it('refuses anything outside the app', () => {
    expect(appPath('/', '/app')).toBeNull()
    expect(appPath('/apples', '/app')).toBeNull()
    expect(appPath('https://evil.example/app/x', '/app')).toBeNull()
    expect(appPath(42, '/app')).toBeNull()
  })
})
