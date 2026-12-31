/**
 * What a spoken utterance MEANS in hands-free mode.
 *
 * The whole point of the mode is that you never reach for Enter: you talk, and
 * the word "send" is the Enter key. That puts a lot of
 * weight on one regex, because the failure modes are opposite and both bad —
 * too eager and "send a teammate the deck" fires off a half-finished message; too
 * strict and you're stuck repeating yourself at a machine that won't send.
 *
 * So the rule is: a send word only counts at the very END of an utterance, and
 * everything before it is kept as content. "Tell a teammate I'll send the deck
 * tomorrow" keeps its "send" (not final). "Tell a teammate I'll send the deck
 * tomorrow, send it" sends.
 */

export type Utterance =
  | { kind: 'stop' }
  | { kind: 'clear' }
  /** Drop what's being read (or the next unread item) and move on. */
  | { kind: 'skip' }
  /** Read the last item again. */
  | { kind: 'repeat' }
  /** Read this thread's newest Neo message (whatever was or wasn't read). */
  | { kind: 'readLast' }
  /** Move the reading cursor to the next / previous paragraph of the reply. */
  | { kind: 'nextPara' }
  | { kind: 'prevPara' }
  /** Pick up reading at the cursor. With no cursor parked, the words are an
   *  ordinary message (so "continue" still means "keep working" to Neo). */
  | { kind: 'resume'; text: string }
  /** Park the cursor and hold the floor (no auto-resume). */
  | { kind: 'pause' }
  /** Add `text` to the buffer and send the whole buffer. */
  | { kind: 'send'; text: string }
  /** Add `text` to the buffer and keep listening. */
  | { kind: 'append'; text: string }

/** A send word, only at the tail. The optional lead-ins ("ok", "and", "then")
 *  are how people actually finish a sentence out loud. */
const SEND_TAIL =
  /(?:^|[\s,;])(?:(?:and\s+|then\s+|ok(?:ay)?,?\s+|alright,?\s+|now\s+)?(?:go ahead and send(?: it| that)?|send it now|send that|send this|send it|send now|send please|please send|send))\s*[.!?]*$/i

/** Whole-utterance controls (never mid-sentence — these end the session or
 *  throw work away, so they must be said on their own). */
// "end" family added (Avery): a spoken off-switch for the mode.
// Alone only: "the stop button ends recording" is content, not a command.
// Deliberately NOT "I'm done" / "that's all": people say those to finish a
// message, and ending the session there would drop the message instead.
const HF = 'hands[\\s-]?free(?: mode)?'
const STOP_CMD = new RegExp(
  `^(?:(?:ok(?:ay)?|alright),?\\s+)?(?:stop|stop listening|stop reading|stop ${HF}|exit ${HF}|${HF} off|cancel ${HF}|end|end it|end ${HF}|end (?:the )?session|turn off ${HF}|turn ${HF} off|turn it off|close|close it|close ${HF}|close voice(?: mode)?|exit voice(?: mode)?|stop voice(?: mode)?|voice(?: mode)? off|turn off voice(?: mode)?)\\s*[.!?]*$`,
  'i',
)
// Skip / next (Avery: "take next as well").
const SKIP_CMD =
  /^(?:(?:ok(?:ay)?|alright),?\s+)?(?:skip|skip it|skip that|skip this(?: one)?|next|next one|next message|go to the next(?: one| message)?)\s*[.!?]*$/i
// Paragraph steering (Avery: "next paragraph", "skip paragraph").
const NEXT_PARA_CMD =
  /^(?:(?:ok(?:ay)?|alright),?\s+)?(?:next paragraph|skip (?:this |the |that )?paragraph|skip ahead|next section|skip (?:this |the )?section|next point|next item)\s*[.!?]*$/i
const PREV_PARA_CMD =
  /^(?:(?:ok(?:ay)?|alright),?\s+)?(?:previous paragraph|last paragraph|back a paragraph|go back a paragraph|back up|repeat (?:that|the|this) paragraph|read (?:that|the) paragraph again)\s*[.!?]*$/i
const RESUME_CMD =
  /^(?:(?:ok(?:ay)?|alright|yes|yeah|yep|sure),?\s+)?(?:continue|continue reading|keep reading|keep going|go on|go ahead|carry on|resume|resume reading|pick (?:it )?up where you left off|where were we|go back to (?:what you were|the) reading)\s*[.!?]*$/i
const PAUSE_CMD =
  /^(?:pause|pause (?:it|that|reading)|hold on|hold up|wait|wait a (?:sec|second|minute)|one sec(?:ond)?|hang on)\s*[.!?]*$/i
const REPEAT_CMD =
  /^(?:repeat|repeat that|repeat it|say that again|say it again|read that again|come again|what was that)\s*[.!?]*$/i
// Avery: after a voice thread switch, "read the last message".
const READ_LAST_CMD =
  /^(?:(?:ok(?:ay)?|alright|yes|yeah|sure),?\s+)?(?:(?:please\s+)?read (?:me )?(?:the )?(?:last|latest|newest|most recent) (?:message|reply|one|response)(?: please)?|what(?:'s| is| was) the (?:last|latest) (?:message|reply))\s*[.!?]*$/i
const CLEAR_CMD =
  /^(?:scratch that|clear that|clear it|start over|never ?mind|delete that|forget that)\s*[.!?]*$/i

export function parseUtterance(raw: string): Utterance | null {
  const text = (raw || '').trim()
  if (!text) return null
  if (STOP_CMD.test(text)) return { kind: 'stop' }
  if (CLEAR_CMD.test(text)) return { kind: 'clear' }
  if (NEXT_PARA_CMD.test(text)) return { kind: 'nextPara' }
  if (PREV_PARA_CMD.test(text)) return { kind: 'prevPara' }
  if (SKIP_CMD.test(text)) return { kind: 'skip' }
  if (RESUME_CMD.test(text)) return { kind: 'resume', text }
  if (PAUSE_CMD.test(text)) return { kind: 'pause' }
  if (REPEAT_CMD.test(text)) return { kind: 'repeat' }
  if (READ_LAST_CMD.test(text)) return { kind: 'readLast' }
  const m = text.match(SEND_TAIL)
  if (!m) return { kind: 'append', text }
  // Keep everything before the send word; trailing punctuation left by the
  // split ("…the deck," → "…the deck") is noise in a message body.
  const body = text.slice(0, text.length - m[0].length).replace(/[\s,;]+$/, '').trim()
  return { kind: 'send', text: body }
}
