// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { en } from '@/i18n/en'
import { chunkForCommentary, toLiveHistory, type VoiceLiveHandlers } from '@/lib/voice-live'
import { $notifications, clearNotifications } from '@/store/notifications'

import {
  collectUtterance,
  delegationPrompt,
  MAX_SILENT_MS,
  PROGRESS_LABEL,
  useVoiceLiveConversation,
  WORKING_LINES
} from './use-voice-live-conversation'

// The live-voice toasts must not show machine strings — neither the wire close
// reasons (`connection_lost`, `closed`) nor the raw `DOMException` text a denied
// `getUserMedia` throws (#111987).
//
// The transport is the only seam in the live hook, so the fake session records
// the handlers it registers (tests drive the close/error paths directly) and
// lets `start` reject with exactly what the real `getUserMedia` would throw.
const transport = vi.hoisted(() => ({
  failure: null as unknown,
  handlers: [] as VoiceLiveHandlers[],
  sessions: [] as Array<{
    announce: ReturnType<typeof vi.fn>
    close: ReturnType<typeof vi.fn>
    reference: ReturnType<typeof vi.fn>
    speak: ReturnType<typeof vi.fn>
    think: ReturnType<typeof vi.fn>
  }>,
  // The chat session each constructed transport was told to lease.
  chatSessions: [] as Array<{ sessionId?: null | string } | null | undefined>
}))

vi.mock('@/lib/voice-live', async importOriginal => {
  const actual = (await importOriginal()) as Record<string, unknown>

  return {
    ...actual,
    VoiceLiveSession: class {
      announce = vi.fn()
      close = vi.fn()
      instruct = vi.fn()
      reference = vi.fn()
      setMuted = vi.fn()
      speak = vi.fn()
      think = vi.fn()

      constructor(handlers: VoiceLiveHandlers, _owner?: unknown, chatSession?: { sessionId?: null | string } | null) {
        transport.handlers.push(handlers)
        transport.chatSessions.push(chatSession)
        transport.sessions.push(this)
      }

      async start(): Promise<void> {
        if (transport.failure) {
          throw transport.failure
        }
      }
    }
  }
})

const voice = en.notifications.voice

function mountLive() {
  return renderHook(() =>
    useVoiceLiveConversation({
      busy: false,
      consumePendingResponse: vi.fn(),
      enabled: true,
      onSubmit: vi.fn(),
      pendingResponse: () => null,
      seedHistory: () => []
    })
  )
}

/** Mount, start, and hand back the handlers the started session registered. */
async function openSession(): Promise<VoiceLiveHandlers> {
  const hook = mountLive()

  await act(async () => {
    await hook.result.current.start()
  })

  return transport.handlers.at(-1) as VoiceLiveHandlers
}

/** Start a session whose transport fails the way the real one can. */
async function failedStart(failure: unknown): Promise<void> {
  transport.failure = failure
  const hook = mountLive()

  await act(async () => {
    await hook.result.current.start()
  })
}

function resetToasts() {
  clearNotifications()
  transport.failure = null
  transport.handlers.length = 0
  transport.chatSessions.length = 0
  transport.sessions.length = 0
}

describe('Voice-live toast copy', () => {
  beforeEach(resetToasts)
  afterEach(cleanup)

  it('names our own close reasons in copy and passes server-sent reasons through verbatim', async () => {
    let handlers = await openSession()

    act(() => {
      handlers.onClosed('connection_lost', 127)
    })

    expect($notifications.get()[0].title).toBe(voice.liveEnded)
    expect($notifications.get()[0].message).toBe(`${voice.liveEndedConnectionLost} (127s)`)

    cleanup()
    resetToasts()
    handlers = await openSession()

    act(() => {
      handlers.onClosed('quota_exhausted', 12)
    })

    // Server strings are unbounded: no mapping, no redaction claim.
    expect($notifications.get()[0].message).toBe('quota_exhausted (12s)')
  })

  it('maps a getUserMedia DOMException to the recorder mic copy and leaves non-mic failures alone', async () => {
    await failedStart(new DOMException('The request is not allowed by the user agent.', 'NotAllowedError'))

    expect($notifications.get()[0].title).toBe(voice.couldNotStartSession)
    expect($notifications.get()[0].message).toBe(voice.microphonePermissionDenied)

    cleanup()
    resetToasts()
    await failedStart(new Error('Missing local SDP offer'))

    expect($notifications.get()[0].message).toBe('Missing local SDP offer')
  })
})

describe('GPT-Live chat session lease', () => {
  beforeEach(resetToasts)
  afterEach(cleanup)

  it('hands the composer’s chat session to the transport, so create opens its lease', async () => {
    const hook = renderHook(() =>
      useVoiceLiveConversation({
        busy: false,
        consumePendingResponse: vi.fn(),
        enabled: true,
        onSubmit: vi.fn(),
        pendingResponse: () => null,
        seedHistory: () => [],
        sessionId: 'chat-7'
      })
    )

    await act(async () => {
      await hook.result.current.start()
    })

    expect(transport.chatSessions.at(-1)).toEqual({ sessionId: 'chat-7' })
  })

  it('closes the transport — and with it the lease — when the conversation ends or unmounts', async () => {
    const hook = renderHook(() =>
      useVoiceLiveConversation({
        busy: false,
        consumePendingResponse: vi.fn(),
        enabled: true,
        onSubmit: vi.fn(),
        pendingResponse: () => null,
        seedHistory: () => [],
        sessionId: 'chat-7'
      })
    )

    await act(async () => {
      await hook.result.current.start()
    })

    const session = transport.sessions.at(-1)!

    await act(async () => {
      await hook.result.current.end()
    })

    expect(session.close).toHaveBeenCalled()

    // Unmount is the other teardown path (a route change, the window closing).
    await act(async () => {
      await hook.result.current.start()
    })

    const second = transport.sessions.at(-1)!

    act(() => hook.unmount())

    expect(second.close).toHaveBeenCalled()
  })

  it('mounts without a session id: today’s behaviour, no lease named', async () => {
    await openSession()

    expect(transport.chatSessions.at(-1)).toEqual({ sessionId: null })
  })
})

describe('GPT-Live delegation → Hermes turn', () => {
  it('sends the latest user words as the turn and the exchange as model-only context', () => {
    // The delegation event carries no text: both are reconstructed from
    // transcript deltas, fragments of one speaker concatenated as received.
    const { context, prompt } = delegationPrompt([
      { endMs: 1000, speaker: 'assistant', startMs: 0, text: 'Hi, how ' },
      { endMs: 1500, speaker: 'assistant', startMs: 1000, text: 'can I help?' },
      { endMs: 2500, speaker: 'user', startMs: 1500, text: 'What is ' },
      { endMs: 3200, speaker: 'user', startMs: 2500, text: 'the weather in Paris?' }
    ])

    expect(prompt).toBe('What is the weather in Paris?')
    expect(context).toContain('Voice assistant: Hi, how can I help?')
    expect(context).toContain('User: What is the weather in Paris?')
  })

  it('splits a long reply into vendor-sized commentary appends on sentence boundaries', () => {
    const sentence = 'This is a sentence about the result. '
    const chunks = chunkForCommentary(sentence.repeat(80), 400)

    expect(chunks.length).toBeGreaterThan(1)
    expect(chunks.every(chunk => chunk.length <= 400)).toBe(true)
    expect(chunks.every(chunk => chunk.endsWith('.'))).toBe(true)
    expect(chunks.join(' ')).toBe(sentence.repeat(80).trim())
  })

  it('seeds the live session with the most recent text turns within budget', () => {
    const turns = Array.from({ length: 40 }, (_, index) => ({
      role: (index % 2 === 0 ? 'user' : 'assistant') as 'assistant' | 'user',
      text: `turn ${index}`
    }))

    const history = toLiveHistory(turns, 6)

    expect(history).toHaveLength(6)
    expect(history.at(-1)?.content[0]?.text).toBe('turn 39')
    expect(history[0]?.role).toBe('user')
    expect(history.find(m => m.role === 'assistant')?.content[0]?.type).toBe('output_text')
  })
})

// Reply contract (policy module 48): the reply is buffered and ONE directive is
// spoken on settle. "failed" is only an error or cut-off; a turn with no
// directive is "not confirmed"; the detail card never reaches the voice.
describe('GPT-Live reply contract', () => {
  const SETTLE_MS = 16_000

  type Reply = null | { id: string; interrupted?: boolean; pending: boolean; text: string }

  beforeEach(() => {
    resetToasts()
    vi.useFakeTimers()
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    resetToasts()
  })

  async function open(
    options: {
      busy?: boolean
      onSteer?: (text: string) => Promise<'queued' | 'steered' | false> | 'queued' | 'steered' | false
      onStopWord?: () => void
      onSubmit?: (text: string, voiceContext: string) => Promise<void> | void
      reply?: () => Reply
    } = {}
  ) {
    const reply = options.reply ?? (() => null)

    const hook = renderHook(
      ({ isBusy }: { isBusy: boolean }) =>
        useVoiceLiveConversation({
          busy: isBusy,
          consumePendingResponse: vi.fn(),
          enabled: true,
          onSteer: options.onSteer,
          onStopWord: options.onStopWord,
          onSubmit: options.onSubmit ?? vi.fn(),
          pendingResponse: reply,
          seedHistory: () => []
        }),
      { initialProps: { isBusy: options.busy ?? false } }
    )

    await act(async () => {
      await hook.result.current.start()
    })

    return {
      handlers: transport.handlers.at(-1) as VoiceLiveHandlers,
      hook,
      session: transport.sessions.at(-1)!
    }
  }

  const advance = (ms: number) =>
    act(async () => {
      vi.advanceTimersByTime(ms)
    })

  it('speaks only the directive on a done reply and keeps ids in the chat', async () => {
    let reply: Reply = null
    const { handlers, session } = await open({ reply: () => reply })

    act(() => handlers.onDelegation('del-ok', []))
    reply = {
      id: 'r1',
      pending: false,
      text: 'DONE: The refund is staged for your approval.\n---\nJourney 1285, order #48213, 9f3ab2c'
    }
    await advance(400)

    const said = session.speak.mock.calls.filter(([id]) => id === 'del-ok').map(([, text]) => text)

    expect(said).toEqual(['The refund is staged for your approval.'])
    expect(said.join(' ')).not.toMatch(/1285|48213|9f3ab2c/)
  })

  it('speaks nothing of a reply while it is still streaming, then one message on settle', async () => {
    let reply: Reply = null
    const { handlers, hook, session } = await open({ reply: () => reply })

    act(() => handlers.onDelegation('del-buf', []))
    await act(async () => hook.rerender({ isBusy: true }))
    reply = { id: 'r1', pending: true, text: 'DONE: First sentence. Second sentence. Third' }
    await advance(1_000)

    expect(session.speak).not.toHaveBeenCalled()

    reply = { id: 'r1', pending: false, text: 'DONE: First sentence. Second sentence.' }
    await act(async () => hook.rerender({ isBusy: false }))
    await advance(400)

    expect(session.speak).toHaveBeenCalledTimes(1)
    expect(session.speak).toHaveBeenCalledWith('del-buf', 'First sentence. Second sentence.')
  })

  it('never speaks raw text that has no directive, and says not confirmed', async () => {
    let reply: Reply = null
    const { handlers, session } = await open({ reply: () => reply })

    act(() => handlers.onDelegation('del-raw', []))
    reply = { id: 'r1', pending: false, text: 'I updated the order and it all went through fine.' }
    await advance(400)

    expect(session.speak).toHaveBeenCalledTimes(1)
    expect(session.speak).toHaveBeenCalledWith('del-raw', 'I could not confirm that.')
  })

  it('uses the last directive, so mid-turn narration never counts', async () => {
    let reply: Reply = null
    const { handlers, session } = await open({ reply: () => reply })

    act(() => handlers.onDelegation('del-last', []))
    reply = { id: 'r1', pending: false, text: 'DONE: wrong early guess.\n\nFAILED: The send did not go through.\n---\ndetail' }
    await advance(400)

    expect(session.speak).toHaveBeenCalledWith('del-last', 'The send did not go through.')
  })

  it('says not confirmed, not failed, when a tool-only turn settles with no reply', async () => {
    const { handlers, session } = await open()

    act(() => handlers.onDelegation('del-tool', []))
    await advance(SETTLE_MS)

    expect(session.speak).toHaveBeenCalledWith('del-tool', 'I could not confirm that.')
    expect(session.speak).not.toHaveBeenCalledWith('del-tool', 'That did not go through.')
  })

  it('says failed when the reply was cut off', async () => {
    let reply: Reply = null
    const { handlers, session } = await open({ reply: () => reply })

    act(() => handlers.onDelegation('del-cut', []))
    reply = { id: 'r1', interrupted: true, pending: false, text: 'DONE: partly writ' }
    await advance(400)

    expect(session.speak).toHaveBeenCalledWith('del-cut', 'That did not go through.')
  })

  it('says failed when the turn cannot be submitted', async () => {
    const { handlers, session } = await open({ onSubmit: () => Promise.reject(new Error('gateway down')) })

    act(() => handlers.onDelegation('del-err', []))
    await act(async () => {
      await Promise.resolve()
    })

    expect(session.speak).toHaveBeenCalledWith('del-err', 'That did not go through.')
  })

  it('speaks the working lines once each, keyed to the delegation, and stops at settle', async () => {
    let reply: Reply = null
    const { handlers, hook, session } = await open({ reply: () => reply })

    act(() => handlers.onDelegation('del-slow', []))
    await act(async () => hook.rerender({ isBusy: true }))
    await advance(WORKING_LINES[0].afterMs + 100)

    expect(session.speak).toHaveBeenCalledWith('del-slow', WORKING_LINES[0].text)

    await act(async () => hook.rerender({ isBusy: true }))
    await advance(WORKING_LINES[1].afterMs - WORKING_LINES[0].afterMs)

    expect(session.speak.mock.calls.filter(([, text]) => WORKING_LINES.some(l => l.text === text))).toHaveLength(2)

    reply = { id: 'r1', pending: false, text: 'DONE: Finished.' }
    await act(async () => hook.rerender({ isBusy: false }))
    await advance(MAX_SILENT_MS)

    expect(session.speak.mock.calls.filter(([, text]) => WORKING_LINES.some(l => l.text === text))).toHaveLength(2)
    expect(session.speak).toHaveBeenCalledWith('del-slow', 'Finished.')
    expect(session.speak).not.toHaveBeenCalledWith('del-slow', 'I could not confirm that.')
  })

  const isWorkingLine = ([, text]: unknown[]) => WORKING_LINES.some(l => l.text === text)

  it('never speaks working for a delegation nothing picked up: no signal ends as not confirmed', async () => {
    const { handlers, session } = await open()

    act(() => handlers.onDelegation('del-dead', []))
    await advance(WORKING_LINES[1].afterMs + 100)

    expect(session.speak.mock.calls.filter(isWorkingLine)).toHaveLength(0)

    await advance(SETTLE_MS)

    expect(session.speak.mock.calls.filter(isWorkingLine)).toHaveLength(0)
    expect(session.speak).toHaveBeenCalledWith('del-dead', 'I could not confirm that.')
  })

  it('never speaks working when the delegation crashes before starting', async () => {
    const { handlers, session } = await open({ onSubmit: () => Promise.reject(new Error('crash')) })

    act(() => handlers.onDelegation('del-crash', []))
    await advance(MAX_SILENT_MS)

    expect(session.speak.mock.calls.filter(isWorkingLine)).toHaveLength(0)
    expect(session.speak).toHaveBeenCalledWith('del-crash', 'That did not go through.')
  })

  it('counts the working wait from the progress signal, not from the send', async () => {
    const { handlers, hook, session } = await open()

    act(() => handlers.onDelegation('del-late', []))
    await advance(10_000)
    await act(async () => hook.rerender({ isBusy: true }))
    await advance(WORKING_LINES[0].afterMs - 1_000)

    expect(session.speak.mock.calls.filter(isWorkingLine)).toHaveLength(0)

    await advance(2_000)

    expect(session.speak).toHaveBeenCalledWith('del-late', WORKING_LINES[0].text)
  })

  it('sends the labelled progress event once, on the first real signal, and never before it', async () => {
    const { handlers, hook, session } = await open()
    const isProgress = ([, text]: unknown[]) => typeof text === 'string' && text.startsWith('[progress]')

    act(() => handlers.onDelegation('del-prog', []))
    await advance(10_000)

    expect(session.think.mock.calls.filter(isProgress)).toHaveLength(0)

    await act(async () => hook.rerender({ isBusy: true }))
    await act(async () => hook.rerender({ isBusy: true }))

    expect(session.think.mock.calls.filter(isProgress)).toHaveLength(1)
    expect(session.think).toHaveBeenCalledWith('del-prog', PROGRESS_LABEL)
  })

  it('never sends the progress label for a delegation nothing picked up', async () => {
    const { handlers, session } = await open()

    act(() => handlers.onDelegation('del-none', []))
    await advance(SETTLE_MS)

    expect(session.think.mock.calls.filter(([, text]) => typeof text === 'string' && text.startsWith('[progress]'))).toHaveLength(0)
  })

  it('caps the silence: a turn that never settles ends as not confirmed', async () => {
    const { handlers, hook, session } = await open()

    act(() => handlers.onDelegation('del-hang', []))
    await act(async () => hook.rerender({ isBusy: true }))
    await advance(MAX_SILENT_MS + 100)

    expect(session.speak).toHaveBeenCalledWith('del-hang', 'I could not confirm that.')
  })

  it('holds the tool-progress think until the automatic acknowledgement has had its turn', async () => {
    const hook = renderHook(() =>
      useVoiceLiveConversation({
        activeToolLabel: () => 'terminal',
        busy: false,
        consumePendingResponse: vi.fn(),
        enabled: true,
        onSubmit: vi.fn(),
        pendingResponse: () => null,
        seedHistory: () => []
      })
    )

    await act(async () => {
      await hook.result.current.start()
    })

    const handlers = transport.handlers.at(-1) as VoiceLiveHandlers
    const session = transport.sessions.at(-1) as { think: ReturnType<typeof vi.fn> }

    act(() => handlers.onDelegation('del-think', []))
    await advance(1_000)
    expect(session.think).not.toHaveBeenCalled()
    await advance(4_000)
    expect(session.think).toHaveBeenCalledWith('del-think', expect.stringContaining('terminal'))
  })

  it('steers a talk-over into the running turn and reports under the newest delegation', async () => {
    let reply: Reply = null
    const onSteer = vi.fn(async () => 'steered' as const)
    const { handlers, hook, session } = await open({ onSteer, reply: () => reply })

    act(() => handlers.onDelegation('del-first', [{ endMs: 1, speaker: 'user', startMs: 0, text: 'start the import' }]))
    await act(async () => hook.rerender({ isBusy: true }))
    act(() =>
      handlers.onDelegation('del-second', [
        { endMs: 1, speaker: 'user', startMs: 0, text: 'start the import' },
        { endMs: 2, speaker: 'assistant', startMs: 1, text: 'On it.' },
        { endMs: 3, speaker: 'user', startMs: 2, text: 'and skip the archive' }
      ])
    )
    await act(async () => {
      await Promise.resolve()
    })
    reply = { id: 'r1', pending: false, text: 'DONE: Imported, archive skipped.' }
    await act(async () => hook.rerender({ isBusy: false }))
    await advance(400)

    expect(onSteer).toHaveBeenCalledWith('and skip the archive')
    expect(session.speak).toHaveBeenCalledWith('del-second', 'Imported, archive skipped.')
    expect(session.speak).not.toHaveBeenCalledWith('del-first', expect.anything())
  })

  it('queues the words and says so when a steer cannot carry them', async () => {
    const onSteer = vi.fn(async () => 'queued' as const)
    const { handlers, hook, session } = await open({ onSteer })

    act(() => handlers.onDelegation('del-first', [{ endMs: 1, speaker: 'user', startMs: 0, text: 'start the import' }]))
    await act(async () => hook.rerender({ isBusy: true }))
    act(() => handlers.onDelegation('del-second', [{ endMs: 3, speaker: 'user', startMs: 2, text: 'skip archive' }]))
    await act(async () => {
      await Promise.resolve()
    })

    expect(session.speak).toHaveBeenCalledWith(
      'del-second',
      'That request is queued for right after the one already running.'
    )
  })

  it('keeps the detail card as a silent reference and speaks it only on a details request', async () => {
    let reply: Reply = null
    const onSubmit = vi.fn()
    const { handlers, hook, session } = await open({ onSubmit, reply: () => reply })

    act(() => handlers.onDelegation('del-a', [{ endMs: 1, speaker: 'user', startMs: 0, text: 'quote total' }]))
    reply = { id: 'r1', pending: false, text: 'DONE: The Taylor ISD quote is ready.\n---\nTotal $4,812.50 on proposal 585, card t_54aa843d' }
    await advance(400)

    expect(session.speak).toHaveBeenCalledTimes(1)
    expect(session.speak).toHaveBeenCalledWith('del-a', 'The Taylor ISD quote is ready.')
    expect(session.reference).toHaveBeenCalledWith('del-a', expect.stringContaining('$4,812.50'))

    reply = null
    act(() => handlers.onDelegation('del-b', [{ endMs: 2, speaker: 'user', startMs: 1, text: 'details' }]))
    expect(onSubmit).toHaveBeenCalledTimes(1)
    const detailSpeech = session.speak.mock.calls.filter(([id]) => id === 'del-b').map(([, text]) => text).join(' ')
    expect(detailSpeech).toContain('4,812.50')
    expect(detailSpeech).not.toMatch(/585|t_54aa843d/)
    await act(async () => hook.rerender({ isBusy: false }))
  })

  it('does not speak an older result\'s details after a turn that failed', async () => {
    let reply: Reply = null
    const { handlers, hook, session } = await open({ reply: () => reply })

    act(() => handlers.onDelegation('del-a', [{ endMs: 1, speaker: 'user', startMs: 0, text: 'quote total' }]))
    reply = { id: 'r1', pending: false, text: 'DONE: The quote is ready.\n---\nTotal $4,812.50' }
    await advance(400)

    reply = null
    act(() => handlers.onDelegation('del-b', [{ endMs: 3, speaker: 'user', startMs: 2, text: 'next one' }]))
    reply = { id: 'r2', interrupted: true, pending: false, text: 'DONE: partly writ' }
    await advance(400)

    reply = null
    act(() => handlers.onDelegation('del-c', [{ endMs: 5, speaker: 'user', startMs: 4, text: 'details' }]))
    const detailSpeech = session.speak.mock.calls.filter(([id]) => id === 'del-c').map(([, text]) => text).join(' ')
    expect(detailSpeech).not.toContain('4,812')
    await act(async () => hook.rerender({ isBusy: false }))
  })

  it('treats a murmur while work runs as no turn: no steer, no speech', async () => {
    const onSteer = vi.fn(async () => 'steered' as const)
    const { handlers, hook, session } = await open({ onSteer })

    act(() => handlers.onDelegation('del-first', [{ endMs: 1, speaker: 'user', startMs: 0, text: 'start the import' }]))
    await act(async () => hook.rerender({ isBusy: true }))
    session.speak.mockClear()

    for (const text of ['Mm', 'Got it', 'uh', 'journeys', 'yeah okay']) {
      act(() => handlers.onDelegation(`del-${text}`, [{ endMs: 3, speaker: 'user', startMs: 2, text }]))
    }

    await act(async () => {
      await Promise.resolve()
    })

    expect(onSteer).not.toHaveBeenCalled()
    expect(session.speak).not.toHaveBeenCalled()
    expect(session.think).toHaveBeenCalledWith('del-Mm', expect.stringContaining('Say nothing'))
  })

  it('never speaks a label, an id, or a progress claim next to a result', async () => {
    let reply: Reply = null
    const { handlers, session } = await open({ reply: () => reply })

    act(() => handlers.onDelegation('del-c', []))
    reply = {
      id: 'r1',
      pending: false,
      text: 'DONE: Hermes is working, not done yet. Filed: 1677 as card 584 for the nudge build.\n---\nt_54aa843d'
    }
    await advance(400)

    const said = session.speak.mock.calls.map(([, text]) => String(text)).join(' ')
    expect(said).not.toMatch(/DONE|not done yet|1677|584|t_54aa843d/i)
    expect(said).toContain('nudge build')
  })

  it('still ends the conversation on a spoken stop word while a turn is running', async () => {
    const onStopWord = vi.fn()
    const { handlers, hook } = await open({ onStopWord })

    act(() => handlers.onDelegation('del-first', [{ endMs: 1, speaker: 'user', startMs: 0, text: 'start the import' }]))
    await act(async () => hook.rerender({ isBusy: true }))
    act(() => handlers.onDelegation('del-stop', [{ endMs: 2, speaker: 'user', startMs: 1, text: 'stop' }]))

    expect(onStopWord).toHaveBeenCalledTimes(1)
    expect(hook.result.current.status).toBe('idle')
  })
})

// Bug 2: the submitted prompt was the LAST fragment run only, so a thought
// split around a backchannel ("Please dispatch a subagent" / "Mm-hmm." /
// "to wire the full package") submitted as its second half alone.
describe('GPT-Live request text: every utterance of the one request', () => {
  const said = (speaker: 'assistant' | 'user', text: string, startMs: number, endMs: number) => ({
    endMs,
    speaker,
    startMs,
    text
  })

  it('joins a request split around a backchannel and drops the murmur', () => {
    expect(
      collectUtterance([
        said('user', 'Please dispatch a subagent', 0, 1_000),
        said('assistant', 'Mm-hmm.', 1_000, 1_500),
        said('user', 'to wire the full package', 1_500, 2_500)
      ])
    ).toBe('Please dispatch a subagent to wire the full package')
  })

  it('bridges a mouth-noise caption as if nothing was said', () => {
    expect(
      collectUtterance([
        said('user', 'Production still looks stale', 0, 1_000),
        said('assistant', '[mouth noise]', 1_000, 1_500),
        said('user', 'so redeploy the worker', 1_500, 2_500)
      ])
    ).toBe('Production still looks stale so redeploy the worker')
  })

  it('stops at the voice assistant’s last real answer, so an earlier request stays out', () => {
    expect(
      collectUtterance([
        said('user', 'what is the total', 0, 1_000),
        said('assistant', 'The total is four thousand dollars.', 1_000, 2_000),
        said('user', 'now push it to production', 2_000, 3_000)
      ])
    ).toBe('now push it to production')
  })

  it('does not stutter when the vendor re-sends an overlap', () => {
    expect(
      collectUtterance([
        said('user', 'wire the full package', 0, 1_000),
        said('user', 'the full package and the tests', 1_000, 2_000)
      ])
    ).toBe('wire the full package and the tests')

    expect(
      collectUtterance([said('user', 'send it now', 0, 1_000), said('user', 'send it now', 1_000, 2_000)])
    ).toBe('send it now')
  })

  it('keeps a short steer, which is a request even at one word', () => {
    expect(collectUtterance([said('user', 'wait', 0, 1_000)])).toBe('wait')
  })

  it('falls back to the last thing said when the window holds nothing speakable', () => {
    const { prompt } = delegationPrompt([said('user', 'Mm-hmm.', 0, 1_000)])

    expect(prompt).toBe('Mm-hmm.')
  })
})

// Bug 1: a result that arrives while the voice chat is open but no delegation is
// waiting on it (async subagent batch, background process) used to land in text
// chat in silence.
describe('GPT-Live announcement of a result nobody delegated', () => {
  type Reply = null | { id: string; interrupted?: boolean; pending: boolean; text: string }

  beforeEach(() => {
    resetToasts()
    vi.useFakeTimers()
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    resetToasts()
  })

  /** The composer's reply seam as the hook sees it: the newest unspoken turn, and
   *  a consume that claims it. `keep` models a stale reader that hands the same
   *  turn back on every poll. */
  function replyStore(initial: Reply, keep = false) {
    let current = initial
    const consumed: string[] = []

    return {
      consumed,
      consumePendingResponse: () => {
        if (current) {
          consumed.push(current.id)
        }

        if (!keep) {
          current = null
        }
      },
      pendingResponse: () => current,
      set: (next: Reply) => {
        current = next
      }
    }
  }

  async function open(options: {
    onSubmit?: (text: string, voiceContext: string) => Promise<void> | void
    store: ReturnType<typeof replyStore>
  }) {
    const hook = renderHook(() =>
      useVoiceLiveConversation({
        busy: false,
        consumePendingResponse: options.store.consumePendingResponse,
        enabled: true,
        onSubmit: options.onSubmit ?? vi.fn(),
        pendingResponse: options.store.pendingResponse,
        seedHistory: () => []
      })
    )

    await act(async () => {
      await hook.result.current.start()
    })

    return {
      handlers: transport.handlers.at(-1) as VoiceLiveHandlers,
      hook,
      session: transport.sessions.at(-1)!
    }
  }

  const advance = (ms: number) =>
    act(async () => {
      vi.advanceTimersByTime(ms)
    })

  const said = (speaker: 'assistant' | 'user', text: string, startMs: number, endMs: number) => ({
    endMs,
    speaker,
    startMs,
    text
  })

  it('submits every utterance of a split request, not just the last fragment', async () => {
    const onSubmit = vi.fn()
    const { handlers } = await open({ onSubmit, store: replyStore(null) })

    act(() =>
      handlers.onDelegation('del-split', [
        said('user', 'Please dispatch a subagent', 0, 1_000),
        said('assistant', 'Mm-hmm.', 1_000, 1_500),
        said('user', 'to wire the full package', 1_500, 2_500)
      ])
    )

    expect(onSubmit).toHaveBeenCalledTimes(1)
    expect(onSubmit).toHaveBeenCalledWith(
      'Please dispatch a subagent to wire the full package',
      expect.stringContaining('User: Please dispatch a subagent')
    )
  })

  it('does not re-submit words the previous delegation already took', async () => {
    const onSubmit = vi.fn()
    const store = replyStore(null)
    const { handlers } = await open({ onSubmit, store })

    const first = [said('user', 'dispatch the package', 0, 1_000)]
    act(() => handlers.onDelegation('del-1', first, first))

    store.set({ id: 'r1', pending: false, text: 'DONE: Dispatched.' })
    await advance(400)
    store.set(null)

    // The session floors the next window at the previous delegation, so the
    // first request's words are not in it — only the answer and the new words.
    const context = [
      ...first,
      said('assistant', 'Done, the package is wired.', 1_000, 2_000),
      said('user', 'now run the tests', 2_000, 3_000)
    ]

    act(() => handlers.onDelegation('del-2', context, context.slice(1)))

    expect(onSubmit).toHaveBeenCalledTimes(2)
    expect(onSubmit).toHaveBeenLastCalledWith('now run the tests', expect.stringContaining('User: dispatch the package'))
  })

  it('speaks a result nobody asked for, once the voice chat is open', async () => {
    const store = replyStore(null)
    const { session } = await open({ store })

    store.set({
      id: 'r-bg',
      pending: false,
      text: 'DONE: Both subagents finished — the package is wired.\n---\n4 files, 12 tests'
    })
    await advance(600)

    expect(session.announce).toHaveBeenCalledTimes(1)
    expect(session.announce).toHaveBeenCalledWith('Both subagents finished — the package is wired.', '4 files, 12 tests')
    // Not a delegation result: nothing rides the delegation channel, and the
    // "not confirmed" settle path never runs for it.
    expect(session.speak).not.toHaveBeenCalled()
    expect(store.consumed).toEqual(['r-bg'])
  })

  it('never announces the same message twice, even when the reader hands it back', async () => {
    const store = replyStore(null, true)
    const { session } = await open({ store })

    store.set({ id: 'r-bg', pending: false, text: 'Two subagents finished the wire-up.' })
    await advance(2_000)

    expect(session.announce).toHaveBeenCalledTimes(1)
  })

  it('stays quiet for the reply that was already on screen when the chat opened', async () => {
    const store = replyStore({ id: 'r-old', pending: false, text: 'DONE: Old news.' })
    const { session } = await open({ store })

    await advance(1_000)

    expect(session.announce).not.toHaveBeenCalled()
  })

  it('does not announce a turn that is still streaming', async () => {
    const store = replyStore(null)
    const { session } = await open({ store })

    store.set({ id: 'r-live', pending: true, text: 'Subagent one is ' })
    await advance(1_000)

    expect(session.announce).not.toHaveBeenCalled()

    store.set({ id: 'r-live', pending: false, text: 'Subagent one is done. It wrote the tests.' })
    await advance(600)

    expect(session.announce).toHaveBeenCalledTimes(1)
    expect(session.announce).toHaveBeenCalledWith('Subagent one is done. It wrote the tests.', undefined)
  })

  it('speaks a plain completion as a short headline with no markdown, table or id in it', async () => {
    const store = replyStore(null)
    const { session } = await open({ store })

    store.set({
      id: 'r-md',
      pending: false,
      text: '## Two subagents finished\n\n| Task | Result |\n| --- | --- |\n| wire | ok |\n\nThey wrote the tests and pushed the branch.'
    })
    await advance(600)

    const [headline] = session.announce.mock.calls[0] as [string]

    expect(headline).toContain('Two subagents finished')
    expect(headline).not.toMatch(/[|#]/)
  })

  it('leaves the speaking to the delegation while one is in flight', async () => {
    const store = replyStore(null)
    const { handlers, session } = await open({ store })

    act(() => handlers.onDelegation('del-x', [said('user', 'do it', 0, 1_000)]))
    store.set({ id: 'r1', pending: false, text: 'DONE: Done it.' })
    await advance(600)

    expect(session.announce).not.toHaveBeenCalled()
    expect(session.speak).toHaveBeenCalledWith('del-x', 'Done it.')
  })
})

