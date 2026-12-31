import { useRef, useState } from 'react'
import type { RecorderState } from './useAudioRecorder'
import { joinText, replaceLiveSuffix, removeLiveSuffix } from '../lib/liveTranscript'

/**
 * The dictation wiring every Neo text box shares with the composer (Avery:
 * "it should have the same ux of task input to have
 * mic option to talk, see text and recording status if on, etc, should be a
 * common component for other input text boxes in Neo to use").
 *
 * Spread `micProps` onto a <MicButton>; draw `interim` lighter after the
 * text and `status` ("Listening…" / "Transcribing…") where the next word
 * lands. Committed words go through `onChange` exactly as if typed. Nothing
 * here ever submits: dictation fills the box, the person reviews it.
 */
export function useDictation(value: string, onChange: (next: string) => void) {
  // The text as of the LAST WRITE: live finals land between renders, so a
  // closure's `value` can be a word behind.
  const valueRef = useRef(value)
  valueRef.current = value
  const setText = (next: string | ((prev: string) => string)) => {
    const v = typeof next === 'function' ? next(valueRef.current) : next
    valueRef.current = v
    onChange(v)
  }
  const [interim, setInterim] = useState('')
  const [recState, setRecState] = useState<RecorderState>('idle')
  const [micError, setMicError] = useState<string | null>(null)

  const recording = recState === 'recording'
  const status =
    recState === 'transcribing'
      ? 'Transcribing…'
      : recording && !interim.trim()
        ? 'Listening…'
        : ''

  return {
    setText,
    interim,
    recState,
    recording,
    status,
    micError,
    micProps: {
      onStateChange: setRecState,
      onErrorChange: setMicError,
      onInterim: setInterim,
      onFinal: (t: string) => setText(prev => joinText(prev, t)),
      onDiscardLive: (live: string) => setText(prev => removeLiveSuffix(prev, live)),
      onTranscript: (t: string, live?: string) => setText(prev => replaceLiveSuffix(prev, live ?? '', t)),
    },
  }
}
