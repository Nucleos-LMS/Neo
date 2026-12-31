import { useCallback, useEffect, useState } from 'react'
import { BellRinging, X } from '@phosphor-icons/react'
import { enablePush, getPushState } from '../lib/push'
import { AccentButton } from './ui'

/**
 * A subtle "Turn on notifications" affordance for Home.
 *
 * Only renders when ALL of: the browser supports push, the backend has push
 * enabled (VAPID keys present), notification permission hasn't been denied,
 * and this browser isn't already subscribed. Otherwise it renders nothing —
 * so on a stock deploy (no VAPID keys) it's invisible and inert.
 *
 * Subscribing REQUIRES a user gesture (the button click), which also triggers
 * the permission prompt. A local-dismiss (X) hides it for the session so it's
 * not nagging; it reappears on a fresh load if still unsubscribed.
 */
export function PushPrompt() {
  const [show, setShow] = useState(false)
  const [publicKey, setPublicKey] = useState<string | undefined>(undefined)
  const [busy, setBusy] = useState(false)
  const [dismissed, setDismissed] = useState(false)

  useEffect(() => {
    const ctrl = new AbortController()
    getPushState(ctrl.signal)
      .then((s) => {
        // Show only when actionable: supported + backend-enabled + not already
        // subscribed + the user hasn't hard-denied the permission.
        const actionable =
          s.supported && s.enabled && !s.subscribed && s.permission !== 'denied'
        setShow(actionable)
        setPublicKey(s.publicKey)
      })
      .catch(() => setShow(false))
    return () => ctrl.abort()
  }, [])

  const onEnable = useCallback(async () => {
    if (busy) return
    setBusy(true)
    const ok = await enablePush(publicKey)
    setBusy(false)
    if (ok) setShow(false)
  }, [busy, publicKey])

  if (!show || dismissed) return null

  return (
    <section className="flex items-center gap-3 rounded-2xl border border-line bg-blue-soft/40 px-4 py-3">
      <BellRinging size={20} weight="duotone" className="shrink-0 text-blue" />
      <div className="min-w-0 flex-1">
        <p className="text-[14px] font-medium text-ink">Turn on notifications</p>
        <p className="mt-0.5 text-[13px] text-ink-soft">
          Get a browser notification when Neo replies — even when this tab isn't
          focused.
        </p>
      </div>
      <AccentButton weight="medium" className="shrink-0 px-3 text-[13px]" onClick={onEnable}
        disabled={busy}>
        {busy ? 'Enabling…' : 'Enable'}
      </AccentButton>
      <button
        type="button"
        onClick={() => setDismissed(true)}
        aria-label="Dismiss"
        className="shrink-0 rounded-full p-1 text-ink-muted transition-colors hover:bg-bubble hover:text-ink"
      >
        <X size={14} weight="bold" />
      </button>
    </section>
  )
}
