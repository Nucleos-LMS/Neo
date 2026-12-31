import { useEffect, useRef, useState } from 'react'

/**
 * The page-state rule: a 2px line that is grey at rest and becomes the brand
 * stripe IN MOTION while the page beneath it is loading/revalidating.
 *
 * This is a LOADING indicator, not a thinking indicator — it reflects "is the
 * data on this screen being fetched right now", never "is Neo working on the
 * task" (the status pill/tab dots own that). It sits at the top of each
 * page's header — the spot the old static brand stripe occupied.
 *
 * MINIMUM HOLD: background revalidates finish in ~300ms — animating only for
 * the literal fetch window flashed for a frame and read as "no refresh
 * happened". Once triggered, the rainbow stays on for at
 * least MIN_SHOW_MS so every refresh is actually perceivable.
 */
const MIN_SHOW_MS = 900

export function RainbowRule({ active }: { active: boolean }) {
  const [shown, setShown] = useState(active)
  const onSince = useRef(0)
  useEffect(() => {
    if (active) {
      onSince.current = Date.now()
      setShown(true)
      return
    }
    const left = MIN_SHOW_MS - (Date.now() - onSince.current)
    if (left <= 0) {
      setShown(false)
      return
    }
    const t = window.setTimeout(() => setShown(false), left)
    return () => window.clearTimeout(t)
  }, [active])
  return (
    <div
      className={'rainbow-rule' + (shown ? ' rainbow-rule-active' : '')}
      aria-hidden="true"
    />
  )
}
