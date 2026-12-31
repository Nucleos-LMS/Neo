import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { CardFooter } from './CardChrome'
import {
  PaperPlaneTilt,
  CheckCircle,
  CircleNotch,
  WarningCircle,
  Trash,
  LinkedinLogo,
  FacebookLogo,
  XLogo,
  YoutubeLogo,
  Image as ImageIcon,
  ArrowSquareOut,
} from '@phosphor-icons/react'
import clsx from 'clsx'
import { AccentButton, StatePill } from '../ui'
import { EmailBodyEditor } from './EmailBodyEditor'
import { Lightbox } from '../Lightbox'
import { ScheduleControl } from './ScheduleControl'
import { asShown, useServedChange } from '../../lib/shownCard'
import { servedFileHref } from '../../lib/attachmentUrl'
import { updateDraft, getDraftStatus, type DraftMeta, type DraftSendSnapshot } from '../../lib/api'

/**
 * Editable draft card for a Buffer social post. Mirrors the chat/email draft
 * discipline (edit the body, then approve) but its Send **publishes the post
 * live** to the selected social channels (option B — not a Buffer draft). If a
 * schedule is set, the same Send fires at that time. Nothing goes out until a
 * human taps Publish.
 *
 * The channel chips toggle which of the org's connected channels (LinkedIn / X
 * / Facebook) the post publishes to; the selection PATCHes `channels` so the
 * backend publishes to exactly that set.
 */

const DEBOUNCE_MS = 600
const X_LIMIT = 280

/** X wraps every URL in a fixed-length t.co link (23 chars) regardless of the
 *  real URL length — counting raw characters flagged a ~208-char post as
 *  338/280 and blocked Publish. */
function xLength(text: string): number {
  return text.replace(/https?:\/\/\S+/g, 'x'.repeat(23)).length
}

type SaveState = 'idle' | 'saving' | 'saved' | 'error'

// Every service we know how to render a chip for, in display order.
const SERVICES: { key: string; label: string; Icon: typeof LinkedinLogo }[] = [
  { key: 'linkedin', label: 'LinkedIn', Icon: LinkedinLogo },
  { key: 'x', label: 'X', Icon: XLogo },
  { key: 'facebook', label: 'Facebook', Icon: FacebookLogo },
  { key: 'youtube', label: 'YouTube', Icon: YoutubeLogo },
]

/** Normalize a service name to our chip key (twitter → x). */
function svcKey(s: string): string {
  const v = s.toLowerCase().trim()
  return v === 'twitter' ? 'x' : v
}

function metaBody(meta: DraftMeta | undefined): string {
  const b = (meta as { body?: unknown } | undefined)?.body
  return typeof b === 'string' ? b : ''
}

function metaChannels(meta: DraftMeta | undefined): string[] {
  const c = (meta as { channels?: unknown } | undefined)?.channels
  if (Array.isArray(c)) return c.map(x => svcKey(String(x)))
  if (typeof c === 'string') return c.split(',').map(x => svcKey(x)).filter(Boolean)
  // Fall back to a single `service` field if that's all Neo emitted.
  const one = (meta as { service?: unknown } | undefined)?.service
  return typeof one === 'string' && one.trim() ? [svcKey(one)] : []
}

/** A suggested schedule time Neo pre-filled on the card (`schedule`), as epoch
 *  seconds. Accepts an epoch number, a numeric string, or an ISO-8601 string so
 *  the picker arrives pre-set to the launch window — the owner just taps to arm it.
 *  Returns null (no suggestion) if absent, unparseable, or already in the past. */
function metaSchedule(meta: DraftMeta | undefined): number | null {
  const s = (meta as { schedule?: unknown; scheduled_at?: unknown } | undefined)
  const raw = s?.schedule ?? s?.scheduled_at
  if (raw == null) return null
  let epoch: number | null = null
  if (typeof raw === 'number' && Number.isFinite(raw)) {
    epoch = raw
  } else if (typeof raw === 'string' && raw.trim()) {
    const n = Number(raw.trim())
    if (Number.isFinite(n) && /^\d+$/.test(raw.trim())) {
      epoch = n
    } else {
      const ms = Date.parse(raw.trim())
      if (!Number.isNaN(ms)) epoch = Math.floor(ms / 1000)
    }
  }
  if (epoch == null) return null
  // Tolerate epochs given in milliseconds.
  if (epoch > 1e12) epoch = Math.floor(epoch / 1000)
  return epoch * 1000 > Date.now() + 30_000 ? epoch : null
}

/** Live permalinks for a post that has already gone out, recorded on the card
 *  when it settled (`buffer_post_links`). A published card should link to the
 *  real posts, the way a placed cart settles into a receipt with the order on
 *  it — otherwise "Published" is a claim with nothing behind it. */
function metaLinks(meta: DraftMeta | undefined): { service: string; url: string }[] {
  const raw = (meta as { buffer_post_links?: unknown } | undefined)?.buffer_post_links
  if (!Array.isArray(raw)) return []
  return raw.flatMap(item => {
    const r = item as { service?: unknown; url?: unknown }
    const url = typeof r?.url === 'string' ? r.url : ''
    if (!url) return []
    return [{ service: svcKey(typeof r?.service === 'string' ? r.service : ''), url }]
  })
}

function metaImage(meta: DraftMeta | undefined): string | undefined {
  const m = (meta ?? {}) as Record<string, unknown>
  const u = m.image ?? m.image_url
  return typeof u === 'string' && u.trim() ? servedFileHref(u, meta) : undefined
}

export function EditableBufferDraftCard({
  taskNumber,
  draftId,
  meta,
  onSend,
  onDiscard,
}: {
  taskNumber: number | string
  draftId: string
  meta: DraftMeta | undefined
  onSend: (snapshot?: DraftSendSnapshot) => Promise<void>
  onDiscard?: () => Promise<void>
}) {
  const [body, setBody] = useState<string>(() => metaBody(meta))
  const serverRef = useRef<string>(body)
  const [save, setSave] = useState<SaveState>('idle')
  const [sending, setSending] = useState(false)
  const [sent, setSent] = useState<boolean>(() => Boolean((meta as { sent?: boolean } | undefined)?.sent))
  const [err, setErr] = useState<string | null>(null)
  const [selected, setSelected] = useState<string[]>(() => metaChannels(meta))
  const [schedAt, setSchedAt] = useState<number | null>(null)
  const schedLocalRef = useRef(0)
  const image = useMemo(() => metaImage(meta), [meta])
  const links = useMemo(() => metaLinks(meta), [meta])
  const [viewImage, setViewImage] = useState(false)
  const suggestedAt = useMemo(() => metaSchedule(meta), [meta])
  const debounceRef = useRef<number | undefined>(undefined)
  const mounted = useRef(true)

  // The served card changed (a reload after a turn rewrote it): display it.
  useServedChange(metaBody(meta), () => {
    if (body !== serverRef.current) return // unsaved typing wins
    serverRef.current = metaBody(meta)
    setBody(serverRef.current)
  })
  const servedChannels = metaChannels(meta)
  useServedChange(servedChannels.join(), () => setSelected(servedChannels))
  /** What this card displays: the edited text, and the card it belongs to. */
  const displayed = (): DraftSendSnapshot => ({
    ...(body !== metaBody(meta) ? { body } : {}),
    shown: asShown(meta, selected.join() !== servedChannels.join() ? { channels: selected } : {}),
  })

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      if (debounceRef.current) window.clearTimeout(debounceRef.current)
    }
  }, [])
  useEffect(() => {
    if ((meta as { sent?: boolean } | undefined)?.sent) setSent(true)
  }, [meta])

  // Hydrate sent + scheduled state from the server after mount (survives reload).
  useEffect(() => {
    if (sent || !draftId) return
    const ctrl = new AbortController()
    getDraftStatus(taskNumber, draftId, ctrl.signal)
      .then(r => {
        if (!mounted.current) return
        if (r.sent) setSent(true)
        if (r.scheduled_at !== undefined && Date.now() - schedLocalRef.current > 10_000) {
          setSchedAt(r.scheduled_at ?? null)
        }
      })
      .catch(() => {})
    return () => ctrl.abort()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskNumber, draftId])

  const commitBody = useCallback(
    async (next: string) => {
      if (next === serverRef.current) return
      setSave('saving')
      try {
        await updateDraft(taskNumber, draftId, { body: next })
        serverRef.current = next
        if (mounted.current) {
          setSave('saved')
          window.setTimeout(() => mounted.current && setSave('idle'), 1400)
        }
      } catch {
        if (mounted.current) setSave('error')
      }
    },
    [taskNumber, draftId],
  )

  const onBody = (next: string, immediate?: boolean) => {
    setBody(next)
    if (debounceRef.current) window.clearTimeout(debounceRef.current)
    if (immediate) void commitBody(next)
    else debounceRef.current = window.setTimeout(() => void commitBody(next), DEBOUNCE_MS)
  }

  // Toggle a channel and persist the new selection so Send publishes to it.
  const toggleChannel = useCallback(
    async (key: string) => {
      const next = selected.includes(key)
        ? selected.filter(k => k !== key)
        : [...selected, key]
      setSelected(next)
      try {
        await updateDraft(taskNumber, draftId, { channels: next })
      } catch {
        /* keep the optimistic UI; the send validates the set too */
      }
    },
    [selected, taskNumber, draftId],
  )

  const handleSend = async () => {
    setErr(null)
    if (!selected.length) {
      setErr('Pick at least one channel to publish to')
      return
    }
    if (debounceRef.current) window.clearTimeout(debounceRef.current)
    setSending(true)
    try {
      await commitBody(body) // flush the latest edit
      await onSend(displayed())
      if (mounted.current) setSent(true)
    } catch (e) {
      if (mounted.current) setErr(e instanceof Error ? e.message : 'Publish failed')
    } finally {
      if (mounted.current) setSending(false)
    }
  }

  const handleDiscard = useCallback(async () => {
    if (!onDiscard) return
    if (!window.confirm('Discard this post?')) return
    try {
      await onDiscard()
    } catch (e) {
      if (mounted.current) setErr(e instanceof Error ? e.message : 'Discard failed')
    }
  }, [onDiscard])

  // X has a hard character limit — surface it when X is a target.
  const xSelected = selected.includes('x')
  const xLen = xLength(body)
  const over = xSelected && xLen > X_LIMIT

  // Name the channels in the Published badge so status is explicit per card
  // ("Published to LinkedIn") instead of a bare "Published".
  const channelLabels = selected
    .map(k => SERVICES.find(s => s.key === k)?.label ?? k)
    .join(', ')

  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label="Buffer draft"
        className="ml-12 max-w-[38rem] overflow-hidden rounded-card border border-line bg-paper shadow-soft"
      >
        <header className="flex items-center justify-between border-b border-line px-4 py-2.5">
          <div className="flex items-center gap-2 text-2xs uppercase tracking-wide text-ink-muted">
            <span className="inline-block h-1.5 w-1.5 rounded-pill bg-teal" />
            Buffer post · publishes live
          </div>
          <SaveIndicator state={save} />
        </header>

        {/* Channel toggles — which connected channels this publishes to. */}
        <div className="flex items-center gap-2 border-b border-line px-4 py-2.5">
          <span className="w-14 shrink-0 text-2xs uppercase tracking-wide text-ink-muted">To</span>
          <div className="flex flex-wrap items-center gap-1.5">
            {SERVICES.map(({ key, label, Icon }) => {
              const on = selected.includes(key)
              return (
                <button
                  key={key}
                  type="button"
                  disabled={sent}
                  onClick={() => void toggleChannel(key)}
                  aria-pressed={on}
                  title={on ? `Publishing to ${label}` : `Click to add ${label}`}
                  className={clsx(
                    'inline-flex items-center gap-1 rounded-pill px-2 py-0.5 text-2xs font-medium transition-colors',
                    on
                      ? 'bg-teal-soft text-teal-deep'
                      : 'bg-bubble text-ink-muted hover:text-ink',
                    sent && 'opacity-70',
                  )}
                >
                  <Icon size={12} weight={on ? 'fill' : 'regular'} />
                  {label}
                </button>
              )
            })}
            {selected.length === 0 && (
              <span className="text-2xs text-red">no channel selected</span>
            )}
          </div>
        </div>

        {image && (
          <div className="flex items-center gap-2 border-b border-line px-4 py-2.5">
            <span className="inline-flex h-6 w-6 shrink-0 items-center justify-center">
              <ImageIcon size={14} weight="duotone" className="text-teal-deep" />
            </span>
            <button
              type="button"
              onClick={() => setViewImage(true)}
              title="View full size"
              className="rounded-card transition-transform hover:scale-[1.03] focus:outline-none focus-visible:ring-2 focus-visible:ring-blue/40"
            >
              <img
                src={image}
                alt="Post image"
                className="h-16 w-16 rounded-card border border-line object-cover"
              />
            </button>
            {viewImage && <Lightbox src={image} alt="Post image" onClose={() => setViewImage(false)} />}
          </div>
        )}

        <div className="px-4 py-3">
          <EmailBodyEditor
            id={`buffer-body-${draftId}`}
            value={body}
            disabled={sent}
            onBody={onBody}
          />
          {xSelected && (
            <div className={clsx('mt-1 text-right text-2xs', over ? 'text-red' : 'text-ink-muted')}>
              {xLen}/{X_LIMIT} for X
            </div>
          )}
        </div>

        {sent && links.length > 0 && (
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-line px-4 py-2.5">
            <span className="text-2xs uppercase tracking-wide text-ink-muted">Live</span>
            {links.map(({ service, url }) => {
              const label = SERVICES.find(sv => sv.key === service)?.label ?? service ?? 'Post'
              return (
                <a
                  key={url}
                  href={url}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center gap-1 text-2xs text-blue hover:underline"
                >
                  {label}
                  <ArrowSquareOut size={11} weight="bold" className="shrink-0" />
                </a>
              )
            })}
          </div>
        )}

        <CardFooter>
          {sent ? (
            <StatePill tone="green" size="md" className="shrink-0 whitespace-nowrap">
              <CheckCircle size={14} weight="fill" />
              {channelLabels ? `Published to ${channelLabels}` : 'Published'}
            </StatePill>
          ) : (
            <>
              {onDiscard && (
                <button
                  type="button"
                  onClick={handleDiscard}
                  disabled={sending}
                  className="mr-auto inline-flex items-center gap-1.5 rounded-pill px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink-muted transition-colors hover:bg-bubble hover:text-red"
                >
                  <Trash size={14} weight="bold" /> Discard
                </button>
              )}
              <ScheduleControl
                taskNumber={taskNumber}
                draftId={draftId}
                disabled={sending}
                initialScheduledAt={schedAt}
                beforeSchedule={async () => {
                  if (debounceRef.current) window.clearTimeout(debounceRef.current)
                  await commitBody(body)
                  return displayed()
                }}
                suggestedAt={suggestedAt}
                onScheduledChange={at => {
                  schedLocalRef.current = Date.now()
                  setSchedAt(at)
                }}
              />
              <AccentButton
                accent="teal"
                weight="medium"
                uppercase
                hover="none"
                onClick={handleSend}
                disabled={sending || over || selected.length === 0 || schedAt !== null}
                title={
                  schedAt !== null
                    ? 'This post is planned in Buffer. Cancel the plan first to publish it now.'
                    : undefined
                }
                className={clsx(
                  'transition-colors',
                  sending || over || selected.length === 0 || schedAt !== null
                    ? 'cursor-not-allowed opacity-60'
                    : 'hover:brightness-110',
                )}
              >
                <PaperPlaneTilt size={14} weight="fill" />
                {sending ? 'Publishing…' : 'Publish'}
              </AccentButton>
            </>
          )}
        </CardFooter>
      </article>
      {err && (
        <p className="ml-12 mt-1 flex items-center gap-1 text-2xs text-red">
          <WarningCircle size={12} weight="fill" /> {err}
        </p>
      )}
    </div>
  )
}

function SaveIndicator({ state }: { state: SaveState }) {
  if (state === 'saving')
    return (
      <span className="inline-flex items-center gap-1 text-2xs text-ink-muted">
        <CircleNotch size={12} weight="bold" className="animate-spin" /> Saving…
      </span>
    )
  if (state === 'saved')
    return (
      <span className="inline-flex items-center gap-1 text-2xs text-green">
        <CheckCircle size={12} weight="fill" /> Saved
      </span>
    )
  if (state === 'error')
    return (
      <span className="inline-flex items-center gap-1 text-2xs text-red">
        <WarningCircle size={12} weight="fill" /> Couldn't save
      </span>
    )
  return null
}
