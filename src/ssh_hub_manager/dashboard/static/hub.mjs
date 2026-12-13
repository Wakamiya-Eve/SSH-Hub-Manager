// Keep URL construction, credentials and error handling in one place.
export function createApi(token, signal, send = fetch) {
  async function request(path, options = {}, versioned = false) {
    const response = await send('/api/v1/' + path, {
      ...options, signal, redirect: 'error', credentials: 'omit',
      headers: { ...options.headers, Authorization: 'Bearer ' + token },
    })
    if (!response.ok) {
      const messages = { 401: '令牌无效，请重新输入', 403: '访问被拒绝，请检查本地访问地址',
        404: '记录已不存在，请刷新', 409: '会话状态已变化或操作未完成',
        412: '配置已变化，请保留草稿并重新读取后合并', 428: '缺少配置版本，请重新读取',
        422: '请检查填写的字段、引用和配置格式', 503: '本地资源暂不可用，请核对保存结果' }
      if (path.startsWith('enrollment') && [403, 409, 503].includes(response.status)) {
        const reason = (await response.json().catch(() => ({}))).detail
        const messagesByReason = {
          endpoint_denied: '仅允许管理员批准网段内的 IPv4 地址',
          trust_mismatch: '主机信任记录冲突或不可读，请管理员核实',
          invalid_probe: '指纹不匹配或确认已失效，请重新核验',
          probe_unavailable: '无法读取主机指纹，请检查地址、端口及 SSH 服务',
          enrollment_busy: '同一主机或账户已有任务，请刷新主机状态',
          not_verifiable: '请先完成主机配置，并使用 Hub 本地密钥',
        }
        if (Object.hasOwn(messagesByReason, reason)) messages[response.status] = messagesByReason[reason]
      } else if (versioned && response.status === 409) {
        const reasons = {
          identity_unavailable: '项目密钥或主机绑定无法核实，请先检查认证状态',
          target_name_taken: '该主机别名已被使用，请换一个名称',
          'enrollment busy': '主机正在接入，请完成后再改名',
          name_reserved: '模板名已使用、已退役或与保留的实例名称冲突',
          live_runtime: '仍有存活终端，请先关闭相关实例',
          disable_first: '请先停用相关模板或主机', in_use: '仍有模板引用，请先解除引用',
          separate_activation: '请分开保存启停和端口修改',
          port_busy: '端口已被占用或分配', gateway_running: '请先停用模板并确认该端口已释放',
          profile_exists: '初始化配置名称已存在', profile_users_changed: '引用模板已变化，请重新核对',
          preflight_failed: '公钥登录预检未通过，主机保持停用',
          pending_identity: '该主机仍有接入待办，请先续办初始化',
          managed_identity: '项目密钥已绑定此主机，请通过修复认证变更地址',
          agent_endpoint: '转发 Agent 的主机不支持在此修改地址',
        }
        const body = await response.json().catch(() => ({}))
        messages[409] = reasons[body.detail] || '配置冲突，请重新核对'
      }
      throw Object.assign(new Error(messages[response.status] || '请求失败（HTTP ' + response.status + '）'),
                          { status: response.status })
    }
    if (versioned) {
      const result = { data: await response.json(), etag: response.headers.get('ETag') }
      if (options.method) result.applied = response.headers.get('X-Gateway-Apply')
      return result
    }
    return response.json()
  }
  return {
    enrollmentStates: () => request('enrollment/targets', {}, true),
    enrollmentKeys: () => request('enrollment/keys'),
    enrollmentJob: id => request('enrollments/' + encodeURIComponent(id)),
    probeHost: (host, port) => request('enrollment/probes', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ host, port }),
    }),
    confirmHost: fields => request('enrollment/confirmations', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(fields),
    }),
    enroll: (fields, etag) => {
      const headers = { 'Content-Type': 'application/json' }
      if (fields.mode !== 'verify') {
        if (!etag) throw Error('Missing configuration version')
        headers['If-Match'] = etag
      }
      return request('enrollments', { method: 'POST', headers, body: JSON.stringify(fields) })
    },
    sessions: () => request('sessions'),
    applyGateway: etag => request('configurations/gateway/apply', {
      method: 'POST', headers: { 'If-Match': etag },
    }, true),
    gateway: () => request('configurations/gateway', {}, true),
    configurations: () => request('configurations/sessions', {}, true),
    configuration: name => request('configurations/sessions/' + encodeURIComponent(name), {}, true),
    createTemplate: (etag, fields) => {
      if (!etag) throw new Error('Invalid configuration request')
      return request('configurations/sessions', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'If-Match': etag },
        body: JSON.stringify(fields),
      }, true)
    },
    target: name => request('configurations/targets/' + encodeURIComponent(name), {}, true),
    targets: () => request('configurations/targets', {}, true),
    remove: (resource, name, etag) => {
      if (!['sessions', 'targets', 'init-profiles'].includes(resource) || !etag) {
        throw new Error('Invalid configuration request')
      }
      return request('configurations/' + resource + '/' + encodeURIComponent(name), {
        method: 'DELETE', headers: { 'If-Match': etag },
      }, true)
    },
    profiles: () => request('configurations/init-profiles', {}, true),
    edit: (resource, name, etag, fields) => {
      if (!['sessions', 'targets', 'init-profiles'].includes(resource) || !etag) {
        throw new Error('Invalid configuration request')
      }
      return request('configurations/' + resource + '/' + encodeURIComponent(name), {
        method: resource === 'init-profiles' ? 'PUT' : 'PATCH',
        headers: { 'Content-Type': 'application/json', 'If-Match': etag },
        body: JSON.stringify(fields),
      }, true)
    },
    configuredSessions: () => request('configured-sessions'),
    create: configured_session => request('sessions', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ configured_session }),
    }),
    detach: ref => request('sessions/' + encodeURIComponent(ref) + '/detach', { method: 'POST' }),
    close: ref => request('sessions/' + encodeURIComponent(ref) + '/close', { method: 'POST' }),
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

export function archiveMessage(result) {
  const count = result.archived_txt_count
  const files = count == null ? '' : `本次记录有 ${count} 个归档 TXT。`
  switch (result.archive_status) {
    case 'complete': return '日志收尾完成。' + files
    case 'disabled': return '该会话未启用日志记录。'
    case 'pending': return '记录进程仍在收尾。请稍后刷新全部，检查归档日志。'
    case 'incomplete': return '记录过程未正常结束，日志可能不完整。' + files
    default: return '日志归档失败或无法确认，请检查原始记录和磁盘状态。'
  }
}
