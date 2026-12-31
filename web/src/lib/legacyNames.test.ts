import { describe, expect, it } from 'vitest'
import {
  LEGACY_OWNER_FIELD,
  LEGACY_SEND_AS_AUTHOR,
  isOwnerMsg,
  isUserSendAs,
} from './legacyNames'

describe('isOwnerMsg (new and old field names)', () => {
  it('reads the new field', () => {
    expect(isOwnerMsg({ is_owner: true })).toBe(true)
    expect(isOwnerMsg({ is_owner: false })).toBe(false)
  })
  it('reads the old field from an older server', () => {
    expect(isOwnerMsg({ [LEGACY_OWNER_FIELD]: true } as never)).toBe(true)
    expect(isOwnerMsg({ [LEGACY_OWNER_FIELD]: false } as never)).toBe(false)
  })
  it('the new field wins when both are present', () => {
    expect(isOwnerMsg({ is_owner: false, [LEGACY_OWNER_FIELD]: true } as never)).toBe(false)
    expect(isOwnerMsg({ is_owner: true, [LEGACY_OWNER_FIELD]: false } as never)).toBe(true)
  })
  it('is false for nothing', () => {
    expect(isOwnerMsg({})).toBe(false)
    expect(isOwnerMsg(null)).toBe(false)
    expect(isOwnerMsg(undefined)).toBe(false)
  })
})

describe('isUserSendAs', () => {
  it('accepts the current and the legacy spellings', () => {
    expect(isUserSendAs('user')).toBe(true)
    expect(isUserSendAs('me')).toBe(true)
    expect(isUserSendAs(LEGACY_SEND_AS_AUTHOR)).toBe(true)
  })
  it('rejects the rest', () => {
    expect(isUserSendAs('echo')).toBe(false)
    expect(isUserSendAs(undefined)).toBe(false)
  })
})
