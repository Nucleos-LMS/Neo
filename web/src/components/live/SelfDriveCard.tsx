import { useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { AccentButton } from '../ui'
import { PaperPlaneTilt, CheckCircle, CircleNotch, Trash, SteeringWheel } from '@phosphor-icons/react'
import { CardFooter } from './CardChrome'
import { updateDraft, type DraftMeta } from '../../lib/api'

/**
 * SELF-DRIVING: Neo's suggestion of what YOU would say next.
 *
 * The owner: *"when toggled it automates my response after echos to
 * have best next response, keeps a thread going and checks back every x
 * minutes by default two. In first iteration every self driving response is a
 * draft that needs to be approved."*
 *
 * So this card is deliberately NOT an outward-send card. Its body is the
 * human's own next message, and Send posts it through the ordinary composer —
 * the same bytes, the same author, the same worker dispatch as a message typed
 * into the box below. Nothing leaves the building, which is exactly why the
 * first iteration can be a draft and still be useful: the loop runs itself
 * right up to the point a person would have to think, and stops there.
 *
 * The body is editable before it goes. An edit PATCHes the stored draft, so
 * what posts is what is on the card (the WYSIWYG rule every other card here
 * learned the hard way) rather than the model's original wording.
 */

const DEBOUNCE_MS = 600

function metaBody(meta: DraftMeta | undefined): string {
  const b = (meta as { body?: unknown } | undefined)?.body
  return typeof b === 'string' ? b : ''
}

export function SelfDriveCard({
  taskNumber,
  draftId,
  meta,
  onSend,
  onDiscard,
}: {
  taskNumber: number | string
  draftId: string
  meta: DraftMeta | undefined
  onSend: () => Promise<void>
  onDiscard?: () => Promise<void>
}) {
  const [body, setBody] = useState(() => metaBody(meta))
  const [sending, setSending] = useState(false)
  const [sent, setSent] = useState<boolean>(
    () => Boolean((meta as { sent?: boolean } | undefined)?.sent),
  )
  const [discarding, setDiscarding] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const dirty = useRef(false)

  // A fresh server load after a stale mount must not clobber an edit in
  // progress — only adopt the server body while the textarea is untouched.
  useEffect(() => {
    if (!dirty.current) setBody(metaBody(meta))
    if ((meta as { sent?: boolean } | undefined)?.sent) setSent(true)
  }, [meta])

  useEffect(() => () => { if (timer.current) clearTimeout(timer.current) }, [])

  function edit(next: string) {
    dirty.current = true
    setBody(next)
    if (timer.current) clearTimeout(timer.current)
    timer.current = setTimeout(() => {
      updateDraft(taskNumber, draftId, { body: next }).catch(() => {
        /* the Send path re-sends the body it has, so a failed autosave is
           not a lost edit — it only means the row is briefly behind. */
      })
    }, DEBOUNCE_MS)
  }

  async function handleSend() {
    if (!body.trim()) return
    setSending(true)
    setError(null)
    try {
      // Flush a pending autosave FIRST, so the server sends the edited text
      // and not the model's original draft.
      if (timer.current) { clearTimeout(timer.current); timer.current = null }
      if (dirty.current) await updateDraft(taskNumber, draftId, { body })
      await onSend()
      setSent(true)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Send failed')
    } finally {
      setSending(false)
    }
  }

  async function handleDiscard() {
    if (!onDiscard) return
    setDiscarding(true)
    try { await onDiscard() } catch { setDiscarding(false) }
  }

  const mins = Number((meta as { minutes?: unknown } | undefined)?.minutes) || 2

  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label="Self-driving suggestion"
        className="ml-12 max-w-[38rem] overflow-hidden rounded-card border border-blue/40 bg-paper shadow-soft"
      >
        <header className="flex items-center justify-between gap-3 border-b border-line px-4 py-2.5">
          <div className="flex items-center gap-2 text-2xs uppercase tracking-wide text-blue">
            <SteeringWheel size={14} weight="fill" />
            Self-driving · your next message
          </div>
          <span className="shrink-0 text-2xs text-ink-muted">every {mins}m</span>
        </header>

        {sent ? (
          <p className="px-4 py-3 text-[15px] leading-relaxed text-ink whitespace-pre-wrap">{body}</p>
        ) : (
          <textarea
            value={body}
            onChange={e => edit(e.target.value)}
            rows={Math.min(10, Math.max(3, body.split('\n').length + 1))}
            aria-label="Suggested message"
            className={clsx(
              'w-full resize-y bg-transparent px-4 py-3 text-[15px] leading-relaxed text-ink',
              'focus:outline-none',
            )}
          />
        )}

        {error && <p className="px-4 pb-2 text-2xs text-red">{error}</p>}

        <CardFooter>
          {sent ? (
            <span className="inline-flex items-center gap-1.5 text-2xs uppercase tracking-wide text-green">
              <CheckCircle size={14} weight="fill" /> Posted
            </span>
          ) : (
            <>
              {onDiscard && (
                <button
                  type="button"
                  onClick={handleDiscard}
                  disabled={discarding || sending}
                  className="inline-flex items-center gap-1.5 rounded-pill px-3 py-1 text-2xs uppercase tracking-wide text-ink-muted transition-colors hover:bg-bubble disabled:opacity-60"
                >
                  <Trash size={13} /> {discarding ? 'Discarding…' : 'Discard'}
                </button>
              )}
              <AccentButton size="xs" weight="medium" uppercase hover="none" className="px-3 transition-opacity hover:opacity-90" onClick={handleSend}
                disabled={sending || !body.trim()}>
                {sending ? <CircleNotch size={13} className="animate-spin" /> : <PaperPlaneTilt size={13} weight="fill" />}
                {sending ? 'Sending…' : 'Send as me'}
              </AccentButton>
            </>
          )}
        </CardFooter>
      </article>
    </div>
  )
}
