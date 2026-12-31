/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{js,ts,jsx,tsx}'],
  theme: {
    extend: {
      colors: {
        canvas: 'var(--color-canvas)',
        paper: 'var(--color-paper)',
        surface: 'var(--color-surface)',
        bubble: 'var(--color-bubble)',
        ink: 'var(--color-ink)',
        'ink-soft': 'var(--color-ink-soft)',
        'ink-muted': 'var(--color-ink-muted)',
        line: 'var(--color-line)',
        line2: 'var(--color-line2)',

        /* vivid object/action colors */
        red:    { DEFAULT: 'var(--color-red)',    soft: 'var(--color-red-soft)',    deep: 'var(--color-red-deep)' },
        orange: { DEFAULT: 'var(--color-orange)', soft: 'var(--color-orange-soft)', deep: 'var(--color-orange-deep)' },
        yellow: { DEFAULT: 'var(--color-yellow)', soft: 'var(--color-yellow-soft)' },
        green:  { DEFAULT: 'var(--color-green)',  soft: 'var(--color-green-soft)',  deep: 'var(--color-green-deep)' },
        blue:   { DEFAULT: 'var(--color-blue)',   soft: 'var(--color-blue-soft)',   deep: 'var(--color-blue-deep)' },
        purple: { DEFAULT: 'var(--color-purple)', soft: 'var(--color-purple-soft)', deep: 'var(--color-purple-deep)' },
        pink:   { DEFAULT: 'var(--color-pink)',   soft: 'var(--color-pink-soft)' },

        /* Neo brand mint */
        echo:   { DEFAULT: 'var(--color-echo)',   soft: 'var(--color-echo-soft)',   deep: 'var(--color-echo-deep)' },

        /* AA label colours for text ON a filled accent. Pair each with its
           OWN fill: `bg-blue text-on-blue`, `bg-red text-on-red`. Never
           `text-white` on a fill — it is not theme-aware. */
        'on-blue':      'var(--color-on-blue)',
        'on-echo':      'var(--color-on-echo)',
        'on-echo-deep': 'var(--color-on-echo-deep)',
        'on-red':       'var(--color-on-red)',
        'on-teal':      'var(--color-on-teal)',
        'on-green':     'var(--color-on-green)',
        'on-amber':     'var(--color-on-amber)',
        'on-purple':    'var(--color-on-purple)',
        'on-molten':    'var(--color-on-molten)',
        'on-orange':    'var(--color-on-orange)',

        /* Brand accents for direct use */
        navy:     'var(--color-navy)',
        teal:     { DEFAULT: 'var(--color-teal)', deep: 'var(--color-teal-deep)', soft: 'var(--color-teal-soft)', tint: 'var(--color-teal-tint)' },
        'dxp-orange': 'var(--color-dxp-orange)',

        /* Named palette aliases for direct use */
        crimson:  'var(--color-crimson)',
        moss:     'var(--color-moss)',
        amber:    'rgb(var(--color-amber-rgb) / <alpha-value>)',
        /* `amber` stays a bare channel triplet so `bg-amber/15` keeps working;
           its AA pill label therefore has to be a sibling, not `amber.deep`. */
        'amber-deep': 'var(--color-amber-deep)',
        molten:   'var(--color-molten)',
        oxblood:  'var(--color-oxblood)',
        'block-blue': 'var(--color-block-blue)',

        /* legacy aliases */
        sage:   { DEFAULT: 'var(--color-sage)',   soft: 'var(--color-sage-soft)',   deep: 'var(--color-sage-deep)' },
        sand:   { DEFAULT: 'var(--color-sand)',   soft: 'var(--color-sand-soft)' },
        sun:    { DEFAULT: 'var(--color-sun)',    soft: 'var(--color-sun-soft)' },
        danger: 'var(--color-danger)',
      },
      fontFamily: {
        sans: ['"Inter"', 'system-ui', '-apple-system', '"Segoe UI"', 'Roboto', 'sans-serif'],
        serif: ['"Instrument Serif"', '"Fraunces"', 'Georgia', 'serif'],
        mono: ['"JetBrains Mono"', '"SF Mono"', 'monospace'],
      },
      fontSize: {
        '2xs': ['0.6875rem', { lineHeight: '1rem' }],
      },
      borderRadius: {
        card: '12px',
        pill: '999px',
      },
      boxShadow: {
        soft: '0 1px 2px rgba(28,28,28,0.04), 0 2px 8px rgba(28,28,28,0.04)',
        lift: '0 2px 4px rgba(28,28,28,0.06), 0 8px 24px rgba(28,28,28,0.06)',
      },
      transitionTimingFunction: {
        humanist: 'cubic-bezier(0.4, 0.0, 0.2, 1)',
      },
    },
  },
  plugins: [],
}
