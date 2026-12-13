import { createContext, use, useEffect, useState, type ReactNode } from 'react'
import { useQueryClient, type QueryClient } from '@tanstack/react-query'
import { getChat, stopChat } from '../api/chats'
import { ApiError } from '../api/client'
import { SseIdle, streamSse } from '../api/sse'
import type {
  ErrorFrame,
  MessageIn,
  MessageOut,
  NoticeCode,
  NoticeOut,
  RegenerateIn,
  ResultOut,
  StartFrame,
  StepOut,
} from '../api/types'
import { chatKey, chatsKey } from './useChats'

/** The answer being written, as its frames have built it so far. */
export interface DraftAnswer {
  text: string
  steps: StepOut[]
  results: ResultOut[]
  error: ErrorFrame['code'] | null
  /** What the server said about the answer besides its text. A frame's notice is added once (by its code
   *  and its file); a continue starts with the stored answer's, as they are, which may hold equal ones. */
  notices: NoticeOut[]
  /** The answer's reasoning switch: until its first token, the model is thinking. */
  reasoning: boolean
  /** Whether the server is summarising earlier turns, before the answer begins. */
  summarising: boolean
}

/** Why the last answer ended early (`answer`, an `error` frame or a stream cut
 *  off before the server took it; `lost`, a stream cut off after it did, its
 *  answer shown as the server stored it), or never started (`request`); kept in
 *  view until the next one. What an answer says about itself is not kept here:
 *  the stored answer carries it. */
export type StreamFailure =
  | { kind: 'answer'; code: ErrorFrame['code'] }
  | { kind: 'lost' }
  | { kind: 'request'; error: unknown }

/** The message being sent, as its bubble shows it: its text and the files it binds. */
export type PendingMessage = Pick<MessageOut, 'content' | 'attachments'>

/** The rows the server stored for the answer being written, from its `start` frame. */
export interface StoredTurn {
  answerId: string
  /** The message sent; null for a regenerate or a continue. */
  questionId: string | null
}

/** A chat's answer as the view shows it. */
export interface StreamState {
  streaming: boolean
  draft: DraftAnswer | null
  /** The message being sent, until the chat is read again; null for a regenerate. */
  pendingUser: PendingMessage | null
  /** The rows the turn stored, which a read of the chat lists while it streams; the view
   *  shows the draft and `pendingUser` in their place. Null until `start` has come. */
  stored: StoredTurn | null
  failure: StreamFailure | null
}

export const IDLE: StreamState = {
  streaming: false,
  draft: null,
  pendingUser: null,
  stored: null,
  failure: null,
}

/** How long a stream may go without a byte (the server sends a keep-alive every 15 s) before it is given up. */
export const STREAM_IDLE_MS = 60_000
/** How long a stream cut off after the server took it waits for its answer to be stored: past a tool call in
 *  flight (workbench's 150 s), which the server lets finish. */
export const SETTLE_MS = 180_000
/** The waits between two reads of a chat whose answer is not stored yet; the last repeats. */
const SETTLE_WAITS_MS: readonly number[] = [1_000, 2_000, 4_000, 5_000]

const ERROR_CODES: ReadonlySet<string> = new Set<ErrorFrame['code']>([
  'model',
  'audit',
  'internal',
  'context',
  'not_stored',
])
const NOTICE_CODES: ReadonlySet<string> = new Set<NoticeCode>([
  'answer_cut',
  'document_partial',
  'document_unread',
  'images_dropped',
  'context_trimmed',
  'context_thinned',
  'reasoning_no_room',
  'tools_unavailable',
])

/** Whether two notices say the same: one code, and for a document notice one file. */
function sameNotice(a: NoticeOut, b: NoticeOut): boolean {
  return a.code === b.code && (a.file_id ?? null) === (b.file_id ?? null)
}

/** The draft with one frame applied: a token appends, a step is upserted by
 *  its id (`running`, then `ok` or `error`), a result appends, a notice is
 *  added once (by its code and its file), an error sets its code. */
function applyFrame(draft: DraftAnswer, event: string, data: unknown): DraftAnswer {
  switch (event) {
    case 'token': {
      const text = (data as { text?: unknown } | null)?.text
      return typeof text === 'string' ? { ...draft, text: draft.text + text } : draft
    }
    case 'step': {
      const step = data as StepOut
      const known = draft.steps.some((s) => s.id === step.id)
      return { ...draft, steps: known ? draft.steps.map((s) => (s.id === step.id ? step : s)) : [...draft.steps, step] }
    }
    case 'result':
      return { ...draft, results: [...draft.results, data as ResultOut] }
    case 'notice': {
      // A code this app does not know is not this app's to say.
      const notice = data as NoticeOut | null
      if (typeof notice?.code !== 'string' || !NOTICE_CODES.has(notice.code)) return draft
      if (draft.notices.some((known) => sameNotice(known, notice))) return draft
      return { ...draft, notices: [...draft.notices, notice] }
    }
    case 'status': {
      const state = (data as { state?: unknown } | null)?.state
      if (state !== 'summarising' && state !== 'answering') return draft
      return { ...draft, summarising: state === 'summarising' }
    }
    case 'error': {
      const code = (data as { code?: unknown } | null)?.code
      return { ...draft, error: typeof code === 'string' && ERROR_CODES.has(code) ? (code as ErrorFrame['code']) : 'internal' }
    }
    default:
      return draft
  }
}

/** A stream being written: what the view shows, and its connection. */
interface Live {
  state: StreamState
  controller: AbortController
}

/**
 * The app's chat streams, one per chat at most, held apart from the open
 * chat's view: leaving a chat, or starting a new one, only detaches its view,
 * and the answer keeps being written; returning shows the live draft.
 *
 * Once `final` has come, the chat and the list are read again (the answer is
 * stored, the chat has moved up the list), then the stream drops out and the
 * stored messages take the draft's place, each answer with the notices the
 * server stored with it. Why an answer ended early stays with its chat until
 * the next one starts. The stop asks the server; a stream ends without one when
 * the app goes away (a closed tab), which the server takes as a stop, or when
 * it stays silent for `STREAM_IDLE_MS`.
 */
export class ChatStreams {
  private readonly live = new Map<string, Live>()
  private readonly ended = new Map<string, StreamState>()
  private readonly listeners = new Map<string, Set<() => void>>()
  private readonly qc: QueryClient

  constructor(qc: QueryClient) {
    this.qc = qc
  }

  /** The chat's state: its stream, or how its last one ended; null when there is nothing to show. */
  get(chatId: string): StreamState | null {
    return this.live.get(chatId)?.state ?? this.ended.get(chatId) ?? null
  }

  /** The chats whose answer is being written. */
  running(): string[] {
    return [...this.live.keys()]
  }

  /** Call `listener` whenever the chat's state changes; returns the unsubscribe. */
  subscribe(chatId: string, listener: () => void): () => void {
    const set = this.listeners.get(chatId) ?? new Set()
    set.add(listener)
    this.listeners.set(chatId, set)
    return () => {
      set.delete(listener)
      if (set.size === 0) this.listeners.delete(chatId)
    }
  }

  private emit(chatId: string) {
    this.listeners.get(chatId)?.forEach((listener) => listener())
  }

  /**
   * Send a message, regenerate, or continue a cut answer, and read the answer's
   * frames into its draft.
   *
   * A continue goes on with `base`, the stored answer: its draft starts as that
   * answer (its text, steps, results and notices, except that it was cut) and
   * the tokens append to it. The view shows the draft in the answer's place, as
   * it does for a regenerate.
   *
   * @param base - The answer a continue goes on with; required for `continue`.
   * @returns null while the chat already streams; false when the server
   *   refused the request with an error status, so nothing was stored; true
   *   once it was taken, also when its answer ended early.
   */
  async start(
    chatId: string,
    route: 'messages' | 'regenerate' | 'continue',
    body: MessageIn | RegenerateIn | Record<string, never>,
    pendingUser: PendingMessage | null,
    base?: MessageOut,
  ): Promise<boolean | null> {
    if (this.live.has(chatId)) return null
    // The answer a continue goes on with; none for a send or a regenerate.
    const onward = route === 'continue' ? base : undefined
    if (route === 'continue' && onward === undefined) throw new Error('A continue needs the answer it goes on with')
    const controller = new AbortController()
    let draft: DraftAnswer = onward
      ? {
          text: onward.content,
          steps: onward.steps,
          results: onward.results,
          // It is cut no longer once it goes on; the round ends by telling so again if it is.
          notices: (onward.notices ?? []).filter((notice) => notice.code !== 'answer_cut'),
          reasoning: false,
          summarising: false,
          error: null,
        }
      : { text: '', steps: [], results: [], error: null, notices: [], reasoning: 'reasoning' in body && body.reasoning === true, summarising: false }
    const entry: Live = { controller, state: { ...IDLE, streaming: true, draft, pendingUser } }
    this.live.set(chatId, entry)
    this.ended.delete(chatId)
    this.emit(chatId)

    let failure: StreamFailure | null = null
    let finished = false
    try {
      const path = onward
        ? `/chats/${encodeURIComponent(chatId)}/messages/${encodeURIComponent(onward.id)}/continue`
        : `/chats/${encodeURIComponent(chatId)}/${route}`
      const frames = streamSse(path, body, controller.signal, STREAM_IDLE_MS)
      for await (const { event, data } of frames) {
        // `final` is always last; nothing after it counts.
        if (finished) continue
        if (event === 'final') {
          finished = true
          continue
        }
        if (event === 'start') {
          const { message_id, user_message_id } = data as StartFrame
          entry.state = { ...entry.state, stored: { answerId: message_id, questionId: user_message_id } }
          this.emit(chatId)
          continue
        }
        draft = applyFrame(draft, event, data)
        entry.state = { ...entry.state, draft }
        this.emit(chatId)
      }
      if (!finished) failure = { kind: 'answer', code: 'internal' }
    } catch (error) {
      if (error instanceof SseIdle) {
        // Silent past the keep-alive: given up as a stream cut off; the server stops it when the connection goes.
        controller.abort()
        failure = { kind: 'answer', code: 'internal' }
      } else if (!controller.signal.aborted) failure = { kind: 'request', error }
    }
    if (draft.error) failure = { kind: 'answer', code: draft.error }
    // Refused with a status, never begun: a cut connection may have been taken.
    const taken = !(failure?.kind === 'request' && failure.error instanceof ApiError)
    // Cut off after the server took the answer (`start` came): its turn runs on there, and stores the answer
    // only as it ends; the draft stays in view, the chat busy, until it has.
    if (!finished && taken && entry.state.stored !== null) {
      if (!draft.error) failure = { kind: 'lost' }
      await this.settle(chatId)
    }

    // What the server stored, even of an answer cut short: the chat with its
    // messages, and the list, which a new answer or a regenerate reorders.
    await Promise.all([
      this.qc.invalidateQueries({ queryKey: chatKey(chatId) }),
      this.qc.invalidateQueries({ queryKey: chatsKey }),
    ])
    this.live.delete(chatId)
    if (failure) this.ended.set(chatId, { ...IDLE, failure })
    this.emit(chatId)
    return taken
  }

  /**
   * Read the chat until the server says no answer is being written in it any more, which it says only once the
   * answer is stored: at once, then after 1 s, 2 s and 4 s, then every 5 s, for at most `SETTLE_MS`. A read that
   * fails counts as one still being written. Each read is an audited `chat.read`, hence the waits and the bound.
   */
  private async settle(chatId: string): Promise<void> {
    const began = Date.now()
    for (let attempt = 0; ; attempt++) {
      try {
        if (!(await getChat(chatId)).answering) return
      } catch {
        // The server may be out of reach a while: read again.
      }
      const wait = SETTLE_WAITS_MS[Math.min(attempt, SETTLE_WAITS_MS.length - 1)]
      if (Date.now() - began + wait > SETTLE_MS) return
      await new Promise((resolve) => setTimeout(resolve, wait))
    }
  }

  /** Ask the server to stop the chat's answer; if it cannot be asked, close the connection, which stops it too. */
  async stop(chatId: string): Promise<void> {
    const entry = this.live.get(chatId)
    if (!entry) return
    try {
      await stopChat(chatId)
    } catch {
      // The server also stops an answer whose connection closes; `final` is lost then.
      entry.controller.abort()
    }
  }

  /** Close every connection, as the app goes away. */
  abortAll() {
    this.live.forEach((entry) => entry.controller.abort())
  }
}

const ChatStreamsContext = createContext<ChatStreams | null>(null)

/** Holds the app's chat streams above the open chat, so they outlive its view. */
export function ChatStreamsProvider({ children }: { children: ReactNode }) {
  const qc = useQueryClient()
  const [streams] = useState(() => new ChatStreams(qc))
  useEffect(() => () => streams.abortAll(), [streams])
  return <ChatStreamsContext value={streams}>{children}</ChatStreamsContext>
}

/** The app's chat streams. */
export function useChatStreams(): ChatStreams {
  const streams = use(ChatStreamsContext)
  if (streams === null) throw new Error('useChatStreams needs a ChatStreamsProvider')
  return streams
}
