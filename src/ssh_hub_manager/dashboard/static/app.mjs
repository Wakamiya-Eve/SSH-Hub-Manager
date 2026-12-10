import { createApi, filterLogs, refresher, resumeCommands, summarize } from './hub.mjs'

const byId = id => document.getElementById(id)
const dialog = byId('detail')
const content = byId('content')
const clock = () => new Date().toLocaleTimeString('zh-CN', { hour12: false })
let current = null
let noticeTimer

function element(tag, text, className) {
  const node = document.createElement(tag)
  if (text != null) node.textContent = text
  if (className) node.className = className
  return node
}

function button(label, action) {
  const node = element('button', label)
  node.type = 'button'
  node.addEventListener('click', action)
  return node
}

function notify(message) {
  const notice = byId('notice')
  const parent = dialog.open ? dialog : document.body
  parent.append(notice)
  notice.textContent = message
  clearTimeout(noticeTimer)
  noticeTimer = setTimeout(() => { notice.textContent = '' }, 2200)
}

function copyable(value, label) {
  const group = element('div', null, 'copyable')
  const code = element('code', value)
  const copy = button('复制', async () => {
    try {
      await navigator.clipboard.writeText(value)
      if (group.isConnected) notify(label + '已复制')
    } catch {
      if (group.isConnected) {
        window.getSelection()?.selectAllChildren(code)
        notify('请手动复制选中的内容')
      }
    }
  })
  copy.setAttribute('aria-label', '复制' + label)
  group.append(code, copy)
  return group
}

function identity(row) {
  if (row.session_id) return copyable(row.session_id, ' Session ID')
  return element('code', row.mode === 'shared' ? '+shared' : row.runtime_name)
}

function target(row) {
  const node = element('strong', row.target || '未映射')
  node.append(element('small', row.configured_session || row.runtime_name))
  return node
}

function table(id, rows, cells, empty) {
  const body = byId(id)
  const headers = body.closest('table').tHead.rows[0].cells
  if (!rows.length) {
    const td = element('td', empty, 'empty')
    td.colSpan = headers.length
    const tr = element('tr')
    tr.append(td)
    body.replaceChildren(tr)
    return
  }
  body.replaceChildren(...rows.map(row => {
    const tr = element('tr')
    for (const [index, value] of cells(row).entries()) {
      const td = element('td')
      td.dataset.label = headers[index].textContent
      td.append(value)
      tr.append(td)
    }
    return tr
  }))
}

function showDetail(title, ...nodes) {
  byId('title').textContent = title
  content.replaceChildren(...nodes)
  dialog.showModal()
}

function showResume(row) {
  const commands = resumeCommands(row)
  showDetail('恢复连接', element('small', 'SSH 用户名'), copyable(row.resume_username, '用户名'),
    element('small', commands.length ? '按配置地址生成的 SSH 命令' : '此配置未提供监听地址或端口'),
    ...commands.map(command => copyable(command, '命令')))
}

// The toolbar owns page actions. Keep per-runtime actions here so future
// mutations can use row.session_ref and refresh the same snapshots.
function runtimeActions(row) {
  const actions = element('div', null, 'actions')
  if (row.resume_username) actions.append(button('恢复信息', () => showResume(row)))
  else actions.textContent = '—'
  return actions
}

function renderSessions(state, rows) {
  byId('sessions-error').textContent = ''
  byId('updated').textContent = '会话更新于 ' + clock() + ' · 每 3 秒刷新'
  // Preserve keyboard focus and text selection when the snapshot is unchanged.
  const snapshot = JSON.stringify(rows)
  if (snapshot === state.snapshot) return
  state.snapshot = snapshot
  const { attached, clients } = summarize(rows)
  byId('total').textContent = rows.length
  byId('clients').textContent = clients
  const count = row => element('span', String(row.attached_clients), row.attached_clients ? 'badge' : 'muted')
  table('sessions', rows, row => [target(row), identity(row), count(row),
    row.logging_enabled == null ? '未知' : row.logging_enabled ? '启用' : '关闭',
    runtimeActions(row)], '当前没有保活会话')
  table('attached', attached, row => [target(row), identity(row), count(row)], '当前没有客户端附着')
}

function size(bytes) {
  if (bytes < 1024) return bytes + ' B'
  return bytes < 1048576 ? (bytes / 1024).toFixed(1) + ' KiB' : (bytes / 1048576).toFixed(1) + ' MiB'
}

function renderLogs() {
  if (!current?.logs) return
  const rows = filterLogs(current.logs, byId('filter').value)
  table('logs', rows, row => {
    const date = element('span', new Date(row.archived_at).toLocaleString('zh-CN', { hour12: false }))
    date.append(element('small', row.filename))
    return [date, target(row), identity(row), size(row.size_bytes), button('查看 TXT', () => preview(row))]
  }, current.logs.length ? '没有匹配的日志' : '尚无归档 TXT')
}

async function preview(row) {
  const state = current
  const info = element('small', '正在读取…')
  const text = element('pre')
  showDetail('日志预览', element('code', row.filename), info, text)
  try {
    const data = await state.api.preview(row.log_id)
    if (state !== current || !text.isConnected) return
    info.textContent = size(data.size_bytes) + (data.truncated ? ' · 仅显示前 256 KiB，内容已截断' : '')
    text.textContent = data.text || '（空文件）'
  } catch (error) {
    if (state === current && text.isConnected) info.textContent = errorMessage(error)
  }
}

function errorMessage(error) {
  if (error.status === 401) logout(error.message)
  return error.status ? error.message : '请求失败，请检查面板服务和 SSH 隧道'
}

function refreshAll() {
  current?.refreshSessions()
  current?.refreshLogs()
}

function login(token) {
  const controller = new AbortController()
  const api = createApi(token, controller.signal)
  const state = { api, controller, logs: null, snapshot: null }
  current = state
  // Each resource can fail independently. Keep the previous snapshot visible.
  function onError(id) {
    return error => {
      if (current !== state) return
      const message = errorMessage(error)
      if (current === state) byId(id).textContent = message + '。已有数据可能过期。'
    }
  }
  state.refreshSessions = refresher(api.sessions, rows => {
    if (current === state) renderSessions(state, rows)
  }, onError('sessions-error'))
  state.refreshLogs = refresher(api.logs, rows => {
    if (current !== state) return
    state.logs = rows
    byId('logs-error').textContent = ''
    byId('files').textContent = rows.length
    byId('logs-updated').textContent = '含已关闭的会话 · ' + clock() + ' 更新'
    renderLogs()
  }, onError('logs-error'))
  byId('login').hidden = true
  byId('logout').hidden = byId('dashboard').hidden = false
  refreshAll()
  state.timer = setInterval(() => {
    if (current === state && !document.hidden) state.refreshSessions(false)
  }, 3000)
}

function logout(message = '') {
  if (current) {
    clearInterval(current.timer)
    current.controller.abort()
    current = null
  }
  dialog.close()
  content.replaceChildren()
  for (const id of ['sessions', 'attached', 'logs', 'sessions-error', 'logs-error', 'notice']) {
    byId(id).replaceChildren()
  }
  for (const id of ['total', 'clients', 'files']) byId(id).textContent = '—'
  byId('updated').textContent = '正在获取会话…'
  byId('logs-updated').textContent = '含已关闭的会话'
  byId('filter').value = byId('token').value = ''
  byId('dashboard').hidden = byId('logout').hidden = true
  byId('login').hidden = false
  byId('login-error').textContent = message
  byId('token').focus()
}

byId('login').addEventListener('submit', event => {
  event.preventDefault()
  const token = byId('token').value.trim()
  byId('token').value = ''
  if (token && !current) login(token)
})
byId('logout').addEventListener('click', () => logout())
byId('refresh').addEventListener('click', refreshAll)
byId('filter').addEventListener('input', renderLogs)
byId('dismiss').addEventListener('click', () => dialog.close())
dialog.addEventListener('close', () => { if (!dialog.open) content.replaceChildren() })
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) current?.refreshSessions(false)
})
window.addEventListener('pagehide', () => logout())
