import { archiveMessage, createApi, filterLogs, refresher, resumeCommands, summarize } from './hub.mjs'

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
  current.confirming = null
  byId('title').textContent = title
  content.replaceChildren(...nodes)
  if (!dialog.open) dialog.showModal()
}

function showResume(row, title = '恢复连接') {
  const commands = resumeCommands(row)
  showDetail(title, target(row), element('small', '会话标识'), identity(row),
    element('small', 'SSH 用户名'), copyable(row.resume_username, '用户名'),
    element('small', commands.length ? '按配置地址生成的 SSH 命令' : '此配置未提供监听地址或端口'),
    ...commands.map(command => copyable(command, '命令')))
}

// A lost response may follow a successful mutation. Refresh, never replay a POST.
async function submitAction(send, display) {
  const state = current
  if (!state || state.pending) return
  state.pending = true
  byId('dismiss').disabled = true
  showDetail('正在处理', element('p', '正在等待服务返回结果，请勿重复提交。'))
  try {
    const result = await send(state.api)
    if (current === state) display(result)
  } catch (error) {
    if (current !== state) return
    const message = errorMessage(error)
    if (current === state) showDetail('未能确认操作结果', element('p', message, 'warning'),
      element('p', '面板会重新查询会话和日志。请核对最新状态后再决定是否重试。'))
  } finally {
    if (current === state) {
      state.pending = false
      byId('dismiss').disabled = false
      byId('dismiss').focus()
      refreshAll()
      refreshSettings()
    }
  }
}

function actionBar(confirm, style) {
  const actions = element('div', null, 'actions confirm')
  confirm.className = style
  actions.append(button('取消', () => dialog.close()), confirm)
  return actions
}

const secure = location.protocol === 'https:'
const statusLabel = enabled => enabled ? '启用' : '停用'
const reasons = { target_disabled: '主机已停用', unsupported_backend: '后端不支持',
  requires_forwarded_agent: '需要客户端转发 SSH Agent', session_disabled: '模板已停用' }

function gatewayLabel(report, etag, item) {
  if (!secure) return '需 HTTPS'
  if (!report) return '状态未知'
  if (report.etag !== etag || '"' + report.data.revision + '"' !== etag) return '版本未同步'
  const row = report.data.listeners.find(entry => entry.name === item.name)
  if (!row || row.port !== item.listen_port) return '状态未知'
  if (row.port == null) return '无端口'
  if (row.state === 'failed') return row.error === 'bind_failed' ? '绑定失败' : '预检失败'
  return { listening: '监听中', recovery: '仅恢复', stopped: '未监听' }[row.state]
}

function renderConfigurations({ data, etag, report }) {
  byId('config-error').textContent = ''
  byId('config-count').textContent = `共 ${data.length} 项 · ${clock()} 读取`
  current.templateVersion = etag
  current.waitForGateway = report?.data.listeners.some(row => ['failed', 'recovery'].includes(row.state))
  byId('apply-gateway').hidden = !secure
  if (report) byId('config-count').textContent += ' · Gateway PID ' + report.data.pid
  else if (secure) byId('config-count').textContent += ' · 无法读取统一 Gateway'
  table('templates', data, item => {
    const name = element('strong', item.name)
    name.append(element('small', item.backend + ' · ' + statusLabel(item.enabled)))
    const host = element('span', item.target)
    host.append(element('small', statusLabel(item.target_enabled)))
    const qualify = item.can_create ? element('span', '可创建', 'badge') :
      element('span', reasons[item.unavailable_reason] || '不可用', 'muted')
    const label = gatewayLabel(report, etag, item)
    const status = element('span', label, label === '监听中' ? 'badge' : 'muted')
    return [name, host, item.listen_port ?? '未设置', status, item.init_profile ?? '无', qualify,
      secure ? button('查看详情', () => configurationDialog(item.name, etag)) : '需 HTTPS']
  }, '当前没有连接模板')
}

function fields(entries) {
  const list = element('dl', null, 'config-fields')
  for (const [label, value] of entries) list.append(element('dt', label), element('dd', value))
  return list
}

function initialization(profile) {
  const nodes = [element('h3', '新建终端时的初始化')]
  if (!profile) {
    nodes.push(element('p', '无 InitProfile。使用目标默认交互 Shell，Hub 不添加初始化步骤。目标自身的启动脚本仍可能执行。'))
    return nodes
  }
  nodes.push(fields([['Profile', profile.name], ['引用模板', profile.used_by.join('、') || '无']]),
    element('p', '启动交互 Bash，先加载可读的 ~/.bashrc，再依次切换目录、导出变量和执行命令。'),
    fields([['工作目录', profile.cwd ?? '不切换目录']]))
  const variables = Object.entries(profile.environment)
  nodes.push(element('h4', '环境变量'), variables.length ? fields(variables) : element('p', '无环境变量'))
  nodes.push(element('h4', '启动命令'))
  if (profile.commands.length) {
    const commands = element('ol', null, 'commands')
    for (const command of profile.commands) {
      const item = element('li')
      item.append(element('pre', command))
      commands.append(item)
    }
    nodes.push(commands)
  } else {
    nodes.push(element('p', '无启动命令'))
  }
  if (profile.cwd || profile.commands.length) nodes.push(element('small', '目录切换或命令执行失败将中止初始化。'))
  return nodes
}

function applyNotice(result) {
  if (result.applied === 'applied') return element('p', '统一 Gateway 已应用配置。现有终端不受影响。')
  const reason = result.applied === 'partial' ? '部分模板监听失败。' : '未确认统一 Gateway 已应用配置。'
  return element('p', reason + '配置已写入，请到模板配置核对状态，必要时重新应用监听，无需重复保存。', 'warning')
}

async function retryGateway() {
  const state = current
  if (!state?.templateVersion || state.pending) return
  state.pending = true
  const control = byId('apply-gateway')
  control.disabled = true
  try {
    const report = await state.api.applyGateway(state.templateVersion)
    if (current !== state) return
    notify(report.data.listeners.some(row => row.state === 'failed') ? '部分监听失败，请查看状态' : '已应用监听')
    state.refreshConfigurations()
  } catch (error) {
    if (current === state) byId('config-error').textContent = error.status === 503
      ? '无法确认统一 Gateway 状态，请检查 ssh-hub-gateway.service 后重试。' : errorMessage(error)
  } finally {
    state.pending = control.disabled = false
  }
}

function confirmDelete(resource, label, name, etag) {
  const confirm = button('确认删除', () => submitAction(api => api.remove(resource, name, etag), result => {
    showDetail('已删除' + label, element('code', name), applyNotice(result))
  }))
  const policy = resource === 'sessions'
    ? '请先停用模板或主机、关闭全部关联终端并停止监听。删除后模板名永久保留给归档。'
    : '只有不被任何模板引用时才能删除。'
  showDetail('删除' + label, element('code', name), element('p', policy, 'warning'),
    element('p', '保留密钥、主机指纹和历史日志。'), actionBar(confirm, 'danger'))
}

function identityReference(host) {
  if (host.provider_kind === 'forwarded_agent') {
    return host.has_identity ? '已填写公钥选择器路径' : '由客户端 Agent 选择密钥'
  }
  return host.has_identity ? '已填写私钥路径' : '未填写私钥路径'
}

function incomplete(host) {
  return [host.host, host.user].some(value =>
    ['change_me', 'replace_with_host_or_ip', 'replace_with_user', 'todo'].includes(value.toLowerCase()))
}

function resourceActions(resource, label, item, etag, inspect) {
  const group = element('div')
  const actions = element('div', null, 'actions')
  const remove = button('删除' + label, () => confirmDelete(resource, label, item.name, etag))
  const busy = resource === 'targets' && ['pending', 'initializing'].includes(current.hostStates?.get(item.name)?.state)
  remove.disabled = busy || item.used_by.length > 0
  remove.className = 'destructive'
  actions.append(inspect, remove)
  group.append(actions)
  if (busy) group.append(element('small', '请先完成接入任务'))
  else if (remove.disabled) group.append(element('small', '仍有 ' + item.used_by.length + ' 个模板引用，无法删除'))
  return group
}

const enrollmentLabels = { uninitialized: '未初始化', external: '外部凭据', initializing: '处理中',
  pending: '待续办', ready: '已初始化', auth_failed: '认证异常' }
const checkLabels = { connected: '登录成功', auth_failed: '公钥被拒绝', key_missing: '密钥缺失或不可用',
  trust_mismatch: '主机指纹异常', unreachable: '连接未成功' }

async function enrollHost(mode, host, info, etag) {
  const state = current
  if (!secure || !state) return
  const box = element('div', null, 'enrollment editor')
  const title = { initialize: host ? '初始化连接' : '新增主机', repair: '修复认证',
    resume: '续办初始化', verify: '测试连接', status: '接入进度' }[mode]
  showDetail(title + (host ? ' · ' + host.name : ''), box)
  try {
    const { wizard } = await import('./enrollment.mjs')
    if (state !== current || !dialog.open || !box.isConnected) return
    wizard({ box, mode, host, info, etag, api: state.api, element, button, fields, errorMessage,
      active: () => current === state, refresh: state.refreshHosts, close: () => dialog.close() })
  } catch {
    box.textContent = '无法加载主机接入向导，请刷新页面。'
  }
}

function renderHosts({ data, etag, states }) {
  current.hostVersion = etag
  current.hostStates = new Map(states.map(item => [item.name, item]))
  byId('new-host').disabled = !etag
  const pending = byId('pending-hosts')
  pending.replaceChildren()
  for (const item of states) {
    if (data.some(t => t.name === item.name)) continue
    if (item.job_id || item.pending) {
      const mode = item.job_id ? 'status' : 'resume'
      pending.append(button((item.job_id ? '查看进度 · ' : '续办初始化 · ') + item.name,
        () => enrollHost(mode, { name: item.name }, item, etag)))
    }
  }
  byId('hosts-error').textContent = ''
  byId('hosts-count').textContent = `共 ${data.length} 台 · ${clock()} 读取`
  table('host-rows', data, host => {
    const name = element('strong', host.name)
    name.append(element('small', statusLabel(host.enabled) + (incomplete(host) ? ' · 待补全' : '')))
    const endpoint = element('span', incomplete(host) ? '地址或账号待补全' :
      (host.host.includes(':') ? '[' + host.host + ']' : host.host) + ':' + host.port)
    endpoint.append(element('small', incomplete(host) ? 'SSH 端口 ' + host.port : host.user))
    const auth = element('span', host.provider_kind === 'forwarded_agent' ? '转发 Agent' : 'Hub 本地密钥')
    const info = current.hostStates.get(host.name)
    auth.append(element('small', enrollmentLabels[info?.state] || '状态未知'))
    auth.append(element('small', checkLabels[info?.last_check] || identityReference(host)))
    return [name, endpoint, auth, host.used_by.join('、') || '无',
      resourceActions('targets', '主机', host, etag, button('查看详情', () => configurationDialog(host.name, etag, true)))]
  }, '当前没有目标主机')
}

function showHost(host, etag) {
  const actions = element('div', null, 'actions')
  const info = current.hostStates?.get(host.name)
  const local = host.provider_kind === 'hub_local'
  const run = mode => () => enrollHost(mode, host, info, etag)
  const managed = info?.managed
  const edit = button('编辑主机', () => openEditor('target', { target: { ...host, managed } }, etag))
  edit.disabled = info?.state === 'initializing' || !!info?.pending
  actions.append(edit)
  if (info?.job_id) actions.append(button('查看进度', run('status')))
  else if (info?.pending && info.state !== 'initializing') actions.append(button('续办初始化', run('resume')))
  else if (local && info && info.state !== 'initializing') {
    if (!incomplete(host) && host.has_identity) actions.append(button('测试连接', run('verify')))
    if (!host.enabled) {
      const repair = info.state !== 'uninitialized'
      const start = button(repair ? '修复认证' : '初始化连接', run(repair ? 'repair' : 'initialize'))
      start.className = 'primary'
      actions.append(start)
    }
  }
  const note = incomplete(host) ? '地址或账号仍为占位值，请在启用前补全。' : ''
  showDetail(host.name, actions, element('h3', 'SSH 连接'),
    fields([['主机状态', statusLabel(host.enabled)], ['主机地址', host.host], ['SSH 用户', host.user],
      ['SSH 端口', host.port], ['连接超时', host.connect_timeout + ' 秒'],
      ['引用模板', host.used_by.join('、') || '无']]),
    element('h3', '认证与信任'),
    fields([['认证方式', host.credential_provider === host.provider_kind ? host.provider_kind :
      host.credential_provider + ' · ' + host.provider_kind], ['身份文件引用', identityReference(host)],
      ['接入状态', enrollmentLabels[info?.state] || '未知'],
      ['项目公钥指纹', info?.key_fingerprint || '无'], ['最近测试', checkLabels[info?.last_check] || '暂无记录'],
      ['主机指纹校验', host.known_hosts_source === 'target' ? '严格 · 主机配置' : '严格 · 全局配置']]),
    element('small', note + (managed ? '项目密钥已绑定此主机。' : '外部路径仅为引用，未检查文件或登录能力。') +
      (local && host.enabled ? '如需更换身份，请先停用主机并关闭关联终端。' : '')))
}

async function resourceDialog(creating = false) {
  const state = current
  const loading = element('p', '正在读取配置…')
  showDetail(creating ? '新增模板' : '初始化配置', loading)
  try {
    const [profiles, targets] = await Promise.all([state.api.profiles(), creating ? state.api.targets() : null])
    if (current !== state || !dialog.open || !loading.isConnected) return
    if (creating) {
      if (targets.etag !== profiles.etag) throw Error('配置已变化，请重新打开。')
      if (!targets.data.length) {
        loading.textContent = '尚无可复用的主机，请先在 Hub 纳管主机。'
        return
      }
      return openEditor('template', { targets: targets.data, profiles: profiles.data }, targets.etag)
    }
    const list = element('div')
    list.append(element('small', '在模板详情中编辑或复制初始化配置。解除所有模板引用后才能删除。'))
    if (!profiles.data.length) list.append(element('p', '暂无初始化配置'))
    for (const item of profiles.data) {
      const row = element('div', null, 'line resource')
      const label = element('strong', item.name)
      label.append(element('small', '引用模板 · ' + (item.used_by.join('、') || '无')))
      const inspect = button('查看详情', () => showDetail(item.name, button('返回列表', () => resourceDialog()),
        ...initialization(item)))
      row.append(label, resourceActions('init-profiles', '初始化配置', item, profiles.etag, inspect))
      list.append(row)
    }
    loading.replaceWith(list)
  } catch (error) {
    if (current === state && loading.isConnected) loading.textContent = error.status ? errorMessage(error) : error.message
  }
}

async function openEditor(kind, detail, etag) {
  const state = current
  const hostEdit = kind === 'target'
  const name = hostEdit ? detail.target.name : detail.session?.name
  const loading = element('p', '正在准备编辑器…')
  const titles = { session: '编辑模板', target: '编辑主机', profile: '编辑初始化' }
  showDetail(kind === 'template' ? '新增模板' : titles[kind] + ' · ' + name, loading)
  const back = () => kind === 'template' ? dialog.close() : configurationDialog(name, etag, hostEdit)
  let profiles = detail.profiles ?? []
  if (kind === 'session') {
    try {
      const result = await state.api.profiles()
      if (state !== current || !dialog.open || !loading.isConnected) return
      if (etag !== result.etag) return back()
      profiles = result.data
    } catch (error) {
      if (state === current && loading.isConnected) loading.textContent = errorMessage(error)
      return
    }
  }
  async function save(resource, key, fields) {
    if (state !== current || state.pending) return
    state.pending = true
    form.inert = true
    byId('dismiss').disabled = true
    try {
      const result = kind === 'template'
        ? await state.api.createTemplate(etag, fields)
        : await state.api.edit(resource, key, etag, fields)
      if (state !== current) return
      refreshSettings()
      const savedName = resource === 'init-profiles' ? name : result.data.name
      const notes = []
      if (fields.rename_to) notes.push(element('p', name + ' → ' + savedName +
        (hostEdit ? '。关联模板已指向新别名，模板名称和监听端口保持不变。' : '。历史日志保留旧名。')))
      if (kind === 'session' && (fields.rename_to || 'listen_port' in fields)) {
        notes.push(element('p', '启用主机和模板后，统一 Gateway 才会开放新入口。'))
      }
      showDetail('配置已保存', ...notes, applyNotice(result),
        button('重新查看详情', () => configurationDialog(savedName, result.etag, hostEdit)))
    } catch (error) {
      if (current !== state) return
      const message = error.status ? errorMessage(error) : '未能确认保存结果，请先重新读取，避免重复提交。'
      throw Error(message)
    } finally {
      state.pending = false
      form.inert = false
      byId('dismiss').disabled = false
    }
  }
  let editor
  try {
    editor = (await import('./editor.mjs')).editor
  } catch {
    loading.textContent = '无法加载编辑器，请检查面板版本。'
    return
  }
  if (state !== current || !dialog.open || !loading.isConnected) return
  const form = editor(kind, detail, profiles, save, back)
  content.replaceChildren(form)
  dialog.scrollTop = 0
}

async function configurationDialog(name, version, host = false) {
  const state = current
  const loading = element('p', '正在读取配置…')
  showDetail(name, loading)
  try {
    const { data, etag } = await (host ? state.api.target(name) : state.api.configuration(name))
    if (state !== current || !dialog.open || !loading.isConnected) return
    if (version !== etag) {
      loading.textContent = '配置文件已更改。请返回刷新后的列表，重新选择。'
      refreshSettings()
      return
    }
    if (host) return showHost(data, etag)
    const { session, target, profile, listen_hosts } = data
    const report = await state.api.gateway().catch(() => null)
    if (state !== current || !loading.isConnected || !dialog.open) return
    const row = report?.data.listeners.find(entry => entry.name === name)
    const edits = element('div', null, 'actions')
    edits.append(button('编辑模板', () => openEditor('session', data, etag)),
      button('编辑初始化', () => openEditor('profile', data, etag)))
    const remove = button('删除模板', () => confirmDelete('sessions', '模板', name, etag))
    remove.className = 'destructive'
    remove.disabled = session.enabled && target.enabled
    remove.title = '请先停用模板或主机，关闭终端并停止监听'
    edits.append(remove)
    showDetail(session.name, edits,
      element('small', '当前文件中的启动配置。恢复已有终端时不会重新初始化。'),
      element('h3', '模板与 Gateway'),
      fields([
        ['关联主机', target.name + ' · ' + statusLabel(target.enabled)],
        ['Gateway 状态', gatewayLabel(report, etag, session)],
        ['实际监听', row?.addresses.map(ip => ip + ' · ' + row.port).join('、') || (report ? '无' : '未知')],
        ['配置监听地址', listen_hosts.join('、')], ['监听端口', session.listen_port ?? '未设置'],
        ['模板 / 后端', statusLabel(session.enabled) + ' · ' + session.backend],
        ['终端日志', statusLabel(session.logging)],
      ]), ...initialization(profile))
  } catch (error) {
    if (state === current && dialog.open && loading.isConnected) loading.textContent = errorMessage(error)
  }
}

function refreshSettings() {
  if (!byId('configurations').hidden) current.refreshConfigurations()
  if (secure && !byId('hosts').hidden) current.refreshHosts()
}

function switchView(view) {
  for (const [tab, id] of [['overview-tab', 'dashboard'], ['hosts-tab', 'hosts'], ['config-tab', 'configurations']]) {
    byId(id).hidden = id !== view
    byId(tab).setAttribute('aria-pressed', String(id === view))
  }
  for (const id of ['templates', 'host-rows', 'config-error', 'hosts-error', 'config-count', 'hosts-count']) {
    byId(id).replaceChildren()
  }
  byId('pending-hosts').replaceChildren()
  byId('new-host').disabled = true
  current.templateVersion = null
  byId('apply-gateway').hidden = true
  if (view === 'dashboard') return refreshAll()
  byId('https-hint').hidden = byId('hosts-hint').hidden = secure
  byId('hosts-panel').hidden = byId('refresh-hosts').hidden = !secure
  byId(view === 'hosts' ? 'hosts-count' : 'config-count').textContent = '正在读取…'
  refreshSettings()
}

async function createDialog() {
  const state = current
  const loading = element('p', '正在读取连接模板…')
  showDetail('创建连接', loading)
  try {
    const templates = await state.api.configuredSessions()
    if (state !== current || !dialog.open || !loading.isConnected) return
    if (!templates.length) {
      loading.textContent = '当前没有连接模板。'
      return
    }
    const label = element('label', '选择连接模板')
    const select = element('select')
    label.htmlFor = select.id = 'template'
    const details = element('p')
    for (const item of templates) {
      const reason = item.can_create ? '' : ' · ' + (reasons[item.unavailable_reason] || '不可用')
      const option = new Option(item.configured_session + ' → ' + item.target + reason, item.configured_session)
      option.disabled = !item.can_create
      select.add(option)
    }
    const create = button('确认创建', () => {
      const item = templates[select.selectedIndex]
      if (item?.can_create) {
        submitAction(api => api.create(item.configured_session), row => showResume(row, '连接已创建'))
      }
    })
    function update() {
      const item = templates[select.selectedIndex]
      create.disabled = !item?.can_create
      details.textContent = create.disabled ? '当前没有可独立创建的配置。' :
        `监听端口 ${item.listen_port ?? '未配置'} · 日志${item.logging_enabled ? '启用' : '关闭'}。将创建独立会话，初始不附着客户端。`
    }
    select.selectedIndex = templates.findIndex(item => item.can_create)
    select.addEventListener('change', update)
    update()
    showDetail('创建连接', label, select, details, actionBar(create, 'primary'))
  } catch (error) {
    if (state === current && loading.isConnected) loading.textContent = errorMessage(error)
  }
}

function confirmAction(row, close) {
  if (current.stale) {
    showDetail('需要刷新会话', element('p', '上次会话查询失败。请在刷新成功后重新选择。'))
    current.refreshSessions()
    return
  }
  const consequence = close
    ? '将断开全部客户端并终止目标 Shell。当前终端现场无法恢复。' +
      (row.mode === 'shared' ? '再次连接 +shared 可创建新的共享实例。' : '原 Session ID 将失效。') +
      (row.logging_enabled === false ? '本会话未启用日志。' : '关闭后会检查日志归档结果。')
    : '将断开此会话的全部客户端。目标 Shell 和终端现场继续保留，可使用原用户名恢复。'
  const confirm = button(close ? '确认关闭会话' : '确认断开全部客户端', () => {
    if (current.confirming !== row) return
    if (close) {
      submitAction(api => api.close(row.session_ref), result => {
        const warning = !['complete', 'disabled'].includes(result.archive_status)
        showDetail(result.runtime_closed ? '会话已关闭' : '未确认会话关闭',
          element('code', result.session_ref), element('p', archiveMessage(result), warning ? 'warning' : ''))
      })
    } else {
      submitAction(api => api.detach(row.session_ref), result => {
        showDetail('会话仍在保活', element('code', result.session_ref),
          element('p', result.attached_clients ? `当前仍有 ${result.attached_clients} 个客户端附着，请核对最新状态。` :
            '全部客户端已断开，可使用原用户名恢复。'))
      })
    }
  })
  showDetail(close ? '关闭会话（Close）' : '断开客户端（Detach）',
    target(row), element('code', row.session_ref),
    element('p', `最近一次查询有 ${row.attached_clients} 个客户端附着。`),
    element('p', consequence, close ? 'warning' : ''), actionBar(confirm, close ? 'danger' : 'primary'))
  current.confirming = row
}

function runtimeActions(row) {
  const actions = element('div', null, 'actions')
  if (row.resume_username) actions.append(button('恢复信息', () => showResume(row)))
  if (row.session_ref && row.mode !== 'unmapped') {
    const detach = button('断开客户端', () => confirmAction(row, false))
    detach.disabled = row.attached_clients === 0
    const close = button('关闭会话', () => confirmAction(row, true))
    close.className = 'destructive'
    actions.append(detach, close)
  }
  if (!actions.childElementCount) actions.textContent = '—'
  return actions
}

function renderSessions(state, rows) {
  state.stale = false
  const selected = state.confirming
  if (dialog.open && selected && !rows.some(row =>
    row.session_ref === selected.session_ref && row.attached_clients === selected.attached_clients)) {
    showDetail('会话状态已变化', element('p', '请返回列表，核对当前会话和客户端数量后重新选择。'))
  }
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
  return error.status ? error.message : '请求失败，请检查面板服务和网络连接'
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
      if (id === 'sessions-error') {
        state.stale = true
        if (dialog.open && state.confirming) showDetail('会话状态未知', element('p', '请在刷新成功后重新选择。'))
      }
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
  state.refreshConfigurations = refresher(async () => {
    const list = await api.configurations()
    const report = secure ? await api.gateway().catch(() => null) : null
    return { ...list, report }
  }, result => {
    if (current === state && !byId('configurations').hidden) renderConfigurations(result)
  }, error => {
    if (current !== state || byId('configurations').hidden) return
    state.templateVersion = null
    byId('apply-gateway').hidden = true
    byId('templates').replaceChildren()
    byId('config-count').textContent = '读取失败'
    byId('config-error').textContent = errorMessage(error)
  })
  state.refreshHosts = refresher(async () => {
    const [list, states] = await Promise.all([api.targets(), api.enrollmentStates()])
    if (list.etag !== states.etag) throw Object.assign(Error('配置已变化，请刷新主机'), { status: 412 })
    return { ...list, states: states.data }
  }, result => {
    if (current === state && !byId('hosts').hidden) renderHosts(result)
  }, error => {
    if (current !== state || byId('hosts').hidden) return
    byId('host-rows').replaceChildren()
    byId('pending-hosts').replaceChildren()
    byId('new-host').disabled = true
    byId('hosts-count').textContent = '读取失败'
    byId('hosts-error').textContent = errorMessage(error)
  })
  byId('logout').hidden = byId('views').hidden = false
  switchView('dashboard')
  state.timer = setInterval(() => {
    if (current !== state || document.hidden) return
    if (!byId('dashboard').hidden) state.refreshSessions(false)
    if (!byId('configurations').hidden && !dialog.open && !state.pending && secure &&
        state.waitForGateway) state.refreshConfigurations(false)
  }, 3000)
}

function logout(message = '') {
  if (current) {
    clearInterval(current.timer)
    current.controller.abort()
    current = null
  }
  byId('dismiss').disabled = false
  dialog.close()
  content.replaceChildren()
  for (const id of ['sessions', 'attached', 'logs', 'sessions-error', 'logs-error', 'notice',
                    'config-error', 'config-count', 'templates', 'hosts-error', 'hosts-count', 'host-rows', 'pending-hosts', 'title']) {
    byId(id).replaceChildren()
  }
  for (const id of ['total', 'clients', 'files']) byId(id).textContent = '—'
  byId('updated').textContent = '正在获取会话…'
  byId('logs-updated').textContent = '含已关闭的会话'
  byId('filter').value = byId('token').value = ''
  byId('views').hidden = byId('configurations').hidden = byId('hosts').hidden = true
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
byId('hosts-tab').addEventListener('click', () => switchView('hosts'))
byId('new-host').hidden = !secure
byId('new-host').addEventListener('click', () => enrollHost('initialize', null, null, current.hostVersion))
byId('refresh-hosts').addEventListener('click', () => current.refreshHosts())
byId('config-tab').addEventListener('click', () => switchView('configurations'))
byId('overview-tab').addEventListener('click', () => switchView('dashboard'))
byId('new-template').hidden = !secure
byId('new-template').addEventListener('click', () => resourceDialog(true))
byId('resources').hidden = !secure
byId('resources').addEventListener('click', () => resourceDialog())
byId('apply-gateway').addEventListener('click', retryGateway)
byId('refresh-config').addEventListener('click', () => current.refreshConfigurations())
byId('create').addEventListener('click', createDialog)
byId('refresh').addEventListener('click', refreshAll)
byId('filter').addEventListener('input', renderLogs)
byId('dismiss').addEventListener('click', () => dialog.close())
dialog.addEventListener('cancel', event => { if (current?.pending) event.preventDefault() })
dialog.addEventListener('close', () => {
  if (dialog.open) return
  if (current) current.confirming = null
  content.replaceChildren()
})
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && !byId('dashboard').hidden) current?.refreshSessions(false)
})
window.addEventListener('pagehide', () => logout())
