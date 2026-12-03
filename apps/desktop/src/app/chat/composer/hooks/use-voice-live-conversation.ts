import { atom, type WritableAtom } from 'nanostores'
import { useCallback, useEffect, useRef, useState } from 'react'

import { useI18n } from '@/i18n'
import { type LiveHistoryMessage, type LiveTranscriptFragment, VoiceLiveSession } from '@/lib/voice-live'
import {
  FAILED_LINE,
  isBackchannel,
  isDetailsRequest,
  NOT_CONFIRMED_LINE,
  parseVoiceReply,
  speakableDetails,
  spokenHeadline
} from '@/lib/voice-live-reply'
import { isVoiceStopCommand } from '@/lib/voice-stop-word'
import { notify, notifyError } from '@/store/notifications'

import type { SteerOutcome } from '../busy-submit-state'
import { useComposerScope } from '../scope'

import { micError } from './use-mic-recorder'
import type { ConversationStatus } from './use-voice-conversation'

/** How long a sent delegation may sit before the gateway shows the turn running;
 *  past it, with no reply either, the voice says not confirmed. */
const SUBMIT_SETTLE_GRACE_MS = 15_000
/** How often a reply that no delegation is waiting on is looked for (an async
 *  subagent batch or background process finishing mid-call). */
const ANNOUNCE_POLL_MS = 500
/** Quiet after the last user transcript fragment before the utterance is judged
 *  as a whole ("stop" ends the chat; "stop the container" is a request). */
const UTTERANCE_SETTLE_MS = 1_500

/** "Taking longer" lines: fact-free, at most one per entry, measured from the
 *  first progress signal (the gateway showing the turn running, a tool
 *  running, or reply text arriving), never from the send. A delegation nobody
 *  picked up gets no such line: after SUBMIT_SETTLE_GRACE_MS of silence it is
 *  spoken as not confirmed (module 48, "Progress words are earned"). Rick has
 *  not named the wait yet; 8 s then 20 s is the proposed default. */
export const WORKING_LINES: ReadonlyArray<{ afterMs: number; text: string }> = [
  { afterMs: 8_000, text: 'Still working on it.' },
  { afterMs: 20_000, text: 'Still on it, this one is taking a bit longer.' }
]
/** A running delegation may not stay silent forever: this long after its first
 *  progress signal the voice is told it is not confirmed and the delegation
 *  ends (a late result is then chat-only). */
export const MAX_SILENT_MS = 180_000
/** The tool-label `think()` cancels every pending automatic acknowledgement in
 *  the session, so it waits until the acknowledgement had its chance. Keep in
 *  step with `ACKNOWLEDGEMENT_DELAY_MS` in speech/voice/live.py. */
const TOOL_THINK_AFTER_MS = 1_500

/** Sent to the voice model once, when the delegation shows a real progress signal. The base
 *  prompt (speech/voice/live.py LIVE_PERSONA) says this label is the only thing that counts
 *  as progress. Keep the two in step. */
export const PROGRESS_LABEL = '[progress] The request is running. Not done yet.'

/** Spoken on the delegation the live model just created when the words could
 *  not reach the running turn. `think` is never read aloud, and silence lets
 *  the live model claim the request went through (the settle-path lesson). */
const QUEUED_NOTICE = 'That request is queued for right after the one already running.'
const NO_DETAILS_NOTICE = 'There are no more details for that one.'
const BACKCHANNEL_NOTE = 'The user only murmured a fragment while work runs. It is not a request. Say nothing.'
const UNDELIVERED_NOTICE = 'Sorry, I could not pass that through while the current request is still running.'

interface PendingVoiceResponse {
  id: string
  pending: boolean
  text: string
  /** The user stopped the reply before it finished: its text is partial. */
  interrupted?: boolean
}

interface VoiceLiveConversationOptions {
  busy: boolean
  enabled: boolean
  onFatalError?: () => void
  /**
   * Steer the running Hermes turn with the words the user just spoke — the
   * composer's steer seam. Voice never interrupts a turn: a spoken correction
   * mid-turn redirects it (the composer's Steer action, not its Stop button),
   * and a steer that cannot carry the words queues them as the next turn. The
   * outcome decides which delegation the reply is reported under.
   */
  onSteer?: (text: string) => Promise<SteerOutcome> | SteerOutcome
  onStopWord?: () => void
  /** Submit a Hermes turn: `text` is the user's last words (the bubble and the
   *  persisted row), `voiceContext` the recent spoken exchange for the model. */
  onSubmit: (text: string, voiceContext: string) => Promise<void> | void
  pendingResponse: () => PendingVoiceResponse | null
  consumePendingResponse: () => void
  /** Text turns to seed the live model with when the session opens. */
  seedHistory: () => LiveHistoryMessage[]
  /** Names of tools currently running in the turn (quiet progress for the voice). */
  activeToolLabel?: () => null | string
  beforeMicOpen?: () => Promise<void> | void
  /** The chat session this voice layer speaks for: its voice lease opens on the
   *  session-create call and closes at teardown, so background completions are
   *  spoken from the first second and never linger after the hang-up. */
  sessionId?: null | string
}

/** Consecutive fragments of one speaker, joined in arrival order. Deltas arrive
 *  mid-word, so they concatenate raw — except when the vendor re-states words
 *  the transcript already holds (an overlap), which would stutter. */
function appendFragment(text: string, delta: string): string {
  if (!delta) {
    return text
  }

  if (text.endsWith(delta)) {
    return text
  }

  const words = text.split(' ')
  const next = delta.split(' ')

  for (let size = Math.min(words.length, next.length); size >= OVERLAP_MIN_WORDS; size -= 1) {
    if (words.slice(-size).join(' ').toLowerCase() === next.slice(0, size).join(' ').toLowerCase()) {
      return `${text} ${next.slice(size).join(' ')}`
    }
  }

  return text + delta
}

function mergeTurns(fragments: LiveTranscriptFragment[]): Array<{ speaker: 'assistant' | 'user'; text: string }> {
  const turns: Array<{ speaker: 'assistant' | 'user'; text: string }> = []

  for (const fragment of fragments) {
    const last = turns.at(-1)

    if (last && last.speaker === fragment.speaker) {
      last.text = appendFragment(last.text, fragment.text)
    } else {
      turns.push({ speaker: fragment.speaker, text: fragment.text })
    }
  }

  return turns.map(turn => ({ speaker: turn.speaker, text: turn.text.replace(/\s+/g, ' ').trim() }))
}

/** Fewest words an overlapping head/tail must share before it is treated as one
 *  phrase the vendor transcribed twice. */
const OVERLAP_MIN_WORDS = 2

/** Join the pieces of one thought: an exact repeat is dropped and a tail the
 *  next piece repeats as its head is said once (ASR re-sends the overlap). */
function joinUtterances(parts: string[]): string {
  let out = ''

  for (const part of parts) {
    if (!out) {
      out = part

      continue
    }

    if (part.split(' ').length > 1 && out.includes(part)) {
      continue
    }

    const words = out.split(' ')
    const next = part.split(' ')
    const max = Math.min(words.length, next.length)
    let overlap = 0

    for (let size = max; size >= OVERLAP_MIN_WORDS; size -= 1) {
      if (words.slice(-size).join(' ').toLowerCase() === next.slice(0, size).join(' ').toLowerCase()) {
        overlap = size

        break
      }
    }

    const tail = next.slice(overlap).join(' ')

    if (tail) {
      out = `${out} ${tail}`
    }
  }

  return out
}

/**
 * The user's own words for one delegation: every user turn said since the last
 * delegation fired (or since the voice's last substantive answer, when no
 * delegation boundary is known), with the short interjections the voice model
 * replies with in between bridged out.
 *
 * The visible prompt used to be the LAST fragment run alone, so a thought
 * split around a backchannel — "Please dispatch a subagent" / "Mm-hmm." /
 * "to wire the full package" — submitted as "to wire the full package" and the
 * first half of the request vanished. Backchannels stay in the transcript
 * window (the voice's context), never in the submitted request.
 */
export function collectUtterance(utterance: LiveTranscriptFragment[]): string {
  const collected: string[] = []

  for (const turn of mergeTurns(utterance).reverse()) {
    if (turn.speaker === 'assistant') {
      // The voice's murmur is heard already (Rick heard it); a real answer is
      // the boundary: anything before it belonged to an earlier request.
      if (isBackchannel(turn.text)) {
        continue
      }

      break
    }

    if (turn.text && !isBackchannel(turn.text)) {
      collected.unshift(turn.text)
    }
  }

  return joinUtterances(collected)
}

/** Turn transcript fragments into the Hermes turn: `prompt` is everything the
 *  user said for this request (the persisted user row), `context` the recent
 *  spoken exchange that rides the model input only (see speech/voice/live.py). */
export function delegationPrompt(
  context: LiveTranscriptFragment[],
  utterance: LiveTranscriptFragment[] = context
): { context: string; prompt: string } {
  const turns = mergeTurns(context)
  const spoken = collectUtterance(utterance)
  // The last thing the user said, whatever it was: a pure murmur stays a murmur
  // so the busy path can recognise it, instead of turning into transcript noise.
  const lastUser = [...turns].reverse().find(turn => turn.speaker === 'user')?.text ?? ''

  const transcript = turns
    .map(turn => `${turn.speaker === 'user' ? 'User' : 'Voice assistant'}: ${turn.text}`)
    .filter(line => !line.endsWith(': '))
    .join('\n')

  return { context: transcript, prompt: spoken || lastUser || transcript.slice(-400) }
}

/**
 * Body of the session-end toast. `connection_lost` and `closed` are our own
 * machine reasons (`lib/voice-live.ts`) and get i18n copy; so does a blank
 * reason, which has no wording of its own. Any other reason is server-sent and
 * unbounded, so it passes through verbatim (issue #111987 — no redaction claim
 * for vendor strings).
 */
export function liveEndedMessage(
  reason: string,
  usageSeconds: null | number,
  copy: { liveEndedClosed: string; liveEndedConnectionLost: string }
): string {
  let text = reason?.trim() ?? ''

  if (text === 'connection_lost') {
    text = copy.liveEndedConnectionLost
  } else if (text === 'closed' || !text) {
    text = copy.liveEndedClosed
  }

  return usageSeconds != null ? `${text} (${Math.round(usageSeconds)}s)` : text
}

/**
 * GPT-Live conversation engine — same public shape as `useVoiceConversation`
 * so the composer can mount either from `voice.voice_chat_mode`.
 *
 * Status mapping: `listening` = session up, voice idle; `speaking` = the
 * remote track is producing audio; `thinking` = a delegation is in flight in
 * Hermes. There is no `transcribing` phase: the voice model owns speech.
 */
export function useVoiceLiveConversation({
  busy,
  enabled,
  onFatalError,
  onSteer,
  onStopWord,
  onSubmit,
  pendingResponse,
  consumePendingResponse,
  seedHistory,
  activeToolLabel,
  beforeMicOpen,
  sessionId
}: VoiceLiveConversationOptions) {
  const { t } = useI18n()
  const voiceCopy = t.notifications.voice
  const [status, setStatus] = useState<ConversationStatus>('idle')
  const [muted, setMuted] = useState(false)
  // Level is a coarse speaking/quiet signal here, but it shares the composer's
  // level-store contract so the meter never lands in ChatBar's render path.
  // Lazily initialized inside the ref: useRef(atom(0)) would allocate and
  // discard an atom on every render of the composer.
  const levelStoreRef = useRef<WritableAtom<number> | null>(null)
  levelStoreRef.current ??= atom(0)

  const levelStore = levelStoreRef.current
  // Mirrors delegationRef for the reply-drive effect: a new delegation must
  // restart the feed loop, and a ref write alone does not re-render.
  const [activeDelegation, setActiveDelegation] = useState<null | string>(null)
  const sessionRef = useRef<null | VoiceLiveSession>(null)
  // The scope's session owner (a Bot's own connection + profile) picks the
  // GPT-Live backend and voice; a ref keeps the long-lived start closures
  // reading the current value.
  const { connectionId: ownerConnectionId, profile: ownerProfile } = useComposerScope()
  const ownerRef = useRef({ connectionId: ownerConnectionId, profile: ownerProfile })
  ownerRef.current = { connectionId: ownerConnectionId, profile: ownerProfile }
  // The chat session the lease is opened for. A ref because the long-lived
  // start closure must read the session the composer shows NOW (a new chat
  // created while the mic is open), not the one it first rendered with.
  const chatSessionRef = useRef<null | string>(sessionId ?? null)
  chatSessionRef.current = sessionId ?? null
  // Bumped by every start/end so an in-flight start() that lost the race
  // (StrictMode double-effect, quick toggle) closes its session instead of
  // leaving a second billed one running.
  const startEpochRef = useRef(0)
  const startingRef = useRef(false)
  // Set at delegation submit; a turn is only "settled" once it has been seen
  // running (busy) or produced a reply — the gateway ack lags the submit.
  const turnObservedRef = useRef(false)
  const submittedAtRef = useRef(0)
  const enabledRef = useRef(enabled)
  const busyRef = useRef(busy)
  const speakingRef = useRef(false)
  const userUtteranceRef = useRef('')
  const utteranceTimerRef = useRef<null | number>(null)
  const delegationRef = useRef<null | string>(null)
  // Delegation-keyed timers: they outlive the reply-drive effect, which tears
  // down whenever activeDelegation, busy or status changes.
  const workingTimersRef = useRef<number[]>([])
  const workingArmedRef = useRef(false)
  const lastToolLabelRef = useRef<null | string>(null)
  const wasEnabledRef = useRef(enabled)
  // Last spoken correction wins: a second utterance arriving while the first
  // steer is still in flight supersedes it.
  const steerSeqRef = useRef(0)
  // The detail card of the last settled reply: chat text and silent reference, spoken only on request.
  const lastDetailsRef = useRef('')
  // Results already announced to the voice: `consumePendingResponse` is the
  // durable claim, this set is the frame-level guard so one message is never
  // said twice by a re-render or a second poll landing mid-announce.
  const announcedRef = useRef(new Set<string>())

  const latest = useRef({
    activeToolLabel,
    beforeMicOpen,
    onFatalError,
    onSteer,
    onStopWord,
    onSubmit,
    pendingResponse,
    consumePendingResponse,
    seedHistory
  })

  latest.current = {
    activeToolLabel,
    beforeMicOpen,
    onFatalError,
    onSteer,
    onStopWord,
    onSubmit,
    pendingResponse,
    consumePendingResponse,
    seedHistory
  }

  // eslint-disable-next-line hermes-desktop/no-atom-mirrored-ref -- legitimate non-atom ref write (see eslint rule comment)
  useEffect(() => {
    enabledRef.current = enabled
  }, [enabled])

  // eslint-disable-next-line hermes-desktop/no-atom-mirrored-ref -- legitimate non-atom ref write (see eslint rule comment)
  useEffect(() => {
    busyRef.current = busy
  }, [busy])

  const clearWorkingTimers = useCallback(() => {
    for (const timer of workingTimersRef.current) {
      window.clearTimeout(timer)
    }

    workingTimersRef.current = []
    workingArmedRef.current = false
  }, [])

  const setDelegation = useCallback(
    (id: null | string) => {
      if (id === null) {
        clearWorkingTimers()
      }

      delegationRef.current = id
      setActiveDelegation(id)
    },
    [clearWorkingTimers]
  )

  const refreshStatus = useCallback(() => {
    if (!sessionRef.current) {
      setStatus('idle')

      return
    }

    if (speakingRef.current) {
      setStatus('speaking')
    } else if (delegationRef.current) {
      setStatus('thinking')
    } else {
      setStatus('listening')
    }
  }, [])

  /** Start the "taking longer" lines and the silence cap. Called once, on the
   *  delegation's first progress signal, never at send. They speak on whichever
   *  delegation is current when they fire (a steer re-points it) and stop the
   *  moment it settles. */
  const armWorkingTimers = useCallback(
    (session: VoiceLiveSession) => {
      if (workingArmedRef.current) {
        return
      }

      workingArmedRef.current = true
      const live = () => (sessionRef.current === session ? delegationRef.current : null)

      // The one labelled progress event the voice model may act on: sent once, on the same
      // first real signal that gates the working timers (module 48, "Progress words are earned").
      const progressId = live()

      if (progressId) {
        session.think(progressId, PROGRESS_LABEL)
      }

      workingTimersRef.current = [
        ...WORKING_LINES.map(line =>
          window.setTimeout(() => {
            const id = live()

            if (id) {
              session.speak(id, line.text)
            }
          }, line.afterMs)
        ),
        window.setTimeout(() => {
          const id = live()

          if (id) {
            lastDetailsRef.current = ''
            session.speak(id, NOT_CONFIRMED_LINE)
            latest.current.consumePendingResponse()
            setDelegation(null)
            refreshStatus()
          }
        }, MAX_SILENT_MS)
      ]
    },
    [refreshStatus, setDelegation]
  )

  const end = useCallback(async () => {
    startEpochRef.current += 1
    startingRef.current = false

    if (utteranceTimerRef.current) {
      window.clearTimeout(utteranceTimerRef.current)
      utteranceTimerRef.current = null
    }

    userUtteranceRef.current = ''
    const session = sessionRef.current
    sessionRef.current = null
    setDelegation(null)
    speakingRef.current = false
    session?.close()
    setMuted(false)
    levelStore.set(0)
    setStatus('idle')
  }, [levelStore, setDelegation])

  const start = useCallback(async () => {
    if (sessionRef.current || startingRef.current) {
      return
    }

    startingRef.current = true
    const epoch = ++startEpochRef.current

    try {
      await latest.current.beforeMicOpen?.()
    } catch {
      // A wake-pause failure must not block an explicit start.
    }

    if (!enabledRef.current || startEpochRef.current !== epoch) {
      startingRef.current = false

      return
    }

    /**
     * A spoken correction while a turn is running: steer it, never interrupt
     * it. `delegationId` is the delegation the live model just created and is
     * waiting on, so the running turn's reply is reported under it once the
     * steer lands.
     */
    const steerRunningTurn = async (live: VoiceLiveSession, delegationId: string, prompt: string) => {
      const seq = ++steerSeqRef.current
      let outcome: SteerOutcome = false

      try {
        outcome = (await latest.current.onSteer?.(prompt)) ?? false
      } catch {
        outcome = false
      }

      // The conversation ended, or a newer correction superseded this one.
      if (sessionRef.current !== live || steerSeqRef.current !== seq) {
        return
      }

      if (outcome === 'steered') {
        // The running turn carries the correction now, so its reply answers the
        // delegation the live model is waiting on — report it under that one.
        //
        // The working timers keep their original start: the user has already
        // waited that long.
        setDelegation(delegationId)
        turnObservedRef.current = true
        armWorkingTimers(live)
        refreshStatus()

        return
      }

      // The words never reached the running turn (queued as the next one, or
      // refused outright). Say so on the delegation the live model awaits:
      // `think` would be silent, and silence lets the model claim the request
      // went through.
      live.speak(delegationId, outcome === 'queued' ? QUEUED_NOTICE : UNDELIVERED_NOTICE)
    }

    const session = new VoiceLiveSession(
      {
        // The voice model answers a bare "stop" itself (it just goes quiet) and
        // never delegates it, so the spoken stop phrase is judged on the user
        // transcript once the utterance settles.
        onTranscript: fragment => {
          if (fragment.speaker !== 'user') {
            return
          }

          userUtteranceRef.current += fragment.text

          if (utteranceTimerRef.current) {
            window.clearTimeout(utteranceTimerRef.current)
          }

          utteranceTimerRef.current = window.setTimeout(() => {
            utteranceTimerRef.current = null
            const utterance = userUtteranceRef.current
            userUtteranceRef.current = ''

            if (sessionRef.current === session && isVoiceStopCommand(utterance)) {
              void end()
              latest.current.onStopWord?.()
            }
          }, UTTERANCE_SETTLE_MS)
        },
        onClosed: (reason, usageSeconds) => {
          if (sessionRef.current !== session) {
            return
          }

          sessionRef.current = null
          setDelegation(null)
          setStatus('idle')

          if (reason !== 'close_requested') {
            notify({
              kind: 'warning',
              message: liveEndedMessage(reason, usageSeconds, voiceCopy),
              title: voiceCopy.liveEnded
            })
            latest.current.onFatalError?.()
          }
        },
        onDelegation: (delegationId, context, utterance) => {
          if (sessionRef.current !== session) {
            return
          }

          const { context: voiceContext, prompt } = delegationPrompt(context, utterance)

          // A spoken stop command ends the conversation instead of becoming a turn.
          if (prompt && isVoiceStopCommand(prompt)) {
            void end()
            latest.current.onStopWord?.()

            return
          }

          // "Details" / "say more" speaks the last detail card; it never becomes a turn.
          if (!busyRef.current && isDetailsRequest(prompt)) {
            const spoken = speakableDetails(lastDetailsRef.current)
            session.speak(delegationId, spoken || NO_DETAILS_NOTICE)

            return
          }

          // A murmur while work runs ("mm", "got it") is not a turn: close the
          // delegation the voice just opened without a word and without steering.
          if (busyRef.current && isBackchannel(prompt)) {
            session.think(delegationId, BACKCHANNEL_NOTE)

            return
          }

          // A newer request while a turn is running is a correction, not a
          // reason to throw work away: it STEERS the running turn — the same
          // policy the text composer follows (`busy_input_mode: steer`).
          // Nothing on this path interrupts: the old code called onInterrupt
          // here, which killed whatever Hermes was doing mid-tool and let the
          // voice answer a request that had been abandoned.
          if (busyRef.current) {
            void steerRunningTurn(session, delegationId, prompt)

            return
          }

          setDelegation(delegationId)
          lastToolLabelRef.current = null
          turnObservedRef.current = false
          submittedAtRef.current = Date.now()
          latest.current.consumePendingResponse()
          refreshStatus()
          void Promise.resolve(latest.current.onSubmit(prompt, voiceContext)).catch(error => {
            notifyError(error, voiceCopy.liveDelegationFailed)
            lastDetailsRef.current = ''
            session.speak(delegationId, FAILED_LINE)
            setDelegation(null)
            refreshStatus()
          })
        },
        onError: (message, fatal) => {
          notify({ kind: fatal ? 'error' : 'warning', message, title: voiceCopy.liveError })
        },
        onSpeakingChange: speaking => {
          speakingRef.current = speaking
          levelStore.set(speaking ? 0.6 : 0)
          refreshStatus()
        }
      },
      ownerRef.current,
      { sessionId: chatSessionRef.current }
    )

    sessionRef.current = session
    startingRef.current = false
    setMuted(false)
    setStatus('thinking')

    try {
      await session.start(latest.current.seedHistory())

      if (sessionRef.current !== session || startEpochRef.current !== epoch) {
        session.close()

        return
      }

      // Whatever reply already sits at the bottom is history, not news: claim it
      // so opening the voice chat never reads the existing transcript aloud.
      // Only later turns are announced (see the announce effect below).
      latest.current.consumePendingResponse()
      refreshStatus()
    } catch (error) {
      if (sessionRef.current === session) {
        sessionRef.current = null
      }

      session.close()

      if (startEpochRef.current !== epoch) {
        return
      }

      // Only a mic DOMException gets the recorder's copy: this catch also
      // takes non-mic start failures ('GPT-Live session already started',
      // 'Missing local SDP offer', API errors) — those keep their own message.
      notifyError(error instanceof DOMException ? micError(error, voiceCopy) : error, voiceCopy.couldNotStartSession)
      setStatus('idle')
      latest.current.onFatalError?.()
    }
  }, [armWorkingTimers, end, levelStore, refreshStatus, setDelegation, voiceCopy])

  // Drive the reply back into the voice. The reply is buffered: nothing of it
  // is spoken until the turn settles, then ONE directive (see lib/voice-live-reply)
  // is spoken. Quiet tool progress goes in as thinking appends. A delegation
  // always ends in done, failed or not confirmed, never in silence.
  // eslint-disable-next-line hermes-desktop/no-atom-mirrored-ref -- turn-coordination refs (delegation id), not atom mirrors
  useEffect(() => {
    const session = sessionRef.current
    const delegationId = delegationRef.current

    if (!session || !delegationId) {
      return undefined
    }

    const settle = (text: string) => {
      lastDetailsRef.current = ''
      latest.current.consumePendingResponse()
      session.speak(delegationId, text)
      setDelegation(null)
      refreshStatus()
    }

    const tick = () => {
      if (sessionRef.current !== session || delegationRef.current !== delegationId) {
        return
      }

      // Progress signal: the gateway shows the turn running. That is the
      // acknowledgement the app already has; nothing is said before it.
      if (busyRef.current) {
        turnObservedRef.current = true
        armWorkingTimers(session)
      }

      const tool = latest.current.activeToolLabel?.() ?? null

      if (tool && tool !== lastToolLabelRef.current && Date.now() - submittedAtRef.current > TOOL_THINK_AFTER_MS) {
        lastToolLabelRef.current = tool
        session.think(delegationId, `Hermes is working: ${tool}. Not done yet.`)
      }

      const response = latest.current.pendingResponse()

      if (response) {
        turnObservedRef.current = true
        armWorkingTimers(session)

        if (response.pending || busyRef.current) {
          return
        }

        if (response.interrupted) {
          settle(FAILED_LINE)

          return
        }

        const reply = parseVoiceReply(response.text)

        if (reply.details) {
          session.reference(delegationId, reply.details)
        }

        // A directive with no words, or no directive at all, confirms nothing.
        settle(reply.spoken ? reply.spoken : reply.kind === 'failed' ? FAILED_LINE : NOT_CONFIRMED_LINE)
        lastDetailsRef.current = reply.details

        return
      }

      // The submit ack lags: give the turn time to be seen running before
      // reading "idle and no reply" as a finished turn.
      if (
        !busyRef.current &&
        (turnObservedRef.current || Date.now() - submittedAtRef.current > SUBMIT_SETTLE_GRACE_MS)
      ) {
        // Settled with no reply text (a tool-only turn, which may well have
        // succeeded). `think` is never read aloud and silence lets the live
        // model announce a success Hermes never reported (MS journey 1285), so
        // this is spoken, but as "not confirmed": only an error or a cut-off
        // says "failed".
        settle(NOT_CONFIRMED_LINE)
      }
    }

    const timer = window.setInterval(tick, 200)
    tick()

    return () => window.clearInterval(timer)
  }, [activeDelegation, armWorkingTimers, busy, refreshStatus, setDelegation, status])

  // A reply that landed while the voice chat is open but no delegation is
  // waiting on it: an async subagent batch or background process finishing, or
  // a text turn submitted from the keyboard. Its own poller, because the reply
  // driver above only runs for a live delegation — without this the result
  // reached text chat in silence.
  // eslint-disable-next-line hermes-desktop/no-atom-mirrored-ref -- turn-coordination refs (delegation id), not atom mirrors
  useEffect(() => {
    const session = sessionRef.current

    if (!session || status === 'idle') {
      return undefined
    }

    const announce = () => {
      // Mid-delegation the turn's own settle path speaks (and the live model is
      // already waiting on it): announcing here would say it twice.
      if (sessionRef.current !== session || delegationRef.current) {
        return
      }

      const response = latest.current.pendingResponse()

      if (!response || response.pending) {
        return
      }

      // Claimed already: a delegation settled this turn, or the conversation
      // restarted on it. A message is never announced twice.
      if (announcedRef.current.has(response.id)) {
        latest.current.consumePendingResponse()

        return
      }

      announcedRef.current.add(response.id)
      latest.current.consumePendingResponse()

      if (response.interrupted) {
        return
      }

      const reply = parseVoiceReply(response.text)
      const headline = spokenHeadline(response.text)

      if (headline) {
        lastDetailsRef.current = reply.details
        session.announce(headline, reply.details || undefined)
      }
    }

    const timer = window.setInterval(announce, ANNOUNCE_POLL_MS)
    announce()

    return () => window.clearInterval(timer)
  }, [activeDelegation, status])

  const toggleMute = useCallback(() => {
    setMuted(value => {
      const next = !value
      sessionRef.current?.setMuted(next)

      return next
    })
  }, [])

  /** No explicit turn boundary in full duplex; a nudge tells the voice to answer now. */
  const stopTurn = useCallback(() => {
    sessionRef.current?.instruct('The user has finished speaking. Respond now to what they said.')
  }, [])

  // eslint-disable-next-line hermes-desktop/no-atom-mirrored-ref -- legitimate non-atom ref write (see eslint rule comment)
  useEffect(() => {
    if (enabled && !wasEnabledRef.current) {
      void start()
    }

    if (!enabled && wasEnabledRef.current) {
      void end()
    }

    wasEnabledRef.current = enabled
  }, [enabled, end, start])

  useEffect(() => () => void end(), [end])

  return { end, levelStore, muted, start, status, stopTurn, toggleMute }
}
