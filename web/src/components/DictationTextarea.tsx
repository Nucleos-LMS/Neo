import { forwardRef, useRef, useState } from 'react'
import clsx from 'clsx'
import { CircleNotch } from '@phosphor-icons/react'
import { MicButton } from './MicButton'
import { useDictation } from '../hooks/useDictation'

/**
 * THE shared multi-line text box with the composer's voice UX (Avery:
 * "same ux of task input to have mic option to talk,
 * see text and recording status if on ... should be a common component for
 * other input text boxes in Neo to use"). Use it for any free-text field
 * that isn't the chat composer itself.
 *
 *   - The mic is the composer's own MicButton, full form: while recording it
 *     opens the tray (live waveform, m:ss timer, cancel, stop).
 *   - Words stream in as you talk: committed words land in the box as if
 *     typed; the live guess is drawn lighter right after them by a mirror
 *     behind the textarea (same trick as the composer — a textarea can't
 *     style part of its value).
 *   - "Listening…" / "Transcribing…" shows where the next word will land,
 *     and is announced to screen readers.
 *   - It never submits. Dictation fills the box; the person reviews it.
 *   - It defers to hands-free: it never ends a conversation running in
 *     another pane.
 */
type Props = Omit<React.TextareaHTMLAttributes<HTMLTextAreaElement>, 'value' | 'onChange'> & {
  value: string
  onChange: (next: string) => void
  /** Accessible name of the mic button. */
  micLabel?: string
  /** Wrapper class (the bordered box). */
  boxClassName?: string
}

export const DictationTextarea = forwardRef<HTMLTextAreaElement, Props>(function DictationTextarea(
  { value, onChange, micLabel = 'Dictate', boxClassName, className, placeholder, rows = 4, disabled, ...rest },
  ref,
) {
  const d = useDictation(value, onChange)
  const ghostRef = useRef<HTMLDivElement>(null)
  const [micActive, setMicActive] = useState(false)
  const showGhost = !!(d.interim || d.status)
  // Mirror and textarea MUST share box, font and wrapping so the guess sits
  // exactly where the next word will land.
  const text = 'px-3 py-2 text-[15px] leading-relaxed'

  return (
    <div>
      <div
        className={clsx(
          'rounded-card border border-line bg-paper focus-within:border-blue',
          d.recording && 'border-red/60 focus-within:border-red/60',
          boxClassName,
        )}
      >
        <div className="relative">
          <div
            ref={ghostRef}
            aria-hidden="true"
            data-testid="dictation-live-ghost"
            className={clsx('pointer-events-none absolute inset-0 overflow-hidden whitespace-pre-wrap break-words', text)}
          >
            <span className="invisible">{value}</span>
            {d.interim ? (
              <span className="text-ink-muted">{value && !/\s$/.test(value) ? ' ' : ''}{d.interim}</span>
            ) : d.status ? (
              <span data-testid="dictation-status" className="text-ink-muted">
                {value && !/\s$/.test(value) ? ' ' : ''}
                <CircleNotch size={13} weight="bold" className="mr-1 inline-block animate-spin align-[-2px]" />
                {d.status}
              </span>
            ) : null}
          </div>
          <textarea
            ref={ref}
            rows={rows}
            value={value}
            disabled={disabled}
            onChange={e => d.setText(e.target.value)}
            onScroll={e => {
              if (ghostRef.current) ghostRef.current.scrollTop = e.currentTarget.scrollTop
            }}
            placeholder={showGhost ? '' : placeholder}
            spellCheck
            className={clsx(
              'relative block w-full resize-none bg-transparent text-ink placeholder:text-ink-muted focus:outline-none disabled:opacity-60',
              text,
              className,
            )}
            {...rest}
          />
        </div>
        <div className="flex items-center justify-end gap-2 px-2 pb-1.5">
          <div className={clsx('flex', micActive && 'min-w-0 flex-1')}>
            <MicButton
              deferToHandsFree
              label={micLabel}
              disabled={disabled}
              onActiveChange={setMicActive}
              {...d.micProps}
            />
          </div>
        </div>
      </div>
      <span className="sr-only" role="status" aria-live="polite">{d.status || d.micError || ''}</span>
      {d.micError && !d.recording && (
        <p className="mt-1 px-1 text-2xs text-danger" data-testid="dictation-error">{d.micError}</p>
      )}
    </div>
  )
})
