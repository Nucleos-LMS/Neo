import clsx from 'clsx'

/**
 * Phone-shaped chrome wrapper — drops a scene into a 390×844 viewport
 * sized device (iPhone 15) for mobile mocks viewed on desktop. The
 * inner element scrolls independently; the chrome is purely visual.
 */
export function PhoneFrame({
  children,
  className,
}: {
  children: React.ReactNode
  className?: string
}) {
  return (
    <div
      className={clsx(
        'mx-auto mt-6 mb-12 w-[390px] max-w-full',
        className,
      )}
    >
      <div className="relative">
        {/* Device chrome */}
        <div className="rounded-[44px] border border-line2 bg-ink p-2 shadow-[0_24px_60px_-12px_rgba(15,17,21,0.35),0_8px_20px_-6px_rgba(15,17,21,0.2)]">
          <div className="relative h-[820px] overflow-hidden rounded-[36px] bg-canvas">
            {/* Notch */}
            <div className="pointer-events-none absolute left-1/2 top-2 z-30 h-6 w-28 -translate-x-1/2 rounded-pill bg-ink" />
            {/* Inner viewport */}
            <div className="h-full overflow-y-auto">{children}</div>
          </div>
        </div>
        {/* Device label */}
        <p className="mt-3 text-center text-2xs uppercase tracking-[0.18em] text-ink-muted">
          iPhone 15 · 390 × 844
        </p>
      </div>
    </div>
  )
}
