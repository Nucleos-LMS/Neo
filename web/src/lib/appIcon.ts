import {
  Brain, ChartBar, ChartLineUp, Kanban, Notebook, Note, Users, UserList,
  CurrencyDollar, Receipt, Calendar, EnvelopeSimple, ChatCircle, Briefcase,
  ShieldCheck, Heartbeat, Package, ShoppingCart, MagnifyingGlass, Globe,
  Cpu, Code, GraduationCap, Truck, FileText, Folder, Megaphone, Gauge,
  Robot, Desktop, Wrench, PuzzlePiece, Compass, Lifebuoy, AirplaneTilt,
  AppWindow, Cube, Sparkle, Lightning, TestTube, WifiHigh, PaintBrush,
} from '@phosphor-icons/react'

/**
 * Auto icon for a Neo app tile (Apps grid).
 *
 * Order: the icon the owner set > a keyword in the app's name > the
 * category's default > a generic glyph picked by name hash. NEVER a letter
 * (no app is left without an icon): a monogram reads as a
 * missing icon, which is exactly what it is. Colour comes from the category when
 * there is one, else a stable hash of the name, so a tile looks the same on
 * every load and every device without anything stored.
 */
export type IconComponent = typeof PuzzlePiece

const KEYWORDS: [RegExp, IconComponent][] = [
  [/skill|memory|brain/, Brain],
  [/\bqa\b|\btest|warden|regression/, TestTube],
  [/kubernetes|k8s|\baks\b|cluster/, Cpu],
  [/network|meraki|proxy|wifi|vlan/, WifiHigh],
  [/\bdesign\b|\bbrand\b|figma/, PaintBrush],
  [/kpi|metric|dashboard|gauge/, Gauge],
  [/trend|forecast|growth/, ChartLineUp],
  [/chart|report|analytic|stat/, ChartBar],
  [/board|kanban|pipeline|portal|ticket|task/, Kanban],
  [/candidate|hiring|recruit|people|team|member/, Users],
  [/contact|crm|lead|roster/, UserList],
  [/invoice|receipt|expense/, Receipt],
  [/finance|budget|pay|bill|price|money/, CurrencyDollar],
  [/calendar|schedul|meeting/, Calendar],
  [/mail|inbox|email/, EnvelopeSimple],
  [/chat|message|slack|sms/, ChatCircle],
  [/security|vpat|audit|compliance/, ShieldCheck],
  [/health|monitor|uptime|status/, Heartbeat],
  [/shipping|ship|deliver|fleet/, Truck],
  [/order|cart|grocer|shop/, ShoppingCart],
  [/inventory|asset|device|package/, Package],
  [/search|research|lookup/, MagnifyingGlass],
  [/site|web|domain/, Globe],
  [/notes?\b|journal/, Notebook],
  [/doc|proposal|rfp|contract/, FileText],
  [/file|drive/, Folder],
  [/learn|course|school|edu|academy/, GraduationCap],
  [/grant|navigator/, Compass],
  [/triage|support/, Lifebuoy],
  [/pulse/, ChartLineUp],
  [/collateral|brochure|flyer/, FileText],
  [/mock|prototype|preview/, Desktop],
  [/world|tour|travel|trip/, AirplaneTilt],
  [/marketing|social|campaign|press/, Megaphone],
  [/bot|agent|ai\b/, Robot],
  [/code|repo|git|build/, Code],
  [/lab|kvm|vm|chromebox/, Desktop],
  [/tool|util/, Wrench],
]

const CATEGORY: Record<string, IconComponent> = {
  finance: CurrencyDollar,
  sales: Briefcase,
  crm: UserList,
  hiring: Users,
  people: Users,
  marketing: Megaphone,
  engineering: Code,
  ops: Cpu,
  operations: Cpu,
  security: ShieldCheck,
  support: Heartbeat,
  productivity: Note,
  education: GraduationCap,
  training: GraduationCap,
  qa: TestTube,
  testing: TestTube,
  website: Globe,
  web: Globe,
  dashboard: Gauge,
  analytics: ChartBar,
  reporting: ChartBar,
  it: Cpu,
  infrastructure: Cpu,
  devops: Code,
  software: Code,
  compliance: ShieldCheck,
  ai: Robot,
  travel: AirplaneTilt,
  shopping: ShoppingCart,
  commerce: ShoppingCart,
  business: Briefcase,
  communication: ChatCircle,
  design: PaintBrush,
}

/** Last resort: a neutral app glyph, chosen by name hash so neighbours differ
 *  and the same app looks the same everywhere. */
const GENERIC: IconComponent[] = [AppWindow, Cube, Sparkle, Lightning, PuzzlePiece]

/** Tile backgrounds: soft fills that read on both light and dark canvas. */
const PALETTE = [
  'bg-blue-soft text-blue-deep',
  'bg-green-soft text-green-deep',
  'bg-purple-soft text-purple-deep',
  'bg-orange-soft text-orange-deep',
]

function hash(s: string): number {
  let h = 0
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0
  return h
}

export type AutoIcon =
  | { kind: 'image'; src: string; tone: string }
  | { kind: 'emoji'; text: string; tone: string }
  | { kind: 'glyph'; Icon: IconComponent; tone: string }

export function autoIcon(app: { slug: string; display_name?: string; category?: string; icon?: string | null }): AutoIcon {
  const name = (app.display_name || app.slug || '').trim()
  const cat = (app.category || '').trim().toLowerCase()
  const tone = PALETTE[hash(cat || name.toLowerCase()) % PALETTE.length]
  const set = typeof app.icon === 'string' ? app.icon.trim() : ''

  // 1. The owner's choice always wins.
  if (set) {
    if (/^(https?:|data:image\/|\/)/.test(set)) return { kind: 'image', src: set, tone }
    if (/[^\x00-\x7F]/.test(set)) return { kind: 'emoji', text: set, tone }
    for (const [re, Icon] of KEYWORDS) if (re.test(set.toLowerCase())) return { kind: 'glyph', Icon, tone }
  }
  // 2. A keyword in the name ("Team Directory" -> people).
  const key = `${name} ${app.slug.replace(/[_-]/g, ' ')}`.toLowerCase()
  for (const [re, Icon] of KEYWORDS) if (re.test(key)) return { kind: 'glyph', Icon, tone }
  // 3. The category default.
  if (cat && CATEGORY[cat]) return { kind: 'glyph', Icon: CATEGORY[cat], tone }
  // 4. A generic glyph. Never a letter.
  return { kind: 'glyph', Icon: GENERIC[hash(name.toLowerCase() || app.slug) % GENERIC.length], tone }
}
