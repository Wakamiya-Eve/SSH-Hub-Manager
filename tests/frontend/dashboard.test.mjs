import test from 'node:test'
import assert from 'node:assert/strict'
import { createApi, filterLogs, refresher, resumeCommands, summarize }
  from '../../src/ssh_hub_manager/dashboard/static/hub.mjs'

test('one snapshot counts clients separately from attached runtimes', () => {
  const rows = [0, 1, 2].map(attached_clients => ({ attached_clients }))
  assert.deepEqual(summarize(rows), { attached: rows.slice(1), clients: 3 })
  assert.equal(rows.length, 3)
  assert.deepEqual(summarize([]), { attached: [], clients: 0 })
})

test('history stays searchable after removal of a configured session', () => {
  const rows = [{ target: 'N2830', session_ref: 'lab+shared', filename: 'old.txt' },
                { target: null, session_id: 'a09f', runtime_name: 'retired' }]
  for (const term of [' n2830 ', 'SHARED', 'old.txt']) assert.deepEqual(filterLogs(rows, term), [rows[0]])
  assert.deepEqual(filterLogs(rows, 'A09F'), [rows[1]])
  assert.deepEqual(filterLogs(rows, ''), rows)
  assert.deepEqual(filterLogs(rows, 'missing'), [])
})

test('recovery uses configured endpoints and the exact gateway username', () => {
  const row = { resume_username: 'operator+shared', listen_hosts: ['192.0.2.1', '192.0.2.2'], listen_port: 2214 }
  assert.deepEqual(resumeCommands(row), ['ssh -p 2214 operator+shared@192.0.2.1',
                                       'ssh -p 2214 operator+shared@192.0.2.2'])
  assert.deepEqual(resumeCommands({ ...row, listen_port: null }), [])
  assert.deepEqual(resumeCommands({ ...row, resume_username: null }), [])
})

test('read requests share bearer auth, cancel signal and encoded archive IDs', async () => {
  const paths = []
  const signal = new AbortController().signal
  const api = createApi('private', signal, async (url, init) => {
    paths.push(url)
    assert.equal(init.method ?? 'GET', 'GET')
    assert.equal(init.headers.Authorization, 'Bearer private')
    assert.equal(init.signal, signal)
    assert.equal(init.redirect, 'error')
    return { ok: true, json: async () => url }
  })
  await api.sessions()
  await api.logs()
  await api.preview('name:time:a+b.txt')
  assert.deepEqual(paths, ['/api/v1/sessions', '/api/v1/logs', '/api/v1/logs/name%3Atime%3Aa%2Bb.txt'])
})

test('authentication and missing archives stay distinct from empty lists', async () => {
  for (const status of [401, 403, 404, 503]) {
    const api = createApi('private', undefined, async () => ({ ok: false, status }))
    await assert.rejects(api.logs(), { status })
  }
})

test('polls do not overlap and explicit refresh during a read gets one newer snapshot', async () => {
  let release
  const first = new Promise(resolve => { release = resolve })
  let reads = 0
  const seen = []
  const refresh = refresher(() => ++reads === 1 ? first : 'new', row => seen.push(row), assert.fail)
  const loading = refresh()
  await refresh(false)
  await refresh()
  await refresh()
  assert.equal(reads, 1)
  release('old')
  await loading
  assert.deepEqual(seen, ['old', 'new'])
})

test('a failed refresh keeps the previous snapshot and the next poll can recover', async () => {
  const results = [3, null, 1]
  let displayed, errors = 0
  const refresh = refresher(() => {
    const next = results.shift()
    if (next === null) throw Error('offline')
    return next
  }, value => { displayed = value }, () => { errors++ })
  await refresh()
  await refresh()
  assert.equal(displayed, 3)
  assert.equal(errors, 1)
  await refresh()
  assert.equal(displayed, 1)
})
