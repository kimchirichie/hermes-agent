import { type OwnerScope, ownerScoped, profileScoped } from '@/api/client'
import { hermesApi } from '@/hermes'

/**
 * GPT-Live voice chat: the full-duplex voice frontend that DELEGATES to Hermes.
 *
 * `voice.voice_chat_mode: gpt-live` swaps the chained mic → STT → turn → TTS
 * loop for one OpenAI voice model (`gpt-live-1`) that listens and speaks at
 * the same time over WebRTC and has no tools of its own. Whenever the user
 * asks for real work it emits `session.delegation.created`; the desktop turns
 * that into an ordinary Hermes turn on the open session and streams the reply
 * back with `session.commentary.append`, which the voice paraphrases aloud.
 * Hermes keeps every capability — model choice, tools, memory, approvals.
 *
 * This module owns the transport only: session creation via the gateway
 * (the OpenAI key never reaches the renderer), the RTCPeerConnection, the
 * `oai-events` data channel, transcript accumulation and the command
 * surface the conversation hook drives. Vendor contract:
 * https://developers.openai.com/api/docs/guides/live-delegation
 */

export type VoiceChatMode = 'chained' | 'gpt-live' | 'sophon-live'

export interface VoiceLiveStatus {
  mode: VoiceChatMode
  available: boolean
  gptLiveAvailable: boolean
  reason: null | string
  sophonLiveAvailable: boolean
  model: string
  voice: string
}

export interface LiveHistoryMessage {
  type: 'message'
  role: 'assistant' | 'developer' | 'user'
  content: Array<{ type: 'input_text' | 'output_text'; text: string }>
}

interface LiveServerEvent {
  type: string
  event_id?: string
  client_event_id?: string
  delta?: string
  start_ms?: number
  end_ms?: number
  delegation?: { id: string; type: string; target: string }
  error?: { type?: string; code?: null | string; message?: string; client_event_id?: string }
  usage?: { seconds?: number }
  reason?: string
  session?: { id: string }
}

export interface LiveTranscriptFragment {
  speaker: 'assistant' | 'user'
  text: string
  startMs: number
  endMs: number
}

/** The chat session this voice layer speaks for. Naming it on the create call
 *  opens the session's voice lease immediately (`gateway.active_voice`), so a
 *  completion that lands before the first delegation is already spoken; the
 *  close call ends it at teardown instead of leaving it to the 900 s TTL. */
export interface VoiceLiveChatSession {
  sessionId?: null | string
  sessionKey?: null | string
}

export interface VoiceLiveHandlers {
  /** GPT-Live asked the backend (Hermes) for help. `context` is the recent
   *  transcript window, newest last — the delegation itself carries no text.
   *  `utterance` is only what was said since the previous delegation fired, so
   *  the turn text never re-carries words an earlier delegation already took. */
  onDelegation: (delegationId: string, context: LiveTranscriptFragment[], utterance?: LiveTranscriptFragment[]) => void
  /** Vendor-side error. `fatal` when the session is gone. */
  onError: (message: string, fatal: boolean) => void
  /** `session.closed` arrived (or the transport dropped without it). */
  onClosed: (reason: string, usageSeconds: null | number) => void
  /** Transcript deltas, for captions / live UI. */
  onTranscript?: (fragment: LiveTranscriptFragment) => void
  /** Assistant audio output level hint: the remote track is speaking. */
  onSpeakingChange?: (speaking: boolean) => void
}

const CLOSE_TIMEOUT_MS = 15_000
const ICE_GATHER_TIMEOUT_MS = 10_000
// Vendor cap: 500 tokens per append. ~4 chars/token, keep headroom.
const APPEND_CHAR_LIMIT = 1_400
// How much conversation the backend receives per delegation.
const CONTEXT_WINDOW_MS = 5 * 60_000
const CONTEXT_MAX_FRAGMENTS = 80

export async function fetchVoiceLiveStatus(): Promise<null | VoiceLiveStatus> {
  try {
    const response = await hermesApi<{ ok: boolean } & VoiceLiveStatus>({
      ...profileScoped(),
      path: '/api/audio/voice-live/status'
    })

    if (!response?.ok) {
      return null
    }

    const mode: VoiceChatMode = response.mode === 'gpt-live' || response.mode === 'sophon-live' ? response.mode : 'chained'

    return {
      available: Boolean(response.available),
      gptLiveAvailable: Boolean((response as { gpt_live_available?: boolean }).gpt_live_available ?? response.available),
      mode,
      sophonLiveAvailable: Boolean((response as { sophon_live_available?: boolean }).sophon_live_available),
      model: response.model,
      reason: response.reason ?? null,
      voice: response.voice
    }
  } catch {
    // Older backend without the endpoint → chained.
    return null
  }
}

/** Split a reply into append-sized chunks on sentence boundaries. */
export function chunkForCommentary(text: string, limit = APPEND_CHAR_LIMIT): string[] {
  const clean = text.replace(/\s+/g, ' ').trim()

  if (!clean) {
    return []
  }

  if (clean.length <= limit) {
    return [clean]
  }

  const chunks: string[] = []
  let current = ''

  for (const sentence of clean.split(/(?<=[.!?])\s+/)) {
    if (sentence.length > limit) {
      if (current) {
        chunks.push(current)
        current = ''
      }

      for (let index = 0; index < sentence.length; index += limit) {
        chunks.push(sentence.slice(index, index + limit))
      }

      continue
    }

    const candidate = current ? `${current} ${sentence}` : sentence

    if (candidate.length > limit) {
      chunks.push(current)
      current = sentence
    } else {
      current = candidate
    }
  }

  if (current) {
    chunks.push(current)
  }

  return chunks
}

/** Seed history for a new Live session from the chat transcript (text turns only). */
export function toLiveHistory(
  turns: Array<{ role: 'assistant' | 'user'; text: string }>,
  maxMessages = 24,
  maxChars = 6_000
): LiveHistoryMessage[] {
  const out: LiveHistoryMessage[] = []
  let budget = maxChars

  for (const turn of [...turns].reverse()) {
    const text = turn.text.replace(/\s+/g, ' ').trim().slice(0, 1_200)

    if (!text) {
      continue
    }

    if (out.length >= maxMessages || budget - text.length < 0) {
      break
    }

    budget -= text.length
    out.unshift({
      content: [{ text, type: turn.role === 'assistant' ? 'output_text' : 'input_text' }],
      role: turn.role,
      type: 'message'
    })
  }

  return out
}

async function waitForIceGathering(connection: RTCPeerConnection): Promise<void> {
  if (connection.iceGatheringState === 'complete') {
    return
  }

  await new Promise<void>((resolve, reject) => {
    const timeout = window.setTimeout(() => {
      connection.removeEventListener('icegatheringstatechange', onState)
      // Trickle is fine: the vendor answers with the candidates it has.
      resolve()
    }, ICE_GATHER_TIMEOUT_MS)

    function onState() {
      if (connection.iceGatheringState !== 'complete') {
        return
      }

      window.clearTimeout(timeout)
      connection.removeEventListener('icegatheringstatechange', onState)
      resolve()
    }

    connection.addEventListener('icegatheringstatechange', onState)
    connection.addEventListener('connectionstatechange', () => {
      if (connection.connectionState === 'failed') {
        window.clearTimeout(timeout)
        reject(new Error('WebRTC connection failed'))
      }
    })
  })
}

export class VoiceLiveSession {
  readonly audio: HTMLAudioElement
  /** Whose (connection, profile) this session dials; null → the active scope.
   *  A Bot chat runs its GPT-Live session on the Bot's own profile, so the
   *  voice configured there is the voice that answers. */
  private readonly owner: null | OwnerScope
  private readonly chatSession: null | VoiceLiveChatSession
  private readonly handlers: VoiceLiveHandlers
  /** The create call named the chat session, so the gateway holds a lease to release. */
  private leaseOpened = false
  private peer: null | RTCPeerConnection = null
  private events: null | RTCDataChannel = null
  private microphone: null | MediaStream = null
  private closeTimer: null | number = null
  private finalized = false
  private started = false
  private eventCounter = 0
  private transcript: LiveTranscriptFragment[] = []
  private speakingProbe: null | number = null
  private analyser: null | AnalyserNode = null
  private audioContext: null | AudioContext = null
  private lastSpeaking = false
  sessionId: null | string = null
  /** The delegation currently being answered by Hermes; late results for an
   *  older id are dropped by the conversation hook. */
  activeDelegationId: null | string = null
  /** `endMs` of the newest transcript fragment when the last delegation was
   *  created: the next delegation's utterance window starts after it. */
  private delegatedThroughMs = -1

  constructor(handlers: VoiceLiveHandlers, owner: null | OwnerScope = null, chatSession: null | VoiceLiveChatSession = null) {
    this.handlers = handlers
    this.owner = owner
    this.chatSession = chatSession
    this.audio = new Audio()
    this.audio.autoplay = true
  }

  get connected(): boolean {
    return this.started && this.events?.readyState === 'open'
  }

  private nextEventId(prefix: string): string {
    this.eventCounter += 1

    return `${prefix}_${this.eventCounter}`
  }

  private send(event: Record<string, unknown>): boolean {
    if (!this.events || this.events.readyState !== 'open') {
      return false
    }

    this.events.send(JSON.stringify(event))

    return true
  }

  /** Recent conversation, oldest first, bounded by time and count. */
  contextWindow(): LiveTranscriptFragment[] {
    const last = this.transcript.at(-1)

    if (!last) {
      return []
    }

    const floor = last.endMs - CONTEXT_WINDOW_MS

    return this.transcript.filter(fragment => fragment.endMs >= floor).slice(-CONTEXT_MAX_FRAGMENTS)
  }

  async start(history: LiveHistoryMessage[]): Promise<void> {
    if (this.peer) {
      throw new Error('GPT-Live session already started')
    }

    // An insecure origin (a Webapp opened over plain HTTP from another machine) has no
    // mediaDevices. Fail before opening a peer, with the error the recorder's copy maps to
    // "microphone unsupported", instead of a TypeError on the missing API.
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new DOMException('Microphone capture is unavailable here', 'NotSupportedError')
    }

    const connection = new RTCPeerConnection()
    this.peer = connection

    connection.addEventListener('track', event => {
      const stream = new MediaStream([event.track])
      this.audio.srcObject = stream
      void this.audio.play().catch(() => undefined)
      this.armSpeakingProbe(stream)
    })
    connection.addEventListener('connectionstatechange', () => {
      if (connection.connectionState === 'failed' || connection.connectionState === 'disconnected') {
        this.finish('connection_lost', null)
      }
    })

    this.microphone = await navigator.mediaDevices.getUserMedia({
      audio: { autoGainControl: true, echoCancellation: true, noiseSuppression: true }
    })

    for (const track of this.microphone.getAudioTracks()) {
      connection.addTrack(track, this.microphone)
    }

    // Register the data channel before the offer so its m-line is negotiated.
    const events = connection.createDataChannel('oai-events')
    this.events = events
    events.addEventListener('message', ({ data }) => this.handleEvent(String(data)))
    events.addEventListener('close', () => {
      if (!this.finalized) {
        this.finish('connection_lost', null)
      }
    })

    const offer = await connection.createOffer()
    await connection.setLocalDescription(offer)
    await waitForIceGathering(connection)

    const sdp = connection.localDescription?.sdp

    if (!sdp) {
      throw new Error('Missing local SDP offer')
    }

    const sessionId = this.chatSession?.sessionId?.trim()
    const sessionKey = this.chatSession?.sessionKey?.trim()

    const response = await hermesApi<{
      ok: boolean
      session?: { id: string }
      transport?: { sdp: string; type: string }
    }>({
      ...ownerScoped(this.owner ?? undefined),
      // `voice_active` is optional metadata for the gateway (a live voice
      // connection is open for this session, so background results may be
      // shaped for speaking). `session_id` / `session_key` name the chat
      // session so the gateway opens its voice lease HERE, at session create:
      // a completion that lands before the first delegation is spoken too,
      // not left MODE=text until `prompt.submit` happens to touch the lease.
      // The request model ignores unknown fields, so an older gateway is
      // unaffected; `prompt.submit` refuses unknown params, so this is the one
      // place Desktop can declare it without a contract change.
      body: {
        history,
        sdp,
        ...(sessionId ? { session_id: sessionId } : {}),
        ...(sessionKey ? { session_key: sessionKey } : {}),
        voice_active: true
      },
      method: 'POST',
      path: '/api/audio/voice-live/session',
      timeoutMs: 45_000
    })

    if (!response?.ok || !response.transport?.sdp) {
      throw new Error('GPT-Live session creation failed')
    }

    this.leaseOpened = Boolean(sessionId || sessionKey)
    this.sessionId = response.session?.id ?? null

    // Torn down while the create was in flight: nothing will call close() again.
    if (this.finalized) {
      this.releaseLease()
    }

    await connection.setRemoteDescription({ sdp: response.transport.sdp, type: 'answer' })
  }

  private armSpeakingProbe(stream: MediaStream): void {
    try {
      const context = new AudioContext()
      const source = context.createMediaStreamSource(stream)
      const analyser = context.createAnalyser()
      analyser.fftSize = 512
      source.connect(analyser)
      this.audioContext = context
      this.analyser = analyser
      const buffer = new Uint8Array(analyser.frequencyBinCount)
      let quietFrames = 0

      this.speakingProbe = window.setInterval(() => {
        analyser.getByteTimeDomainData(buffer)
        let peak = 0

        for (const sample of buffer) {
          peak = Math.max(peak, Math.abs(sample - 128))
        }

        const loud = peak > 6
        quietFrames = loud ? 0 : quietFrames + 1
        const speaking = loud || quietFrames < 4

        if (speaking !== this.lastSpeaking) {
          this.lastSpeaking = speaking
          this.handlers.onSpeakingChange?.(speaking)
        }
      }, 100)
    } catch {
      // No analyser → no speaking indicator; the conversation still works.
    }
  }

  private handleEvent(raw: string): void {
    let event: LiveServerEvent

    try {
      event = JSON.parse(raw) as LiveServerEvent
    } catch {
      return
    }

    switch (event.type) {
      case 'session.started':
        this.started = true
        this.sessionId = event.session?.id ?? this.sessionId

        return

      case 'session.input_transcript.delta':
      case 'session.output_transcript.delta': {
        const fragment: LiveTranscriptFragment = {
          endMs: event.end_ms ?? 0,
          speaker: event.type === 'session.input_transcript.delta' ? 'user' : 'assistant',
          startMs: event.start_ms ?? 0,
          text: event.delta ?? ''
        }

        this.transcript.push(fragment)

        if (this.transcript.length > 2_000) {
          this.transcript.splice(0, this.transcript.length - 1_500)
        }

        this.handlers.onTranscript?.(fragment)

        return
      }

      case 'session.delegation.created': {
        const id = event.delegation?.id

        if (id) {
          const context = this.contextWindow()
          const newest = context.at(-1)?.endMs ?? 0
          // The words this delegation is about: everything said since the last
          // one fired. A backchannel interjection is bridged by the conversation
          // hook, which owns the reply contract. Fragments without vendor
          // timestamps cannot be floored — the whole window is the utterance.
          const utterance = newest > 0 ? context.filter(fragment => fragment.endMs > this.delegatedThroughMs) : context

          if (newest > 0) {
            this.delegatedThroughMs = Math.max(this.delegatedThroughMs, newest)
          }

          this.activeDelegationId = id
          this.handlers.onDelegation(id, context, utterance)
        }

        return
      }

      case 'error': {
        const code = event.error?.code ?? ''

        // Late appends after our own close are expected noise.
        if (code === 'context_injection_incomplete') {
          return
        }

        this.handlers.onError(event.error?.message ?? 'GPT-Live error', false)

        return
      }

      case 'session.closed':
        this.finish(event.reason ?? 'closed', event.usage?.seconds ?? null)

        return

      default:
        return
    }
  }

  /** Quiet progress for the live model ("Hermes is running the tests…"). */
  think(delegationId: null | string, content: string): void {
    const text = content.replace(/\s+/g, ' ').trim().slice(0, APPEND_CHAR_LIMIT)

    if (text) {
      this.send({
        content: text,
        delegation_id: delegationId,
        event_id: this.nextEventId('think'),
        type: 'session.thinking.append'
      })
    }
  }

  /** A result the voice should say aloud (paraphrased). Returns whether any
   *  chunk reached the data channel. */
  speak(delegationId: null | string, content: string): boolean {
    let sent = false

    for (const chunk of chunkForCommentary(content)) {
      sent =
        this.send({
          content: chunk,
          delegation_id: delegationId,
          event_id: this.nextEventId('say'),
          type: 'session.commentary.append'
        }) || sent
    }

    return sent
  }

  /**
   * A result that arrived OUTSIDE a delegation — an async subagent batch or a
   * background process finishing while the voice chat is open — so there is no
   * `delegation_id` to report it under. `session.commentary.append` with
   * `delegation_id: null` is the documented way for the application to steer a
   * live session (live-delegation, "Steer the live conversation from your
   * application"); the headline is spoken, the detail card rides a
   * `thinking.append` reference the voice may answer from but never reads
   * aloud on arrival.
   *
   * The caller owns the "no delegation in flight" gate: mid-delegation, the
   * turn's own settle path is what speaks.
   */
  announce(headline: string, details?: string): boolean {
    const text = headline.replace(/\s+/g, ' ').trim()

    if (!text) {
      return false
    }

    const sent = this.speak(null, text)

    if (details?.trim()) {
      this.reference(null, details)
    }

    return sent
  }

  /** Silent reference for later questions: `thinking.append` is never read aloud on arrival
   *  but the voice may answer from it. Keyed to the delegation that produced it. */
  reference(delegationId: null | string, content: string): void {
    for (const chunk of chunkForCommentary(content)) {
      this.send({
        content: `[reference, do not speak unless asked] ${chunk}`,
        delegation_id: delegationId,
        event_id: this.nextEventId('ref'),
        type: 'session.thinking.append'
      })
    }
  }

  /** Steer the live persona mid-conversation (session-wide). */
  instruct(content: string): void {
    const text = content.trim().slice(0, APPEND_CHAR_LIMIT)

    if (text) {
      this.send({
        content: text,
        delegation_id: null,
        event_id: this.nextEventId('instr'),
        type: 'session.instructions.append'
      })
    }
  }

  setMuted(muted: boolean): void {
    for (const track of this.microphone?.getAudioTracks() ?? []) {
      track.enabled = !muted
    }

    this.send({
      event_id: this.nextEventId(muted ? 'mute' : 'unmute'),
      type: muted ? 'session.input_audio.mute' : 'session.input_audio.unmute'
    })
  }

  /** Graceful close: ask for `session.closed`, tear down after it (or a timeout). */
  close(): void {
    if (this.finalized) {
      return
    }

    // The user hung up: the lease ends now, not when the vendor confirms.
    this.releaseLease()

    if (!this.send({ type: 'session.close' })) {
      this.finish('close_requested', null)

      return
    }

    this.closeTimer = window.setTimeout(() => this.finish('close_requested', null), CLOSE_TIMEOUT_MS)
  }

  /**
   * End the chat session's voice lease now, instead of leaving it to the 900 s
   * TTL. Best-effort and fail-open: a teardown during window unload (or with no
   * session named) must never delay or throw out of `finish()`.
   */
  private releaseLease(): void {
    if (!this.leaseOpened) {
      return
    }

    this.leaseOpened = false
    const sessionId = this.chatSession?.sessionId?.trim()
    const sessionKey = this.chatSession?.sessionKey?.trim()

    if (!sessionId && !sessionKey) {
      return
    }

    try {
      const request = hermesApi<{ closed: number; ok: boolean }>({
        ...ownerScoped(this.owner ?? undefined),
        body: {
          ...(sessionId ? { session_id: sessionId } : {}),
          ...(sessionKey ? { session_key: sessionKey } : {})
        },
        method: 'POST',
        path: '/api/audio/voice-live/session/close',
        // Idempotent and in-memory on the gateway: a short budget is enough,
        // and a failed call only means the lease lives out its TTL.
        timeoutMs: 5_000
      })

      void Promise.resolve(request).catch(() => undefined)
    } catch {
      // Never throw on unload: the TTL is the safety net.
    }
  }

  private finish(reason: string, usageSeconds: null | number): void {
    if (this.finalized) {
      return
    }

    this.finalized = true

    // The chat session's turns revert to MODE=text the moment the mic closes.
    this.releaseLease()

    if (this.closeTimer) {
      window.clearTimeout(this.closeTimer)
      this.closeTimer = null
    }

    if (this.speakingProbe) {
      window.clearInterval(this.speakingProbe)
      this.speakingProbe = null
    }

    this.analyser?.disconnect()
    void this.audioContext?.close().catch(() => undefined)
    this.microphone?.getTracks().forEach(track => track.stop())
    this.events?.close()
    this.peer?.close()
    this.audio.srcObject = null
    this.audio.pause()
    this.handlers.onClosed(reason, usageSeconds)
  }
}
