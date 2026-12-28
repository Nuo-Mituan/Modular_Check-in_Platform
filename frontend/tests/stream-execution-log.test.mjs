// @vitest-environment node
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { streamExecutionLog } from '@/api'

vi.mock('@/api/http', () => ({ default: { defaults: { baseURL: '/api' } } }))

const chunk = 'event: chunk\ndata: {"text":"片段","seq":13}\n\n'
const done = 'event: done\ndata: {"status":"success","last_seq":13}\n\n'
let callbacks

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn())
  callbacks = { onChunk: vi.fn(), onSeq: vi.fn(), onDone: vi.fn(), onError: vi.fn() }
})

afterEach(() => vi.unstubAllGlobals())

it('仅有 chunk 就断流时报告连接中断，保留已确认的游标', async () => {
  fetch.mockResolvedValue(new Response(chunk))
  await streamExecutionLog(7, { ...callbacks, lastSeq: 8 })
  expect(fetch).toHaveBeenCalledWith('/api/logs/7/stream?last_seq=8', expect.objectContaining({
    credentials: 'include', headers: { Accept: 'text/event-stream', 'Last-Event-ID': '8' },
  }))
  expect(callbacks.onChunk).toHaveBeenCalledWith('片段', 13)
  expect(callbacks.onSeq).toHaveBeenCalledWith(13)
  expect(callbacks.onDone).not.toHaveBeenCalled()
  expect(callbacks.onError).toHaveBeenCalledTimes(1)
})

it.each([
  ': keep-alive\n\n',
  'event: done\ndata: {"status":"running"}\n\n',
  'event: done\ndata: {"status":"unknown"}\n\n',
  'event: done\ndata: {"status":"succ',
  'event: chunk\ndata: {"text":\n\n' + done,
])('不确认非终态或残缺的日志流 %j', async (body) => {
  fetch.mockResolvedValue(new Response(body))
  await streamExecutionLog(7, callbacks)
  expect(callbacks.onDone).not.toHaveBeenCalled()
  expect(callbacks.onSeq).not.toHaveBeenCalled()
  expect(callbacks.onError).toHaveBeenCalledTimes(1)
})

it.each(['\n', '\r\n'])('跨字节读取 UTF-8 和换行符 %j，每次只处理一个终态', async (newline) => {
  const bytes = new TextEncoder().encode((': keep-alive\n\n' + chunk + done + done).replaceAll('\n', newline))
  const cancel = vi.fn()
  const body = new ReadableStream({
    start(controller) {
      for (const byte of bytes) controller.enqueue(Uint8Array.of(byte))
    },
    cancel,
  })
  fetch.mockResolvedValue(new Response(body))
  await streamExecutionLog(7, callbacks)
  expect(callbacks.onChunk).toHaveBeenCalledWith('片段', 13)
  expect(callbacks.onDone).toHaveBeenCalledExactlyOnceWith({ status: 'success', last_seq: 13 })
  expect(callbacks.onError).not.toHaveBeenCalled()
  expect(body.locked).toBe(false)
  expect(cancel).toHaveBeenCalledTimes(1)
})

it('关闭请求后即使已取得响应也不再回调', async () => {
  const request = new AbortController()
  fetch.mockResolvedValue(new Response(chunk + done))
  const reading = streamExecutionLog(7, { ...callbacks, signal: request.signal })
  request.abort()
  await reading
  for (const callback of Object.values(callbacks)) expect(callback).not.toHaveBeenCalled()
})
