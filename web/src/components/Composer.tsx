import { useEffect, useMemo, useRef, useState } from 'react'
import { PaperPlaneTilt, Paperclip, X, File as FileIcon, CircleNotch } from '@phosphor-icons/react'
import { HandsFreeToggle, HandsFreeStatus, RecordingNotice, AutoSendRing } from './HandsFreeToggle'
import { useAutoSendCountdown, DICTATION_AUTO_SEND_MS, type Countdown } from '../lib/autoSendCountdown'
import { playSentChime, primeSentChime, sentChimeSetting } from '../lib/sentChime'
import { useDictationAutoSend, shouldArmDictationAutoSend, useDictationKeepListening, keepListeningApplies } from '../lib/dictationAutoSend'
import { MicButton, type MicHandle } from './MicButton'
import { saveStagedFiles, loadStagedFiles, clearStagedFiles } from '../lib/stagedFiles'
import { fileKey, mergePicked, snapshotPickedFiles } from '../lib/pickedFiles'
import { getParticipants, addParticipant, getMe, searchContacts, type Contact } from '../lib/api'
import { labelFromEmail, personFromName, PARTICIPANTS_CHANGED_EVENT, announceParticipantsChanged } from '../lib/live'
import { Avatar } from './Avatar'
import { useHandsFree } from '../lib/handsFree'
import { fitComposer, shouldStack } from '../lib/composerScroll'
import { joinText, replaceLiveSuffix, removeLiveSuffix } from '../lib/liveTranscript'
import { processingHint, processingLabel } from '../lib/processingHint'
import { splitTrailingSend } from '../lib/dictationSend'
import clsx from 'clsx'

import { assistantName } from '../lib/brand'
type MentionCandidate = { name: string; email: string }

/** Find an in-progress "@word" right before `pos`, so the dropdown only
 *  opens while actively typing a mention — not mid-word inside something
 *  like an email address. The char immediately before "@" (if any) must be
 *  a non-word character (or the "@" must be the very start of the text). */
function computeCaretWord(
  text: string,
  pos: number,
): { query: string; start: number; end: number } | null {
  const upToCaret = text.slice(0, pos)
  const m = /(^|[^\w@])@([A-Za-z0-9._-]*)$/.exec(upToCaret)
  if (!m) return null
  return { query: m[2], start: m.index + m[1].length, end: pos }
}

/** Pick the literal text to insert for a mention so it round-trips through
 *  the server's detector (neo/core/notify_user.py::find_mentions), which
 *  only matches "@word" or "@First Capitalized" (ONE extra word, title
 *  case) — never a longer full name. A plain "First Last" person matches as
 *  typed; anyone else collapses to whichever alias is both matchable and
 *  (so far as we can tell from the candidates on screen) unambiguous: their
 *  first name alone, or failing that their email's local part. */
function mentionAlias(person: MentionCandidate, pool: MentionCandidate[]): string {
  const parts = person.name.trim().split(/\s+/).filter(Boolean)
  if (parts.length === 2 && /^[A-Z][A-Za-z'-]*$/.test(parts[1])) {
    return `${parts[0]} ${parts[1]}`
  }
  const first = parts[0] || person.email.split('@')[0] || person.name
  if (parts.length <= 1) return first
  const firstLower = first.toLowerCase()
  const uniqueFirst =
    pool.filter(p => (p.name.trim().split(/\s+/)[0] || '').toLowerCase() === firstLower).length <= 1
  return uniqueFirst ? first : person.email.split('@')[0] || first
}

const IMAGE_TYPE_RE = /^image\//i

// Platform detection for the send-shortcut hint. Touch-first devices get no
// hint (there's no hardware shortcut to teach); Windows/Linux read Ctrl.
const IS_MAC = /Mac|iPhone|iPad|iPod/i.test(
  typeof navigator !== 'undefined' ? navigator.platform || navigator.userAgent : '',
)
const IS_TOUCH =
  typeof window !== 'undefined' && window.matchMedia('(pointer: coarse)').matches

export function Composer({
  placeholder = `Message ${assistantName()}…`,
  onSend,
  disabled = false,
  hint,
  persistKey,
  taskNumber,
}: {
  placeholder?: string
  /** Called with the trimmed message text (and any attached files) on submit.
   *  The mock leaves this undefined (visual-only); the live app wires it to
   *  POST a message. */
  /** Resolves with the created message's row id when the caller tracks it
   *  (the call transport does); callers that don't can ignore it. */
  onSend?: (text: string, files?: File[]) => void | Promise<void | number | undefined>
  disabled?: boolean
  /** Optional override for the helper line under the composer. */
  hint?: React.ReactNode
  /** When set, unsent text survives nav/refresh: it's restored on mount and
   *  kept in localStorage under this key until the message is sent (the owner
   *  — half-typed replies kept dying to task switches). */
  persistKey?: string
  /** When set, typing "@" searches this task's participants first (then the
   *  org directory) for inline @mention autocomplete. Omit on surfaces with
   *  no task (the mock scenes) — the composer still works, just without the
   *  dropdown. */
  taskNumber?: number | string
}) {
  const [value, setValue] = useState(() => {
    if (!persistKey) return ''
    try {
      return localStorage.getItem(`echo-compose:${persistKey}`) ?? ''
    } catch {
      return ''
    }
  })
  // `valueRef` is the text as of the LAST WRITE, not the last render: live
  // finals land between renders, and Send-while-recording reads the composer
  // the instant the take is flushed (before React has re-rendered).
  const valueRef = useRef(value)
  const setText = (next: string | ((prev: string) => string)) => {
    const v = typeof next === 'function' ? next(valueRef.current) : next
    valueRef.current = v
    setValue(v)
  }
  // The recorder's live guess, shown lighter after the text (never in `value`).
  const [interim, setInterim] = useState('')

  // HANDS-FREE: its buffer IS the composer text while the mode is on.
  // The input shows the buffer with the live words streaming
  // after it, and typing edits the buffer. Text already here when the mode
  // starts moves INTO the buffer; unsent words come back out when it ends.
  const hf = useHandsFree()
  const hfActive = !!hf?.active
  const shown = hfActive ? hf!.buffer : value
  const ghost = hfActive ? hf!.interim : interim
  // The dead zone between "words were said" and "words are on screen" gets a
  // spinner in the box, never a blank (lib/processingHint).
  const voiceHint = processingHint({
    active: hfActive,
    hearing: !!hf?.hearing,
    pending: hf?.pending ?? 0,
    interim: ghost,
  })
  const hintLabel = processingLabel(voiceHint) +
    (voiceHint === 'hearing' && hf?.liveDegraded ? ' words appear when you pause' : '')
  // Pending spoken-"Send." timer (see SEND_HOLD_MS below).
  const sendHoldRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  // Mic-mode auto-send (lib/dictationAutoSend): a ring around Send counting
  // down after a dictation ends. Declared up here because typing cancels it.
  const [dictCountdown, setDictCountdown] = useState<Countdown | null>(null)
  const dictTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const cancelDictAutoSend = () => {
    if (dictTimerRef.current) clearTimeout(dictTimerRef.current)
    dictTimerRef.current = null
    setDictCountdown(null)
  }
  // KEEP LISTENING AFTER AUTO-SEND (setting dictation_keep_listening,
  // only with dictation_auto_send on): once an auto-send fires, the mic starts
  // a new take in this thread. Listening only — nothing here ever speaks.
  // `loopRef` is the loop being live; every stop path calls endLoop().
  const loopRef = useRef(false)
  const [looping, setLooping] = useState(false)
  // The take is being ended BY the auto-send firing (not by Stop/a tap).
  const autoFiringRef = useRef(false)
  // A re-arm is owed once the mic has gone idle (see the effect below).
  const rearmWantedRef = useRef(false)
  const [rearmTick, setRearmTick] = useState(0)
  // A stop path is flushing the take: keep the words, never auto-send them.
  const suppressArmRef = useRef(false)
  const endLoop = () => {
    rearmWantedRef.current = false
    if (!loopRef.current) return
    loopRef.current = false
    setLooping(false)
  }
  const setShown = (next: string) => {
    // Typing over a pending spoken "Send." means they're editing, not sending.
    if (sendHoldRef.current) clearTimeout(sendHoldRef.current)
    sendHoldRef.current = null
    // ...and the same for a mic-mode auto-send countdown, and the
    // keep-listening loop: typing means they've taken over.
    cancelDictAutoSend()
    endLoop()
    if (hfActive) hf!.editBuffer(next)
    else setText(next)
  }
  const wasHfActiveRef = useRef(false)
  useEffect(() => {
    if (hfActive && !wasHfActiveRef.current && valueRef.current.trim()) {
      hf!.editBuffer(valueRef.current.trim())
      setText('')
    }
    wasHfActiveRef.current = hfActive
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hfActive])
  const handoffSeqRef = useRef(hf?.handoff?.seq ?? 0)
  useEffect(() => {
    const h = hf?.handoff
    if (!h || h.seq === handoffSeqRef.current) return
    handoffSeqRef.current = h.seq
    setText(prev => joinText(prev, h.text))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hf?.handoff?.seq])

  // Write-through (and clean up when emptied) so a refresh at any moment
  // finds the latest keystrokes — and the latest heard words: a page killed
  // mid-sentence comes back with what was already transcribed.
  const persisted = joinText(shown, ghost)
  useEffect(() => {
    if (!persistKey) return
    try {
      const k = `echo-compose:${persistKey}`
      if (persisted) localStorage.setItem(k, persisted)
      else localStorage.removeItem(k)
    } catch {
      /* private mode */
    }
  }, [persisted, persistKey])
  const [files, setFiles] = useState<File[]>([])
  // Staged files that could not be read (an empty or purged phone photo),
  // with the reason shown on their tile. Send is held until each is removed
  // or picked again, so nothing is dropped without the person seeing it.
  const [fileErrors, setFileErrors] = useState<Map<File, string>>(() => new Map())
  const fileErrorsRef = useRef(fileErrors)
  fileErrorsRef.current = fileErrors
  // Picks still being copied into memory; Send waits for them.
  const [readingFiles, setReadingFiles] = useState(0)
  const badFileCount = files.filter(f => fileErrors.has(f)).length
  const clearFileErrors = () => setFileErrors(new Map())
  // Staged attachments survive refresh too (text already does): restore from
  // IndexedDB on mount, write-through on change, clear on send.
  const restoredFilesRef = useRef(false)
  useEffect(() => {
    if (!persistKey || restoredFilesRef.current) return
    // Mark restored only once the load has RESOLVED: flipping it first let
    // the write-through effect below save [] (a delete) before the read ran,
    // and files picked meanwhile used to win outright over the restored ones.
    let cancelled = false
    loadStagedFiles(persistKey)
      .then(fs => {
        if (cancelled) return
        if (fs.length)
          setFiles(prev => {
            const seen = new Set(prev.map(fileKey))
            return [...fs.filter(f => !seen.has(fileKey(f))), ...prev]
          })
      })
      .catch(() => {})
      .finally(() => {
        if (!cancelled) restoredFilesRef.current = true
      })
    return () => {
      cancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [persistKey])
  useEffect(() => {
    if (!persistKey || !restoredFilesRef.current) return
    void saveStagedFiles(persistKey, files.filter(f => !fileErrors.has(f)))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [files, persistKey])
  const [dragActive, setDragActive] = useState(false)
  // The staged attachment currently open in the pre-send preview lightbox
  // (null = closed). Lets you verify an upload before it's committed.
  const [preview, setPreview] = useState<{ url: string; name: string; isImage: boolean } | null>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const taRef = useRef<HTMLTextAreaElement>(null)

  // @mention autocomplete. `mention` is the in-progress "@word" at the
  // caret (null when not actively typing one); `participants` are this
  // task's people (ranked first); `orgResults` is the debounced org-wide
  // directory search, same endpoint ContactPillInput uses for email To/Cc.
  const [participants, setParticipants] = useState<MentionCandidate[]>([])
  const [taskOwner, setTaskOwner] = useState<string | null>(null)
  const [meEmail, setMeEmail] = useState<string | null>(null)
  useEffect(() => {
    getMe()
      .then(m => setMeEmail((m?.email || '').toLowerCase() || null))
      .catch(() => {})
  }, [])
  useEffect(() => {
    if (taskNumber == null) {
      setParticipants([])
      setTaskOwner(null)
      setShareOffers([])
      return
    }
    // Re-read on every participants change, not just once per task: people
    // added from the header row (or a share card, or another device) were
    // otherwise still "not on this thread" here, so the composer kept
    // offering to share with someone already shared.
    const ctrl = new AbortController()
    const load = () => getParticipants(taskNumber, ctrl.signal)
      .then(r => {
        setTaskOwner((r.owner || '').toLowerCase() || null)
        const emails = [r.owner, ...(r.participants ?? []).map(p => p.email)].filter(
          (e): e is string => !!e,
        )
        const seen = new Set<string>()
        const list: MentionCandidate[] = []
        for (const email of emails) {
          const key = email.toLowerCase()
          if (seen.has(key)) continue
          seen.add(key)
          list.push({ name: labelFromEmail(email), email })
        }
        setParticipants(list)
        // Anyone who is on the thread now no longer needs an offer.
        setShareOffers(prev => prev.filter(p => !seen.has(p.email.toLowerCase())))
      })
      .catch(() => {})
    load()
    const onChanged = (e: Event) => {
      const n = (e as CustomEvent<{ taskNumber?: string }>).detail?.taskNumber
      if (n == null || n === String(taskNumber)) load()
    }
    window.addEventListener(PARTICIPANTS_CHANGED_EVENT, onChanged)
    setShareOffers([])
    return () => {
      ctrl.abort()
      window.removeEventListener(PARTICIPANTS_CHANGED_EVENT, onChanged)
    }
  }, [taskNumber])

  // Mentioning someone who isn't on this thread yet notifies them into a
  // dead end (they can't open a thread they aren't shared on).
  // Only the owner can actually fix that (the share
  // endpoint is owner-gated), so the offer only ever appears for them; a
  // participant mentioning an outsider still sends the mention, it just
  // doesn't get an inline share offer here.
  const [shareOffers, setShareOffers] = useState<MentionCandidate[]>([])
  const [shareBusy, setShareBusy] = useState<string | null>(null)
  const offerShare = (person: MentionCandidate) => {
    if (taskNumber == null || !meEmail || !taskOwner || taskOwner !== meEmail) return
    const key = person.email.toLowerCase()
    if (participants.some(p => p.email.toLowerCase() === key)) return
    // The local list can lag the server; confirm before nagging.
    getParticipants(taskNumber)
      .then(r => {
        const onThread = [r.owner, ...(r.participants ?? []).map(p => p.email)]
          .some(e => (e || '').toLowerCase() === key)
        if (onThread) return
        setShareOffers(prev =>
          prev.some(p => p.email.toLowerCase() === key) ? prev : [...prev, person],
        )
      })
      .catch(() => {})
  }
  const dismissShareOffer = (email: string) => {
    setShareOffers(prev => prev.filter(p => p.email.toLowerCase() !== email.toLowerCase()))
  }
  const acceptShareOffer = (person: MentionCandidate) => {
    if (taskNumber == null) return
    setShareBusy(person.email)
    addParticipant(taskNumber, person.email)
      .then(() => {
        setParticipants(prev => [...prev, person])
        dismissShareOffer(person.email)
        announceParticipantsChanged(taskNumber)
      })
      .catch(() => {})
      .finally(() => setShareBusy(null))
  }

  const [mention, setMention] = useState<{ query: string; start: number; end: number } | null>(null)
  const [mentionActive, setMentionActive] = useState(0)
  const [orgResults, setOrgResults] = useState<Contact[]>([])
  const mentionDebounceRef = useRef<number | undefined>(undefined)
  const mentionAbortRef = useRef<AbortController | null>(null)

  const syncMention = (text: string, pos: number) => setMention(computeCaretWord(text, pos))

  useEffect(() => {
    if (!mention || mention.query.trim() === '') {
      setOrgResults([])
      return
    }
    if (mentionDebounceRef.current) window.clearTimeout(mentionDebounceRef.current)
    mentionDebounceRef.current = window.setTimeout(() => {
      mentionAbortRef.current?.abort()
      const ctrl = new AbortController()
      mentionAbortRef.current = ctrl
      searchContacts(mention.query, ctrl.signal)
        .then(r => setOrgResults(r.contacts ?? []))
        .catch(() => {})
    }, 200)
    return () => {
      if (mentionDebounceRef.current) window.clearTimeout(mentionDebounceRef.current)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mention?.query])

  useEffect(() => {
    setMentionActive(0)
  }, [mention?.start, mention?.query])

  const mentionCandidates = useMemo<MentionCandidate[]>(() => {
    if (!mention) return []
    const q = mention.query.toLowerCase()
    const local = participants.filter(
      p => p.name.toLowerCase().includes(q) || p.email.toLowerCase().includes(q),
    )
    const seen = new Set(local.map(p => p.email.toLowerCase()))
    const org = orgResults.filter(c => !seen.has(c.email.toLowerCase()))
    return [...local, ...org].slice(0, 6)
  }, [mention, participants, orgResults])

  // Mic state lift: Send stays ENABLED while recording — tapping it stops the
  // recording, waits for the transcript, and sends, all in one action.
  // `flushing` shows the spinner during that beat.
  const micRef = useRef<MicHandle>(null)
  const [micActive, setMicActive] = useState(false)
  const [flushing, setFlushing] = useState(false)

  // "Ask Neo to draft it" (and friends) prefill the composer from anywhere
  // in the thread via a window event; existing text is never clobbered.
  useEffect(() => {
    const onInsert = (e: Event) => {
      const text = (e as CustomEvent<{ text?: string }>).detail?.text
      if (!text) return
      if (hfActive) {
        if (!hf!.buffer.trim()) hf!.editBuffer(text)
      } else {
        setText(prev => (prev.trim() ? prev : text))
      }
      taRef.current?.focus()
    }
    window.addEventListener('echo-compose-insert', onInsert)
    return () => window.removeEventListener('echo-compose-insert', onInsert)
  }, [hfActive, hf])

  // Escape closes the preview lightbox.
  useEffect(() => {
    if (!preview) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setPreview(null)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [preview])

  // Grow the textarea with its content (up to a cap); the CSS min-height keeps
  // it comfortably tall when empty so the placeholder never clips on narrow
  // screens. Reset to auto so it can also shrink back down.
  const ghostRef = useRef<HTMLDivElement>(null)
  // The live guess is drawn by an overlay, not the textarea: grow for it too,
  // and let the textarea scroll as far as the overlay does (lib/composerScroll).
  const autosize = (follow = false) => {
    const el = taRef.current
    if (!el) return
    fitComposer(el, ghostRef.current, { follow })
  }
  // Wrapped text on a phone-width composer gets a full-width row of its own,
  // controls underneath (lib/composerScroll shouldStack).
  const rowRef = useRef<HTMLDivElement>(null)
  const [stacked, setStacked] = useState(false)
  // Streamed text changes the height without an onChange: keep up, and keep
  // the newest words in view.
  useEffect(() => {
    const el = taRef.current
    autosize(!!el && (!!ghost || !!voiceHint || document.activeElement !== el))
    if (el) {
      const cs = getComputedStyle(el)
      const fs = parseFloat(cs.fontSize) || 15
      setStacked(prev => shouldStack(prev, {
        hasText: shown.trim() !== '',
        rowW: rowRef.current?.getBoundingClientRect().width ?? 0,
        naturalH: el.scrollHeight,
        padY: (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0),
        lineH: parseFloat(cs.lineHeight) || fs * 1.625,
      }))
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [shown, ghost, voiceHint, stacked])
  const stack = stacked && !micActive

  function pickMention(person: MentionCandidate) {
    if (!mention) return
    const alias = mentionAlias(person, mentionCandidates)
    const before = shown.slice(0, mention.start)
    const after = shown.slice(mention.end)
    const inserted = `@${alias} `
    const next = `${before}${inserted}${after}`
    setShown(next)
    setMention(null)
    setOrgResults([])
    offerShare(person)
    const caret = before.length + inserted.length
    requestAnimationFrame(() => {
      taRef.current?.focus()
      taRef.current?.setSelectionRange(caret, caret)
      autosize()
    })
  }

  // A message can be sent with only attachments (no text), so the send button
  // is enabled when there's text OR at least one file.
  const empty =
    (shown.trim() === '' && files.length === 0 && !micActive) ||
    disabled ||
    flushing ||
    readingFiles > 0 ||
    badFileCount > 0
  // Hands-free's silence countdown is running: the ring around Send is filling.
  const countdown = useAutoSendCountdown()
  // Mic mode's own countdown runs only outside hands-free (it is never armed
  // while hands-free is on), so the two never draw at once.
  const autoSending = (hfActive && !!countdown) || (!hfActive && !!dictCountdown)
  const dictAutoSend = useDictationAutoSend()

  // DICTATION "Send.": a take that ends on a standalone
  // send sentence sends, without the word. Live, it waits SEND_HOLD_MS of
  // quiet first — any new words cancel it, so a pause after "Send." mid-
  // thought doesn't fire. Tapping Stop after saying it sends straight away.
  const SEND_HOLD_MS = 1200
  const submittingRef = useRef(false)
  const cancelSendHold = () => {
    if (sendHoldRef.current) clearTimeout(sendHoldRef.current)
    sendHoldRef.current = null
  }
  const voiceSendRef = useRef<() => void>(() => {})
  const armSendHold = () => {
    cancelSendHold()
    if (hfActive || splitTrailingSend(valueRef.current) === null) return
    sendHoldRef.current = setTimeout(() => {
      sendHoldRef.current = null
      voiceSendRef.current()
    }, SEND_HOLD_MS)
  }
  const onTakeEnd = () => {
    // Any take that ends other than by the auto-send firing — Stop, Send,
    // hands-free taking the mic, the OS killing it — is the end of the loop.
    // (A countdown that Stop arms below still sends; it just won't re-arm.)
    if (!autoFiringRef.current) endLoop()
    cancelSendHold()
    if (suppressArmRef.current) return
    // A take flushed by submit() is already being sent.
    if (submittingRef.current || hfActive) return
    if (splitTrailingSend(valueRef.current) !== null) {
      voiceSendRef.current()
      return
    }
    // AUTO-SEND IN MIC MODE (setting, default off): the take is over and its
    // words are in the box — count down on the Send ring, then send. Any
    // keystroke or tap in the composer cancels (see cancelDictAutoSend).
    if (shouldArmDictationAutoSend({
      setting: dictAutoSend,
      handsFree: hfActive,
      submitting: submittingRef.current,
      text: valueRef.current,
    })) {
      cancelDictAutoSend()
      setDictCountdown({ startedAt: performance.now(), durationMs: DICTATION_AUTO_SEND_MS })
      dictTimerRef.current = setTimeout(() => {
        dictTimerRef.current = null
        setDictCountdown(null)
        dictSendRef.current()
      }, DICTATION_AUTO_SEND_MS)
    }
  }
  const dictSendRef = useRef<() => void>(() => {})
  // AUTO-SEND ON A PAUSE, while the mic is still open (Avery: "I
  // stop talking and three seconds later nothing's happening"). The first
  // version only armed when the take ENDED, i.e. after tapping Stop, so going
  // quiet with the mic open never sent. Now every new word (a changed live
  // guess or a final) restarts the 3s ring; silence lets it fill, and the
  // send is the same as tapping Send mid-recording: stop, flush the last
  // words, send. New words cancel and restart it; typing or a tap cancels.
  const dictAutoSendRef = useRef(false)
  dictAutoSendRef.current = dictAutoSend
  const lastInterimRef = useRef('')
  const armDictPause = () => {
    if (!dictAutoSendRef.current || hfActive || submittingRef.current || suppressArmRef.current) return
    if (!joinText(valueRef.current, lastInterimRef.current).trim()) return
    cancelDictAutoSend()
    setDictCountdown({ startedAt: performance.now(), durationMs: DICTATION_AUTO_SEND_MS })
    dictTimerRef.current = setTimeout(() => {
      dictTimerRef.current = null
      setDictCountdown(null)
      dictSendRef.current()
    }, DICTATION_AUTO_SEND_MS)
  }
  useEffect(() => () => {
    // Leaving the thread: the re-arm lives in an effect, so it can't outlive
    // the composer; MicButton's own unmount tears the recorder down and
    // releases the mic claim.
    loopRef.current = false
    cancelSendHold()
    if (dictTimerRef.current) clearTimeout(dictTimerRef.current)
  }, [])
  // Hands-free starting (or the setting going off) mid-countdown cancels it.
  useEffect(() => {
    if (hfActive || !dictAutoSend) cancelDictAutoSend()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hfActive, dictAutoSend])

  const submit = async (opts?: { spokenSend?: boolean; chime?: boolean }) => {
    if (disabled || flushing || submittingRef.current) return
    cancelSendHold()
    cancelDictAutoSend()
    // Never send while a pick is still being read, or with a photo that could
    // not be read: that is how photos used to disappear without a word. The
    // status line under the tiles says why (a spoken "Send." lands here too).
    if (readingFiles > 0 || badFileCount > 0) return
    if (hfActive) {
      // Hands-free owns the send so its floor/latency bookkeeping holds.
      // Attachments still ride the ordinary path.
      if (files.length === 0) {
        hf!.sendNow()
        return
      }
      const text = hf!.buffer.trim()
      onSend?.(text, files)
      hf!.editBuffer('')
      setFiles([])
      clearFileErrors()
      if (persistKey) void clearStagedFiles(persistKey)
      return
    }
    // Send during recording = stop + wait for the last words + send, one tap.
    if (micRef.current?.isActive()) {
      setFlushing(true)
      submittingRef.current = true
      try {
        await micRef.current.flush()
      } finally {
        submittingRef.current = false
        setFlushing(false)
      }
    }
    let text = valueRef.current.trim()
    if (opts?.spokenSend) {
      // Re-check AFTER the flush: the final clip transcript may have replaced
      // the live words, and the command must never ride along in the message.
      const body = splitTrailingSend(text)
      if (body !== null) text = body
      if (text === '' && files.length === 0) {
        setText('')
        setInterim('')
        return
      }
    }
    if (text === '' && files.length === 0) return
    onSend?.(text, files.length ? files : undefined)
    // A hands-off send (the auto-send countdown, a spoken "Send.") gets the
    // same "sent" chime hands-free plays; a tapped Send doesn't need one.
    if (opts?.chime) void playSentChime()
    setText('')
    setInterim('')
    setFiles([])
    clearFileErrors()
    if (persistKey) void clearStagedFiles(persistKey)
    // Collapse back to the resting height after sending.
    requestAnimationFrame(() => {
      if (taRef.current) taRef.current.style.height = 'auto'
    })
  }
  voiceSendRef.current = () => void submit({ spokenSend: true, chime: true })
  dictSendRef.current = () => {
    autoFiringRef.current = true
    void submit({ chime: true }).finally(() => {
      autoFiringRef.current = false
      // The effect below decides whether the loop is still live.
      rearmWantedRef.current = true
      setRearmTick(n => n + 1)
    })
  }

  // Keep-listening: does the loop apply right now (both settings, no
  // hands-free)? The stored keep-listening value is ignored while auto-send
  // is off.
  const keepListeningSetting = useDictationKeepListening()
  const keepOn = keepListeningApplies({ autoSend: dictAutoSend, keepListening: keepListeningSetting, handsFree: hfActive })
  const keepOnRef = useRef(false)
  keepOnRef.current = keepOn
  // A setting going off, or hands-free starting (it wins the mic), ends it.
  useEffect(() => {
    if (!keepOn) endLoop()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [keepOn])
  // Re-arm once the sent take's mic has gone idle. In an effect (a later
  // commit than MicButton's own), so the new take's mic claim is never
  // cleared by the old take's release.
  useEffect(() => {
    if (!rearmWantedRef.current || micActive) return
    rearmWantedRef.current = false
    const m = micRef.current
    // Anything that ended the loop while the send was in flight (Stop, a
    // tap, a setting going off, the page hiding) wins.
    if (!loopRef.current || !m) {
      endLoop()
      return
    }
    // A mic that can't be opened (or hands-free holding it) ends the loop:
    // MicButton shows its normal error and nothing retries.
    void m.start().then(ok => { if (!ok) endLoop() }, () => endLoop())
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rearmTick, micActive])
  // Stop the loop AND the take, keeping its words in the box unsent.
  const stopLoopAndMic = () => {
    if (!loopRef.current) return
    endLoop()
    cancelDictAutoSend()
    const m = micRef.current
    if (!m?.isActive()) return
    suppressArmRef.current = true
    void m.flush().finally(() => {
      suppressArmRef.current = false
    })
  }
  const stopLoopAndMicRef = useRef(stopLoopAndMic)
  stopLoopAndMicRef.current = stopLoopAndMic
  // The page going to the background ends it (and releases the mic).
  useEffect(() => {
    const onVis = () => {
      if (document.visibilityState === 'hidden') stopLoopAndMicRef.current()
    }
    document.addEventListener('visibilitychange', onVis)
    return () => document.removeEventListener('visibilitychange', onVis)
  }, [])
  // Switching threads (the composer is reused across tasks) ends it too.
  const loopKeyRef = useRef(persistKey)
  useEffect(() => {
    if (loopKeyRef.current !== persistKey) stopLoopAndMicRef.current()
    loopKeyRef.current = persistKey
  }, [persistKey])

  const addFiles = (incoming: FileList | File[] | null) => {
    if (!incoming) return
    // Copy the list NOW: the input's FileList is reset right after this call.
    const list = Array.from(incoming)
    if (list.length === 0) return
    setReadingFiles(n => n + list.length)
    // Read every pick into memory straight away (see lib/pickedFiles.ts):
    // a phone photo's temp copy can be gone by the time Send is tapped.
    void snapshotPickedFiles(list)
      .then(picked => {
        // Functional updates throughout: several picks can be in flight.
        let replaced: File[] = []
        setFiles(prev => {
          const r = mergePicked(prev, picked, f => fileErrorsRef.current.has(f))
          replaced = r.replaced
          return r.files
        })
        setFileErrors(prev => {
          const next = new Map(prev)
          for (const f of replaced) next.delete(f)
          for (const p of picked) if (p.error) next.set(p.file, p.error)
          fileErrorsRef.current = next
          return next
        })
      })
      .finally(() => setReadingFiles(n => Math.max(0, n - list.length)))
  }

  const removeFile = (idx: number) => {
    setFiles(prev => {
      const gone = prev[idx]
      if (gone && fileErrors.has(gone))
        setFileErrors(m => {
          const next = new Map(m)
          next.delete(gone)
          return next
        })
      return prev.filter((_, i) => i !== idx)
    })
  }

  // Preview URLs for image attachments, keyed 1:1 to `files`. These are `data:`
  // URLs (FileReader), NOT `blob:` — the production CSP is `img-src 'self'
  // data:` (no `blob:`), so blob object-URLs render as blank tiles in prod
  // even though they work in dev. data: URIs are allowed and need no manual
  // revocation. Non-images map to null (rendered as a file icon).
  const [previews, setPreviews] = useState<(string | null)[]>([])
  useEffect(() => {
    let cancelled = false
    Promise.all(
      files.map(
        f =>
          new Promise<string | null>(resolve => {
            if (!IMAGE_TYPE_RE.test(f.type)) return resolve(null)
            const reader = new FileReader()
            reader.onload = () =>
              resolve(typeof reader.result === 'string' ? reader.result : null)
            reader.onerror = () => resolve(null)
            reader.readAsDataURL(f)
          }),
      ),
    ).then(urls => {
      if (!cancelled) setPreviews(urls)
    })
    return () => {
      cancelled = true
    }
  }, [files])

  return (
    <form
      // data-reload-unsafe: a live hands-free session is work in progress.
      // UpdateToast's silent self-reload on return ended hands-free
      // mid-conversation after a promotion; with this it
      // shows the update toast instead. (Moved here from the old bar.)
      data-reload-unsafe={hfActive ? '' : undefined}
      data-handsfree={hfActive ? 'on' : undefined}
      className="glass-bar sticky bottom-0 z-20 border-t border-line px-4 pb-[max(var(--app-sab,env(safe-area-inset-bottom)),0.75rem)] pt-3 sm:px-8"
      onSubmit={e => {
        e.preventDefault()
        submit()
      }}
      onPointerDownCapture={e => {
        // A tap anywhere in the composer ends the keep-listening loop (the
        // take in progress carries on as a normal dictation).
        endLoop()
        // A tap anywhere in the composer cancels a mic-mode auto-send — except
        // Send itself, which sends now.
        if (!dictTimerRef.current) return
        const t = e.target as Element | null
        if (t?.closest?.('[data-testid="composer-send"]')) return
        cancelDictAutoSend()
      }}
      onDragOver={e => {
        if (disabled) return
        e.preventDefault()
        e.stopPropagation()
        if (!dragActive) setDragActive(true)
      }}
      onDragLeave={e => {
        // Only clear when the pointer actually leaves the form (not when moving
        // over a child element), so the drop-active state doesn't flicker.
        if (e.currentTarget.contains(e.relatedTarget as Node | null)) return
        setDragActive(false)
      }}
      onDrop={e => {
        if (disabled) return
        e.preventDefault()
        e.stopPropagation()
        setDragActive(false)
        addFiles(e.dataTransfer?.files ?? null)
      }}
    >
      {/* Hidden native picker, triggered by the paperclip button. */}
      <input
        ref={fileInputRef}
        type="file"
        multiple
        className="hidden"
        onChange={e => {
          addFiles(e.target.files)
          // Reset so selecting the same file again re-fires onChange.
          e.target.value = ''
        }}
      />

      {/* Staged-attachment tiles, shown above the input. Image files render a
          thumbnail the moment they're picked (blob URL, synchronous); clicking
          any tile opens the pre-send preview lightbox so you can verify the
          upload before submitting. The corner ✕ removes it. */}
      {files.length > 0 && (
        <div className="mx-auto mb-2 flex max-w-[50rem] flex-wrap gap-2.5 px-1">
          {files.map((f, i) => {
            const url = previews[i]
            const isImg = !!url
            return (
              <div key={`${fileKey(f)}:${i}`} className="relative" data-testid="composer-file-tile">
                <button
                  type="button"
                  onClick={() => setPreview({ url: url ?? '', name: f.name, isImage: isImg })}
                  title={fileErrors.has(f) ? `${f.name}: ${fileErrors.get(f)}` : `Preview ${f.name}`}
                  data-file-error={fileErrors.has(f) ? 'true' : undefined}
                  className={clsx(fileErrors.has(f) && 'ring-2 ring-red', 'block h-20 w-20 overflow-hidden rounded-card border border-line bg-paper shadow-soft transition-shadow hover:shadow-lift focus:outline-none focus-visible:ring-2 focus-visible:ring-sage')}
                >
                  {isImg ? (
                    <img src={url as string} alt={f.name} className="h-full w-full object-cover" />
                  ) : (
                    <span className="flex h-full w-full flex-col items-center justify-center gap-1 px-1 text-ink-muted">
                      <FileIcon size={22} weight="duotone" />
                      <span className="w-full truncate text-center text-[10px] leading-tight">
                        {f.name}
                      </span>
                    </span>
                  )}
                </button>
                {fileErrors.has(f) ? (
                  <span className="pointer-events-none absolute inset-x-0 bottom-0 truncate rounded-b-card bg-red px-1 py-0.5 text-center text-[10px] text-on-red">
                    Can't read
                  </span>
                ) : (
                  isImg && (
                    <span className="pointer-events-none absolute inset-x-0 bottom-0 truncate rounded-b-card bg-ink/55 px-1 py-0.5 text-center text-[10px] text-paper">
                      {f.name}
                    </span>
                  )
                )}
                <button
                  type="button"
                  aria-label={`Remove ${f.name}`}
                  onClick={() => removeFile(i)}
                  className="absolute -right-1.5 -top-1.5 rounded-full border border-line bg-paper p-0.5 text-ink-muted shadow-soft hover:bg-bubble hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sage"
                >
                  <X size={12} weight="bold" />
                </button>
              </div>
            )
          })}
        </div>
      )}
      {(badFileCount > 0 || readingFiles > 0) && (
        <p
          role="status"
          data-testid="composer-file-status"
          className={clsx(
            'mx-auto mb-2 max-w-[50rem] px-1 text-xs',
            badFileCount > 0 ? 'text-red-deep' : 'text-ink-muted',
          )}
        >
          {badFileCount > 0
            ? `${badFileCount === 1 ? '1 file' : `${badFileCount} files`} couldn't be read from this device (${files
                .filter(f => fileErrors.has(f))
                .map(f => f.name)
                .join(', ')}). Remove ${badFileCount === 1 ? 'it' : 'them'} or pick ${badFileCount === 1 ? 'it' : 'them'} again to send.`
            : `Preparing ${readingFiles === 1 ? '1 file' : `${readingFiles} files`}...`}
        </p>
      )}

      {shareOffers.length > 0 && (
        <div className="mx-auto mb-2 flex max-w-[50rem] flex-wrap gap-1.5 px-1">
          {shareOffers.map(person => (
            <span
              key={person.email}
              className="inline-flex items-center gap-1.5 rounded-pill bg-sand-soft px-2.5 py-1 text-2xs text-ink-soft"
            >
              {person.name} isn&apos;t on this thread yet —
              <button
                type="button"
                disabled={shareBusy === person.email}
                onClick={() => acceptShareOffer(person)}
                className="font-semibold text-echo-deep underline decoration-echo/40 underline-offset-2 hover:decoration-echo-deep disabled:opacity-50"
              >
                share it with them
              </button>
              <button
                type="button"
                aria-label={`Not now, ${person.name}`}
                onClick={() => dismissShareOffer(person.email)}
                className="rounded-pill p-0.5 text-ink-muted hover:text-ink"
              >
                <X size={10} weight="bold" />
              </button>
            </span>
          ))}
        </div>
      )}

      <div
        ref={rowRef}
        data-composer-row=""
        data-stacked={stack ? '1' : undefined}
        className={clsx(
          'relative mx-auto flex max-w-[50rem] items-end gap-2 rounded-card border bg-paper px-3 py-2',
          (micActive || stack) && 'flex-wrap',
          'shadow-soft transition-shadow duration-[var(--duration-base)] ease-humanist',
          'focus-within:border-sage focus-within:shadow-lift',
          dragActive ? 'border-sage border-dashed bg-sage-soft/40' : hfActive ? 'border-sage/60' : 'border-line',
        )}
      >
        {mention && mentionCandidates.length > 0 && (
          <div
            role="listbox"
            aria-label="Mention someone"
            className={clsx(
              'absolute bottom-full left-3 z-50 mb-2 min-w-[16rem] max-w-[22rem]',
              'rounded-card border border-line bg-paper p-1 shadow-lift',
              'origin-bottom-left animate-[pillOpen_var(--duration-base)_var(--ease-humanist)]',
            )}
          >
            {mentionCandidates.map((c, i) => {
              const person = personFromName(c.name, { email: c.email, id: `mention_${c.email}` })
              return (
                <button
                  type="button"
                  key={c.email}
                  // onMouseDown fires before the textarea's blur/selection change.
                  onMouseDown={e => {
                    e.preventDefault()
                    pickMention(c)
                  }}
                  onMouseEnter={() => setMentionActive(i)}
                  role="option"
                  aria-selected={i === mentionActive}
                  className={clsx(
                    'flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left text-sm',
                    'hover:bg-bubble focus:bg-bubble focus:outline-none',
                    i === mentionActive && 'bg-bubble',
                  )}
                >
                  <Avatar person={person} size="sm" />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-ink">{c.name}</span>
                    <span className="block truncate text-xs text-ink-muted">{c.email}</span>
                  </span>
                </button>
              )
            })}
          </div>
        )}
        <button
          type="button"
          aria-label="Attach a file"
          onClick={() => fileInputRef.current?.click()}
          disabled={disabled}
          className="rounded-pill p-1.5 text-ink-muted hover:bg-sage-soft hover:text-ink-soft focus:outline-none focus-visible:ring-2 focus-visible:ring-sage disabled:opacity-60"
        >
          <Paperclip size={18} weight="duotone" />
        </button>
        <label htmlFor="composer" className="sr-only">
          Message {assistantName()}
        </label>
        {/* The textarea and, behind it, a mirror that draws the live guess
            lighter right after the text (a textarea can't style part of its
            value). The mirror's own copy of the text is invisible; only the
            guess shows. Same box, font and wrapping, so the guess sits where
            the next word will land. */}
        <div className={clsx('relative min-w-0 flex-1', (micActive || stack) && 'order-first basis-full')}>
        <div
          ref={ghostRef}
          aria-hidden="true"
          data-testid="composer-live-ghost"
          className="pointer-events-none absolute inset-0 overflow-hidden whitespace-pre-wrap break-words px-1 py-1.5 text-[15px] leading-relaxed"
        >
          <span className="invisible">{shown}</span>
          {ghost && (
            <span className="text-ink-muted">{shown && !/\s$/.test(shown) ? ' ' : ''}{ghost}</span>
          )}
          {voiceHint && (
            <span data-testid="composer-processing" className="text-ink-muted">
              {shown && !/\s$/.test(shown) ? ' ' : ''}
              <CircleNotch size={13} weight="bold" className="mr-1 inline-block animate-spin align-[-2px]" />
              {hintLabel}
            </span>
          )}
        </div>
        <span className="sr-only" role="status" aria-live="polite">{voiceHint ? hintLabel : ''}</span>
        <textarea
          ref={taRef}
          id="composer"
          rows={1}
          value={shown}
          onScroll={e => {
            if (ghostRef.current) ghostRef.current.scrollTop = e.currentTarget.scrollTop
          }}
          onChange={e => {
            setShown(e.target.value)
            syncMention(e.target.value, e.target.selectionStart ?? e.target.value.length)
            autosize()
          }}
          onKeyDown={e => {
            if (mention && mentionCandidates.length > 0) {
              if (e.key === 'ArrowDown') {
                e.preventDefault()
                setMentionActive(a => (a + 1) % mentionCandidates.length)
                return
              }
              if (e.key === 'ArrowUp') {
                e.preventDefault()
                setMentionActive(a => (a - 1 + mentionCandidates.length) % mentionCandidates.length)
                return
              }
              if (e.key === 'Enter' || e.key === 'Tab') {
                e.preventDefault()
                pickMention(mentionCandidates[mentionActive])
                return
              }
              if (e.key === 'Escape') {
                e.preventDefault()
                setMention(null)
                return
              }
            }
            endLoop()
            if (dictTimerRef.current && !((e.metaKey || e.ctrlKey) && e.key === 'Enter')) cancelDictAutoSend()
            if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
              e.preventDefault()
              submit()
            }
          }}
          onKeyUp={e => {
            // Arrow/Home/End move the caret without an onChange firing — keep
            // the mention query in sync so the dropdown tracks the caret, not
            // just the text.
            if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) {
              syncMention(shown, e.currentTarget.selectionStart ?? shown.length)
            }
          }}
          onClick={e => syncMention(shown, e.currentTarget.selectionStart ?? shown.length)}
          onBlur={() => {
            window.setTimeout(() => setMention(null), 120)
          }}
          onPaste={e => {
            // Paste-to-attach: a pasted screenshot/file rides in clipboardData
            // .files. Attach it (and swallow the paste so an image blob doesn't
            // also drop stray text into the textarea). Plain-text pastes fall
            // through untouched.
            if (disabled) return
            const pasted = e.clipboardData?.files
            if (pasted && pasted.length > 0) {
              e.preventDefault()
              addFiles(pasted)
            }
          }}
          placeholder={ghost || voiceHint ? '' : dragActive ? 'Drop files to attach…' : hfActive ? 'Listening…' : placeholder}
          spellCheck
          autoComplete="off"
          disabled={disabled}
          // While recording, the textarea takes a full row of its own ABOVE
          // the tray (order-first/basis-full on the wrapper): sharing the row
          // squeezed it to a one-letter column ("R e"), and hiding
          // it — the old fix — hid the words streaming in live.
          data-composer-input=""
          className="relative block min-h-[2.75rem] max-h-44 w-full resize-none overflow-y-auto bg-transparent px-1 py-1.5 text-[15px] leading-relaxed text-ink placeholder:text-ink-muted focus:outline-none disabled:opacity-60"
        />
        </div>
        {/* Stacked: paperclip left, the rest pushed right on the row below. */}
        {stack && <span aria-hidden="true" className="flex-1" />}
        {hf && <HandsFreeToggle hf={hf} disabled={disabled} />}
        {/* The mic tap is the only gesture a later dictation send (the
            auto-send timer, a spoken "Send.") can borrow: unlock the "sent"
            chime's own audio path here (lib/sentChime). */}
        <span className="contents" onClickCapture={() => { if (sentChimeSetting()) primeSentChime({ element: false }) }}>
        <MicButton
          ref={micRef}
          onActiveChange={a => {
            setMicActive(a)
            // A new take is starting: the old countdown is moot.
            if (a) {
              cancelDictAutoSend()
              lastInterimRef.current = ''
              // A take starting with both settings on is (or continues) the
              // keep-listening loop.
              if (keepOnRef.current && !loopRef.current) {
                loopRef.current = true
                setLooping(true)
              }
            }
          }}
          disabled={disabled}
          keepListening={looping}
          onInterim={t => {
            setInterim(t)
            const changed = t.trim() !== lastInterimRef.current.trim()
            lastInterimRef.current = t
            // Still talking: a "Send." a moment ago was part of the thought.
            if (t.trim()) cancelSendHold()
            // New words restart the mic-mode pause countdown.
            if (t.trim() && changed) armDictPause()
          }}
          onFinal={t => {
            lastInterimRef.current = ''
            setText(prev => joinText(prev, t))
            armSendHold()
            if (t.trim()) armDictPause()
          }}
          onTakeEnd={onTakeEnd}
          onDiscardLive={live => {
            cancelSendHold()
            setText(prev => removeLiveSuffix(prev, live))
          }}
          onTranscript={(t, live) => {
            setText(prev => replaceLiveSuffix(prev, live ?? '', t))
            requestAnimationFrame(() => {
              taRef.current?.focus()
              autosize()
            })
          }}
        />
        </span>
        <span className="relative inline-flex shrink-0">
        <AutoSendRing
          enabled={hfActive || !!dictCountdown}
          countdown={hfActive ? undefined : dictCountdown}
        />
        <button
          type="submit"
          aria-label={flushing ? 'Transcribing and sending' : autoSending ? 'Send now (sending automatically)' : 'Send'}
          data-testid="composer-send"
          disabled={empty}
          className={clsx(
            'relative inline-flex h-9 w-9 items-center justify-center rounded-full text-sm font-medium',
            'transition-colors duration-[var(--duration-base)] ease-humanist',
            empty
              ? 'bg-line text-ink-muted cursor-not-allowed'
              : 'bg-sage text-paper hover:bg-sage-deep focus:outline-none focus-visible:ring-2 focus-visible:ring-sage-deep focus-visible:ring-offset-2 focus-visible:ring-offset-canvas',
          )}
        >
          {flushing ? <CircleNotch size={18} weight='bold' className='animate-spin' /> : <PaperPlaneTilt size={16} weight="fill" className="-translate-x-[1px]" />}
        </button>
        </span>
      </div>
      {/* Platform-aware send hint: ⌘ on Mac, Ctrl elsewhere — and no hint at
          all on touch devices, where there's no hardware shortcut to teach. */}
      {hfActive && hf?.recording && <RecordingNotice />}
      {hfActive ? (
        <p className="mx-auto mt-1.5 max-w-[50rem] truncate px-2 text-2xs" aria-live="polite">
          <HandsFreeStatus hf={hf!} />
        </p>
      ) : looping ? (
        <p className="mx-auto mt-1.5 max-w-[50rem] px-2 text-2xs text-sage-deep" aria-live="polite" data-testid="keep-listening-hint">
          Keeps listening after each send. Tap Stop to end.
        </p>
      ) : (hint || !IS_TOUCH) && (
        <p className="mx-auto mt-1.5 max-w-[50rem] px-2 text-2xs text-ink-muted">
          {hint ?? (
            <>
              Press <kbd className="font-mono text-[10px]">{IS_MAC ? '⌘' : 'Ctrl'}</kbd>+
              <kbd className="font-mono text-[10px]">Enter</kbd> to send.
            </>
          )}
        </p>
      )}

      {/* Pre-send preview lightbox: click any staged tile to inspect it full
          size before submitting. Backdrop-click / Escape / ✕ all close it. */}
      {preview && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={`Preview: ${preview.name}`}
          onClick={() => setPreview(null)}
          className="va-fixed fixed inset-0 z-50 flex items-center justify-center bg-ink/70 p-6 backdrop-blur-sm"
        >
          <div
            onClick={e => e.stopPropagation()}
            className="relative flex max-h-[85vh] max-w-[90vw] flex-col overflow-hidden rounded-card border border-line bg-paper shadow-lift"
          >
            <div className="flex items-center justify-between gap-3 border-b border-line px-4 py-2.5">
              <span className="truncate text-sm font-medium text-ink">{preview.name}</span>
              <button
                type="button"
                aria-label="Close preview"
                onClick={() => setPreview(null)}
                className="shrink-0 rounded-full p-1 text-ink-muted hover:bg-bubble hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sage"
              >
                <X size={18} weight="bold" />
              </button>
            </div>
            <div className="flex min-h-0 flex-1 items-center justify-center overflow-auto p-4">
              {preview.isImage ? (
                <img
                  src={preview.url}
                  alt={preview.name}
                  className="max-h-[70vh] max-w-full rounded-sm object-contain"
                />
              ) : (
                <div className="flex flex-col items-center gap-3 px-8 py-12 text-ink-soft">
                  <FileIcon size={48} weight="duotone" className="text-ink-muted" />
                  <span className="text-sm">No inline preview for this file type.</span>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </form>
  )
}
