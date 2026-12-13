import test from 'node:test'
import assert from 'node:assert/strict'
import { archiveMessage, createApi, filterLogs, refresher, resumeCommands, summarize }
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

test('lifecycle requests use the canonical reference and only submit the template name', async () => {
  const requests = []
  const api = createApi('private', undefined, async (url, init) => {
    assert.equal(init.headers.Authorization, 'Bearer private')
    requests.push([url, init.method ?? 'GET', init.body, init.headers['Content-Type']])
    return { ok: true, json: async () => ({ runtime_closed: true, archive_status: 'pending' }) }
  })
  const id = 'a'.repeat(32)
  await api.configuredSessions()
  await api.create('lab')
  await api.detach('lab+' + id)
  const result = await api.close('lab+shared')
  assert.equal(result.archive_status, 'pending')
  assert.deepEqual(requests, [
    ['/api/v1/configured-sessions', 'GET', undefined, undefined],
    ['/api/v1/sessions', 'POST', '{"configured_session":"lab"}', 'application/json'],
    ['/api/v1/sessions/lab%2B' + id + '/detach', 'POST', undefined, undefined],
    ['/api/v1/sessions/lab%2Bshared/close', 'POST', undefined, undefined],
  ])
})

test('archive feedback distinguishes empty, disabled, pending, incomplete and failed captures', () => {
  const message = (archive_status, archived_txt_count = null) =>
    archiveMessage({ runtime_closed: true, archive_status, archived_txt_count })
  assert.match(message('complete', 0), /完成.*0 个/)
  assert.match(message('complete', 3), /3 个/)
  assert.match(message('disabled', 0), /未启用/)
  assert.match(message('pending'), /稍后刷新/)
  assert.match(message('incomplete', 2), /不完整.*2 个/)
  assert.match(message('failed'), /失败/)
  assert.doesNotMatch(message('unknown'), /完成/)
})

test('a missing mutation response is never automatically retried', async () => {
  let calls = 0
  const api = createApi('private', undefined, async () => {
    calls++
    throw Error('response lost')
  })
  await assert.rejects(api.create('lab'), /response lost/)
  assert.equal(calls, 1)
})

test('SH17 reads templates on demand with a version tag and no request body', async () => {
  const urls = []
  const api = createApi('private', undefined, async (url, init) => {
    urls.push(url)
    assert.equal(init.headers.Authorization, 'Bearer private')
    assert.equal(init.method ?? 'GET', 'GET')
    assert.equal(init.body, undefined)
    return { ok: true, json: async () => [], headers: new Headers({ ETag: '"rev"' }) }
  })
  assert.deepEqual(await api.configurations(), { data: [], etag: '"rev"' })
  assert.equal((await api.configuration('a+b')).etag, '"rev"')
  assert.deepEqual(urls, ['/api/v1/configurations/sessions', '/api/v1/configurations/sessions/a%2Bb'])
})

test('SH17 updates use the original quoted ETag and never retry a conflict', async () => {
  const sent = []
  const api = createApi('token', undefined, async (url, options) => {
    sent.push([url, options.method, options.headers['If-Match'], JSON.parse(options.body)])
    return { ok: false, status: 412 }
  })
  await assert.rejects(api.edit('sessions', 'lab', '"v1"', { init_profile: null }), { status: 412 })
  await assert.rejects(api.edit('init-profiles', 'a+b', '"v2"', { commands: [] }), { status: 412 })
  assert.deepEqual(sent, [
    ['/api/v1/configurations/sessions/lab', 'PATCH', '"v1"', { init_profile: null }],
    ['/api/v1/configurations/init-profiles/a%2Bb', 'PUT', '"v2"', { commands: [] }],
  ])
})

test('template creation and deletion are versioned and separate from runtime requests', async () => {
  const sent = []
  const api = createApi('test', undefined, async (url, options) => {
    sent.push([url, options.method, options.headers['If-Match'], options.body])
    return { ok: true, json: async () => ({}), headers: new Headers({ ETag: '"next"' }) }
  })
  const created = await api.createTemplate('"start"', { name: 'new', listen_port: null })
  await api.remove('sessions', 'new', created.etag)
  assert.deepEqual(sent, [
    ['/api/v1/configurations/sessions', 'POST', '"start"', '{"name":"new","listen_port":null}'],
    ['/api/v1/configurations/sessions/new', 'DELETE', '"next"', undefined],
  ])
})

test('enrollment binds If-Match on mutations and keeps bootstrap out of URLs and verify', async () => {
  const calls = []
  const api = createApi('token', undefined, async (url, init) => {
    calls.push({ url, init })
    return { ok: true, json: async () => ({}) }
  })
  await api.probeHost('192.0.2.1', 22)
  await api.confirmHost({ probe_id: 'only-once' })
  await api.enroll({ mode: 'initialize', bootstrap: { type: 'password', password: 'dispose' } }, '"rev"')
  await api.enrollmentJob('a/b')
  await api.enroll({ mode: 'verify', name: 'target' })
  assert.deepEqual(calls.map(c => c.url), ['/api/v1/enrollment/probes', '/api/v1/enrollment/confirmations',
    '/api/v1/enrollments', '/api/v1/enrollments/a%2Fb', '/api/v1/enrollments'])
  assert.equal(calls[2].init.headers['If-Match'], '"rev"')
  assert.equal(calls[4].init.headers['If-Match'], undefined)
  assert.equal(calls.filter(c => c.init.body?.includes('dispose')).length, 1)
  assert.throws(() => api.enroll({ mode: 'repair' }))
})
