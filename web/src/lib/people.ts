/**
 * Fictional people used across mocks — per saved memory
 * `feedback_echo_is_multi_user_product.md`, no real names in product copy.
 */

export type AvatarColor = 'red' | 'orange' | 'yellow' | 'green' | 'blue' | 'purple' | 'pink' | 'echo'

export type Person = {
  id: string
  name: string
  email: string
  initials: string
  color: AvatarColor
}

export const PEOPLE = {
  self:   { id: 'u_self',   name: 'Alex Example',  email: 'alex@example.com',           initials: 'AE', color: 'blue'   },
  alex:   { id: 'u_alex',   name: 'Alex Chen',     email: 'alex.chen@acme.example',     initials: 'AC', color: 'red'    },
  morgan: { id: 'u_morgan', name: 'Morgan Lee',    email: 'morgan.lee@acme.example',    initials: 'ML', color: 'green'  },
  riley:  { id: 'u_riley',  name: 'Riley Brooks',  email: 'riley@acme.example',         initials: 'RB', color: 'blue'   },
  casey:  { id: 'u_casey',  name: 'Casey Morgan',  email: 'casey.morgan@acme.example',  initials: 'CM', color: 'purple' },
  jordan: { id: 'u_jordan', name: 'Jordan Park',   email: 'jordan.park@acme.example',   initials: 'JP', color: 'orange' },
  sam:    { id: 'u_sam',    name: 'Sam Rivera',    email: 'sam.rivera@acme.example',    initials: 'SR', color: 'pink'   },
} satisfies Record<string, Person>

// The placeholder signed-in user for mocks and the first paint. Live surfaces
// resolve the real identity from /api/me and only fall back to this.
export const SELF = PEOPLE.self
