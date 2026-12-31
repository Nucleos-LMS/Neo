import { CircleNotch, MagnifyingGlass } from '@phosphor-icons/react'
import { MicButton } from './MicButton'
import { useDictation } from '../hooks/useDictation'

/**
 * The task search box, with a mic at its right end (Avery:
 * "there should be a mic icon at the other end inside it, and it should
 * allow you to talk in there, with the same interface where you see the words
 * as they go and the status of its processing. By default it does not send").
 *
 * The mic is the composer's own MicButton (live Deepgram words + the clip
 * fallback), in its compact in-field form. Committed words land in the box as
 * if typed — the page's ordinary debounced search runs on them — and the live
 * guess is drawn lighter after the text, the way the composer draws it. There
 * is nothing to send: a search box has no Send, and the mic never submits.
 *
 * It defers to hands-free (never takes the mic from a running hands-free
 * session) and, being an ordinary MicButton, releases the mic on Stop and on
 * unmount (navigating away).
 */
export function DictationSearchInput({
  value,
  onChange,
  placeholder,
  searching = false,
}: {
  value: string
  onChange: (next: string) => void
  placeholder: string
  searching?: boolean
}) {
  const { setText, interim, recording, status, micError, micProps } = useDictation(value, onChange)

  return (
    <div>
      <div className="relative">
        <MagnifyingGlass
          size={15}
          className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-muted"
        />
        <input
          type="search"
          value={value}
          onChange={e => setText(e.target.value)}
          placeholder={interim || status ? '' : placeholder}
          aria-label="Search tasks"
          className="w-full rounded-pill border border-line bg-paper py-2 pl-9 pr-16 text-[14px] text-ink placeholder:text-ink-muted focus:border-line2 focus:outline-none focus:ring-2 focus:ring-blue/30"
        />
        {/* The live guess, lighter, right after the typed/committed text —
            the input itself can't style part of its value (Composer does the
            same with a mirror behind its textarea). */}
        {(interim || status) && (
          <div
            aria-hidden="true"
            data-testid="search-live-ghost"
            className="pointer-events-none absolute inset-y-0 left-9 right-16 flex items-center overflow-hidden whitespace-nowrap text-[14px]"
          >
            <span className="invisible">{value}</span>
            {interim ? (
              <span className="truncate text-ink-muted">{value && !/\s$/.test(value) ? ' ' : ''}{interim}</span>
            ) : (
              <span className="text-ink-muted">
                {value ? ' ' : ''}
                <CircleNotch size={12} weight="bold" className="mr-1 inline-block animate-spin align-[-1px]" />
                {status}
              </span>
            )}
          </div>
        )}
        <span className="sr-only" role="status" aria-live="polite">{status || micError || ''}</span>
        <div className="absolute right-2 top-1/2 flex -translate-y-1/2 items-center gap-1">
          {searching && !recording && (
            <span className="animate-pulse text-2xs text-ink-muted">…</span>
          )}
          <MicButton
            compact
            deferToHandsFree
            label="Search by voice"
            {...micProps}
          />
        </div>
      </div>
      {micError && !recording && (
        <p className="mt-1 px-3 text-2xs text-danger">{micError}</p>
      )}
    </div>
  )
}
