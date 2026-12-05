// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'

import { type LiveTranscriptFragment, type VoiceLiveHandlers, VoiceLiveSession } from './voice-live'

// Bug 1 / Bug 2 transport contracts:
// - a result nobody delegated (`announce`) rides `session.commentary.append`
//   with `delegation_id: null` — the documented way for the app to steer a live
//   session — and its detail card rides a silent `thinking.append` reference;
// - the delegation event hands over only what was said SINCE the last
//   delegation fired, so a new request never re-carries old words.

function installApi() {
  const api = vi.fn(async (_request: unknown) => ({
    ok: true,
    session: { id: 's1' },
    transport: { sdp: 'answer', type: 'answer' }
  }))

  Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: { api } })

  return api
}

/** Enough of RTCPeerConnection/getUserMedia for `start()`, plus a way to feed
 *  the client vendor events back through the `oai-events` channel. */
function installWebRTC(): { receive: (event: Record<string, unknown>) => void; sent: Array<Record<string, unknown>> } {
  const sent: Array<Record<string, unknown>> = []
  let onMessage: ((event: { data: string }) => void) | null = null

  const channel = {
    addEventListener: (type: string, handler: (event: { data: string }) => void) => {
      if (type === 'message') {
        onMessage = handler
      }
    },
    close: () => undefined,
    readyState: 'open' as const,
    send: (data: string) => sent.push(JSON.parse(data) as Record<string, unknown>)
  }

  const PeerConnection = class {
    addEventListener = () => undefined
    close = () => undefined
    connectionState = 'new'
    createDataChannel = () => channel
    createOffer = async () => ({})
    iceGatheringState = 'complete'
    localDescription = { sdp: 'v=0\r\n' }
    setLocalDescription = async () => undefined
    setRemoteDescription = async () => undefined
  }

  Object.defineProperty(globalThis, 'RTCPeerConnection', { configurable: true, value: PeerConnection })
  Object.defineProperty(window.navigator, 'mediaDevices', {
    configurable: true,
    value: {
      // `finish()` stops every track: getTracks() must exist, as on a real stream.
      getUserMedia: async () => ({ getAudioTracks: () => [], getTracks: () => [] })
    }
  })

  return {
    receive: event => onMessage?.({ data: JSON.stringify(event) }),
    sent
  }
}

function recorder() {
  const delegations: Array<{ id: string; context: LiveTranscriptFragment[]; utterance?: LiveTranscriptFragment[] }> = []

  const handlers: VoiceLiveHandlers = {
    onClosed: () => undefined,
    onDelegation: (id, context, utterance) => delegations.push({ context, id, utterance }),
    onError: () => undefined
  }

  return { delegations, handlers }
}

const fragment = (speaker: 'assistant' | 'user', text: string, startMs: number, endMs: number) => ({
  delta: text,
  end_ms: endMs,
  start_ms: startMs,
  type: speaker === 'user' ? 'session.input_transcript.delta' : 'session.output_transcript.delta'
})

afterEach(() => {
  Reflect.deleteProperty(window, 'hermesDesktop')
  Reflect.deleteProperty(globalThis, 'RTCPeerConnection')
  Reflect.deleteProperty(window.navigator, 'mediaDevices')
})

describe('GPT-Live proactive announcement', () => {
  it('says a result nobody delegated as session-scoped commentary and keeps the detail silent', async () => {
    installApi()
    const { sent } = installWebRTC()
    const { handlers } = recorder()

    const session = new VoiceLiveSession(handlers)
    await session.start([])

    const ok = session.announce('Two subagents finished the wire-up.', '4 files changed, 12 tests added.')

    expect(ok).toBe(true)
    expect(sent).toHaveLength(2)
    expect(sent[0]).toMatchObject({
      content: 'Two subagents finished the wire-up.',
      delegation_id: null,
      type: 'session.commentary.append'
    })
    expect(sent[1]).toMatchObject({
      content: '[reference, do not speak unless asked] 4 files changed, 12 tests added.',
      delegation_id: null,
      type: 'session.thinking.append'
    })
  })

  it('says nothing (and sends nothing) for an empty headline', async () => {
    installApi()
    const { sent } = installWebRTC()

    const session = new VoiceLiveSession(recorder().handlers)
    await session.start([])

    expect(session.announce('   ')).toBe(false)
    expect(sent).toEqual([])
  })

  it('declares the live connection as optional session metadata', async () => {
    const api = installApi()
    installWebRTC()

    const session = new VoiceLiveSession(recorder().handlers)
    await session.start([])

    const body = (api.mock.calls[0][0] as { body: Record<string, unknown> }).body

    // `prompt.submit` refuses unknown params, so this request is the one place
    // Desktop can declare it; the model ignores fields it does not know.
    expect(body.voice_active).toBe(true)
  })
})

describe('GPT-Live chat session voice lease', () => {
  // A live voice session is a lease on the CHAT session: the gateway stamps a
  // background completion MODE=voice only while it is open. Naming the session
  // at create makes that true from the first second (not from the first
  // delegation), and the close call ends it on hang-up instead of at the TTL.

  it('names the chat session on the create request, so the lease opens immediately', async () => {
    const api = installApi()
    installWebRTC()

    const session = new VoiceLiveSession(recorder().handlers, null, { sessionId: 'chat-1' })
    await session.start([])

    const body = (api.mock.calls[0][0] as { body: Record<string, unknown> }).body

    expect(body.session_id).toBe('chat-1')
    expect(body.voice_active).toBe(true)
  })

  it('sends no session id when the caller names none, so an old client is unchanged', async () => {
    const api = installApi()
    installWebRTC()

    const session = new VoiceLiveSession(recorder().handlers)
    await session.start([])

    const body = (api.mock.calls[0][0] as { body: Record<string, unknown> }).body

    expect(body).not.toHaveProperty('session_id')
    expect(body.voice_active).toBe(true)
  })

  it('closes the lease the moment the user hangs up', async () => {
    const api = installApi()
    const { receive } = installWebRTC()

    const session = new VoiceLiveSession(recorder().handlers, null, { sessionId: 'chat-1' })
    await session.start([])

    session.close()
    receive({ reason: 'closed', type: 'session.closed' })

    const close = api.mock.calls.at(-1)?.[0] as { body: unknown; method: string; path: string }

    expect(close.path).toBe('/api/audio/voice-live/session/close')
    expect(close.method).toBe('POST')
    expect(close.body).toEqual({ session_id: 'chat-1' })
  })

  it('closes the lease when the transport drops without a hang-up', async () => {
    const api = installApi()
    const { receive } = installWebRTC()

    const session = new VoiceLiveSession(recorder().handlers, null, { sessionId: 'chat-1' })
    await session.start([])

    // The vendor session ended on its side (quota, idle, an error): the lease
    // must not survive it for the rest of the TTL.
    receive({ reason: 'quota_exhausted', type: 'session.closed' })

    const close = api.mock.calls.at(-1)?.[0] as { body: unknown; path: string }

    expect(close.path).toBe('/api/audio/voice-live/session/close')
    expect(close.body).toEqual({ session_id: 'chat-1' })
  })

  it('releases once, and never throws, when the close call fails', async () => {
    const api = installApi()
    const { receive } = installWebRTC()

    const session = new VoiceLiveSession(recorder().handlers, null, { sessionId: 'chat-1' })
    await session.start([])

    api.mockRejectedValueOnce(new Error('gateway gone'))

    expect(() => {
      session.close()
      receive({ reason: 'closed', type: 'session.closed' })
    }).not.toThrow()

    const closes = api.mock.calls.filter(
      ([request]) => (request as { path: string }).path === '/api/audio/voice-live/session/close'
    )

    // close() releases, then finish() must not send a second close.
    expect(closes).toHaveLength(1)
  })
})

describe('GPT-Live delegation utterance window', () => {
  it('hands the first delegation everything said, and the next only what is new', async () => {
    installApi()
    const { receive } = installWebRTC()
    const { delegations, handlers } = recorder()

    const session = new VoiceLiveSession(handlers)
    await session.start([])

    receive(fragment('user', 'Please dispatch a subagent', 0, 1_000))
    receive(fragment('assistant', 'Mm-hmm.', 1_000, 1_500))
    receive(fragment('user', 'to wire the full package', 1_500, 2_500))
    receive({ delegation: { id: 'del-1', target: 'client', type: 'session.delegation.created' }, type: 'session.delegation.created' })

    expect(delegations[0].utterance?.map(part => part.text)).toEqual([
      'Please dispatch a subagent',
      'Mm-hmm.',
      'to wire the full package'
    ])

    receive(fragment('assistant', 'Done, the package is wired.', 2_500, 3_500))
    receive(fragment('user', 'now run the tests', 3_500, 4_500))
    receive({ delegation: { id: 'del-2', target: 'client', type: 'session.delegation.created' }, type: 'session.delegation.created' })

    // The window starts after the previous delegation: no old request words.
    // (It still holds the assistant's answer, which the hook uses as the
    // boundary between one request and the next.)
    expect(delegations[1].utterance?.map(part => part.text)).toEqual(['Done, the package is wired.', 'now run the tests'])
    expect(delegations[1].utterance?.some(part => part.text === 'Please dispatch a subagent')).toBe(false)
    // The context window still carries the whole exchange.
    expect(delegations[1].context.map(part => part.text)).toContain('Please dispatch a subagent')
  })
})
