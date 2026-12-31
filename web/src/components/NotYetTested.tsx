import clsx from 'clsx'

/** Said where a person adds an app: it comes with Neo, but nobody has tried it
 * with a real account yet. The server decides (app_catalog.not_yet_tested). */
export function NotYetTested({ className }: { className?: string }) {
  return (
    <span
      title="This app comes with Neo, but nobody has tried it with a real account yet."
      className={clsx('mt-1 inline-flex items-center rounded-pill bg-orange-soft px-2 py-0.5 text-2xs font-medium text-orange-deep', className)}
    >
      Not yet tested
    </span>
  )
}
