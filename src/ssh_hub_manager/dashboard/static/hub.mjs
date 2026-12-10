// Keep URL construction, credentials and error handling in one place.
// Additional actions can pass method/body to request without changing the views.
export function createApi(token, signal, send = fetch) {
  async function request(path, options = {}) {
    const response = await send('/api/v1/' + path, {
      ...options, signal, redirect: 'error', credentials: 'omit',
      headers: { ...options.headers, Authorization: 'Bearer ' + token },
    })
    if (!response.ok) {
      const messages = { 401: '令牌无效，请重新输入', 403: '访问被拒绝，请检查本地访问地址',
        404: '记录已不存在，请刷新', 409: '会话状态已变化或查询失败', 503: '本地资源暂不可用' }
      throw Object.assign(new Error(messages[response.status] || '请求失败（HTTP ' + response.status + '）'),
                          { status: response.status })
    }
    return response.json()
  }
  return {
    sessions: () => request('sessions'),
    logs: () => request('logs'),
    preview: id => request('logs/' + encodeURIComponent(id)),
  }
}

export function summarize(rows) {
  const attached = rows.filter(row => row.attached_clients > 0)
  return { attached, clients: attached.reduce((sum, row) => sum + row.attached_clients, 0) }
}

export function filterLogs(rows, query) {
  const term = query.trim().toLowerCase()
  return rows.filter(row => [row.target, row.configured_session, row.session_id, row.session_ref,
    row.runtime_name, row.filename].some(value => value?.toLowerCase().includes(term)))
}

export function resumeCommands(row) {
  if (!row.resume_username || !row.listen_port) return []
  return row.listen_hosts.map(host => `ssh -p ${row.listen_port} ${row.resume_username}@${host}`)
}

// Polling skips busy resources. An explicit refresh during a request (e.g.
// after a mutation) schedules one fresh read after the in-flight read finishes.
export function refresher(load, render, report) {
  let busy = false, queued = false
  return async function refresh(manual = true) {
    if (busy) {
      queued ||= manual
      return
    }
    busy = true
    try {
      do {
        queued = false
        try { render(await load()) } catch (error) { report(error) }
      } while (queued)
    } finally {
      busy = false
    }
  }
}
