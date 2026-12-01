import test from 'node:test'
import assert from 'node:assert/strict'
import { chatApi } from '../src/api/client.js'
import { createChatStore } from '../src/store/chat.js'

test('token round trip and credentials preserve SSE', async () => {
  const original = globalThis.fetch
  globalThis.fetch = async (url, options) => {
    assert.equal(options.credentials, 'same-origin')
    assert.equal(options.headers['X-Session-Token'], 'old')
    return new Response('data: {"content":"ok"}\n\ndata: [DONE]\n\n', { headers: { 'X-Session-Token': 'new' } })
  }
  try {
    let token
    await chatApi.stream('q', 's', undefined, () => {}, 'old', value => { token = value })
    assert.equal(token, 'new')
  } finally { globalThis.fetch = original }
})

for (const [code, detail] of [
  [403, '无权访问该会话，请新建会话后重试'],
  [429, '请求过于频繁，请稍后再试'],
]) {
  test(`HTTP ${code} displays Chinese detail`, async () => {
    const original = globalThis.fetch
    globalThis.fetch = async () => new Response(JSON.stringify({ detail }), { status: code })
    try { await assert.rejects(chatApi.stream('q', 's', undefined, () => {}), new RegExp(detail)) }
    finally { globalThis.fetch = original }
  })
}

test('store saves and reuses session token', async () => {
  const values = new Map()
  const store = createChatStore({ storage: { getItem: k => values.get(k), setItem: (k,v) => values.set(k,v) }, createId: () => 's', api: {
    status: async () => ({available:true, health:{model_configured:true}, knowledge:{ready:true}}),
    stream: async (q,s,signal,update,token,onToken) => {
      assert.equal(token, values.get('robot-internal-session-token') || '')
      onToken('saved')
    }
  } })
  await store.initialize()
  for (let i=0;i<2;i++) { store.input.value='q'; await store.sendMessage() }
  assert.equal(values.get('robot-internal-session-token'), 'saved')
})
