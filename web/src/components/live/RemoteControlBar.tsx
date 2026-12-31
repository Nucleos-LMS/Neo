import { useEffect, useState } from 'react'
import { Desktop, Plus, Robot, HandPointing } from '@phosphor-icons/react'
import { startPoll } from '../../lib/poll'

/**
 * The remote-control strip: WHICH computer the streamed browser runs on, and
 * (optionally) WHO is driving it. One component for both surfaces that host
 * a streamed browser — the sign-in CONNECT_CARD and the thread's right-pane
 * browser. Both show the device, let you choose it, and let either side take
 * control.
 *
 * Extracted from ConnectCard verbatim (device poll, per-viewer labelling,
 * "Connect your computer" steer) so the two can never drift apart again.
 */

/** Settings → Desktop app: the Mac/Windows installers + "Connect this Mac". */
export const DESKTOP_SETUP_HREF = '/app/settings/desktop'

export type RuntimeDevice = {
  label: string
  online?: boolean
  bridge_ready?: boolean
  bridge_running?: boolean | null
  bridge_error?: string | null
  seconds_ago?: number | null
  version?: string | null
  /** Paired to the person viewing the card (vs. shared with them). */
  owned?: boolean
  owner_email?: string | null
}

export type Driver = 'you' | 'neo'

export function deviceStatus(d: RuntimeDevice): string {
  return d.bridge_ready
    ? 'ready'
    : d.online
      ? d.bridge_error
        ? 'bridge error'
        : d.bridge_running === false
          ? 'bridge off'
          : 'app online'
      : 'offline'
}

/** Live list of the viewer's paired computers (owner-scoped server-side).
 *  Through startPoll: never overlapping, bounded, capped. */
export function useRuntimeDevices(enabled = true) {
  const [devices, setDevices] = useState<RuntimeDevice[]>([])
  const [loaded, setLoaded] = useState(false)
  useEffect(() => {
    if (!enabled) return
    let stopped = false
    const h = startPoll(async signal => {
      const r = await fetch('/api/desktop/status', { signal })
      const d = (await r.json()) as { ok?: boolean; devices?: RuntimeDevice[] }
      if (!stopped && d?.ok) {
        setDevices(Array.isArray(d.devices) ? d.devices : [])
        setLoaded(true)
      }
    }, { intervalMs: 30000 })
    return () => {
      stopped = true
      h.stop()
    }
  }, [enabled])
  return { devices, loaded }
}

/** Desktop 0.8.0 labels a device "<hostname> · <os user>";
 *  everything saved before then holds the bare hostname. */
export const LABEL_SEP = ' · '
const hostPart = (label: string) => label.split(LABEL_SEP)[0].trim()

/** The runtime the picker can HONESTLY show and send.
 *
 *  A <select> whose value matches no <option> displays its first option. If
 *  a card's saved runtime is "Office-Mac.local" (pre-0.8.0)
 *  and the device is now "Office-Mac.local · demo", the picker
 *  READ "Auto" while every tap sent the dead label and got a 409. So: a bare
 *  hostname maps to the one device that carries it; anything else no device
 *  answers to becomes "auto" (once the device list has loaded). */
export function resolveRuntime(runtime: string, devices: RuntimeDevice[], loaded: boolean): string {
  if (!runtime || runtime === 'auto' || runtime === 'vps') return runtime || 'auto'
  if (!loaded || devices.some(d => d.label === runtime)) return runtime
  if (!runtime.includes(LABEL_SEP)) {
    const legacy = devices.filter(d => hostPart(d.label) === runtime)
    if (legacy.length === 1) return legacy[0].label
  }
  return 'auto'
}

export function RemoteControlBar({
  runtime,
  onRuntime,
  runningOn,
  driver,
  onDriver,
  driverAsk,
  verb = 'Connect',
  noun = 'this',
  className = '',
  devices = [],
  loaded = false,
  autoResolved = '',
  compact = false,
}: {
  runtime: string
  /** A phone-width pane: the long explanatory notes
   *  (no computer connected, datacenter heads-up) cost the page its height;
   *  the "Connect your computer" button already says the same thing. */
  compact?: boolean
  /** Auto, as it actually resolved on the live session: the
   *  picker reads "Auto · <device>" so Auto never hides where it runs. */
  autoResolved?: string
  /** Omit for a READ-ONLY bar: no device picker, just where it runs. The
   *  thread's browser pane is read-only (P0b: "I shouldn't have
   *  the option to choose one") — the card that opened it chose. */
  onRuntime?: (next: string) => void
  devices?: RuntimeDevice[]
  loaded?: boolean
  /** Where the browser ACTUALLY runs right now (read off the live session,
   *  never the requested runtime — auto can fall back to the server). */
  runningOn?: string
  /** Omit to hide the driver control (the sign-in card is human-only). */
  driver?: Driver
  onDriver?: (next: Driver) => void
  /** Neo asked to drive: the "Let Neo drive" button gets the emphasis. */
  driverAsk?: string
  verb?: string
  /** "this sign-in" (card) / "this browser" (pane) in the no-device note. */
  noun?: string
  className?: string
}) {
  const selected = devices.find(d => d.label === runtime)
  // Per VIEWER, not per thread: label what isn't
  // yours, and when nothing is, lead with setting yours up.
  const ownsDevice = devices.some(d => d.owned !== false)
  if (!onRuntime) {
    return (
      <ReadOnlyBar
        className={className}
        runningOn={runningOn || (runtime === 'vps' ? 'Neo cloud (server)' : runtime && runtime !== 'auto' ? runtime : '')}
        driver={driver}
        onDriver={onDriver}
        driverAsk={driverAsk}
      />
    )
  }
  return (
    <div className={className}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="inline-flex items-center gap-1.5 text-2xs font-medium uppercase tracking-wide text-ink-muted">
          <Desktop size={14} weight="bold" />
          Runs on
        </span>
        <select
          value={runtime}
          onChange={e => onRuntime(e.target.value)}
          aria-label="Where this browser session runs"
          className="min-w-0 flex-1 rounded-pill border border-line bg-paper px-2.5 py-1 text-2xs text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-ink/30"
        >
          <option value="auto">
            {/* Just "Auto": naming a device here
                promised a machine the run could silently fall back off of.
                Pick a device to pin it. */}
            {autoResolved ? `Auto · ${autoResolved}` : 'Auto'}
          </option>
          {runtime !== 'auto' && runtime !== 'vps' && !devices.some(d => d.label === runtime) && (
            // Never let the select fall back to DISPLAYING "Auto" for a value
            // it doesn't list: show what will actually be sent.
            <option value={runtime}>{runtime} — not found</option>
          )}
          {devices.map(d => (
            <option key={d.label} value={d.label}>
              {d.label}
              {d.owned === false ? ` (shared by ${d.owner_email || 'a teammate'})` : ''} — {deviceStatus(d)}
            </option>
          ))}
          <option value="vps">Neo cloud — runs on the server</option>
        </select>
        <a
          href={DESKTOP_SETUP_HREF}
          data-testid="connect-own-device"
          className="inline-flex items-center gap-1 rounded-pill border border-line px-2.5 py-1 text-2xs text-ink-soft hover:border-ink-muted hover:text-ink"
        >
          <Plus size={12} weight="bold" />
          {ownsDevice ? 'Add a computer' : 'Connect your computer'}
        </a>
      </div>
      {(runningOn || driver) && (
        <div className="mt-1.5 flex flex-wrap items-center gap-2">
          {runningOn && (
            <span data-testid="running-on" className="text-2xs text-ink-soft">
              Running on <span className="font-medium text-ink">{runningOn}</span>
            </span>
          )}
          {driver && onDriver && <DriverToggle driver={driver} onDriver={onDriver} driverAsk={driverAsk} />}
        </div>
      )}
      {driverAsk && driver === 'you' && (
        <p className="mt-1 text-2xs text-blue" data-testid="driver-ask">
          Neo wants to drive{driverAsk !== '1' ? `: ${driverAsk}` : ''}. Tap Let Neo drive.
        </p>
      )}
      {loaded && !ownsDevice && !compact && (
        <p className="mt-1 text-2xs leading-snug text-ink-soft" data-testid="no-own-device">
          You don't have a computer connected to Neo yet, so {noun} would run in
          Neo's cloud browser. To use your own computer and network,{' '}
          <a className="underline" href={DESKTOP_SETUP_HREF}>install Neo for Mac or Windows</a>{' '}
          and connect it, then tap {verb}.
        </p>
      )}
      {selected?.bridge_error && (
        <p className="mt-1 text-2xs text-amber">
          {selected.label}: {selected.bridge_error}
        </p>
      )}
      {runtime === 'vps' && !compact && (
        <p className="mt-1 text-2xs text-ink-muted">
          Heads up: some sites (Airbnb, LinkedIn) add extra verification for
          a browser on a server. One on your own desktop usually sees less of it.
        </p>
      )}
    </div>
  )
}

const seg =
  'inline-flex items-center gap-1 rounded-pill px-2.5 py-1 text-2xs transition-colors ' +
  'focus:outline-none focus-visible:ring-2 focus-visible:ring-blue'

/** Who drives: the human, or Neo. Shared by the card and the pane. */
function DriverToggle({
  driver,
  onDriver,
  driverAsk,
}: {
  driver: Driver
  onDriver: (next: Driver) => void
  driverAsk?: string
}) {
  return (
    <div role="group" aria-label="Who is driving" className="ml-auto inline-flex gap-0.5 rounded-pill border border-line p-0.5">
    <button
      type="button"
      aria-pressed={driver === 'you'}
      onClick={() => onDriver('you')}
      className={seg + (driver === 'you' ? ' bg-ink text-paper' : ' text-ink-soft hover:bg-bubble')}
    >
      <HandPointing size={12} weight="bold" />
      {driver === 'you' ? "You're driving" : 'Take over'}
    </button>
    <button
      type="button"
      aria-pressed={driver === 'neo'}
      onClick={() => onDriver('neo')}
      className={
        seg +
        (driver === 'neo'
          ? ' bg-blue text-on-blue'
          : driverAsk
            ? ' bg-blue/15 text-blue animate-pulse'
            : ' text-ink-soft hover:bg-bubble')
      }
    >
      <Robot size={12} weight="bold" />
      {driver === 'neo' ? 'Neo is driving' : 'Let Neo drive'}
    </button>
    </div>
  )
}

/** The pane's bar: WHERE it runs (read-only) and who drives. No picker. */
function ReadOnlyBar({
  className,
  runningOn,
  driver,
  onDriver,
  driverAsk,
}: {
  className: string
  runningOn: string
  driver?: Driver
  onDriver?: (next: Driver) => void
  driverAsk?: string
}) {
  return (
    <div className={className} data-testid="runs-on-readonly">
      <div className="flex flex-wrap items-center gap-2">
        <span className="inline-flex items-center gap-1.5 text-2xs text-ink-soft">
          <Desktop size={14} weight="bold" className="text-ink-muted" />
          <span data-testid="running-on">
            Running on <span className="font-medium text-ink">{runningOn || 'picking automatically…'}</span>
          </span>
        </span>
        {driver && onDriver && <DriverToggle driver={driver} onDriver={onDriver} driverAsk={driverAsk} />}
      </div>
      {driverAsk && driver === 'you' && (
        <p className="mt-1 text-2xs text-blue" data-testid="driver-ask">
          Neo wants to drive{driverAsk !== '1' ? `: ${driverAsk}` : ''}. Tap Let Neo drive.
        </p>
      )}
    </div>
  )
}
