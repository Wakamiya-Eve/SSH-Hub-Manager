// All configuration values are text. A draft lives only in the open dialog.
function node(tag, text) {
  const el = document.createElement(tag)
  if (text != null) el.textContent = text
  return el
}

function button(text, click) {
  const el = node('button', text)
  el.type = 'button'
  el.addEventListener('click', click)
  return el
}

function field(parent, label, value, type = 'text') {
  const wrapper = node('label', label)
  const input = node(type === 'textarea' ? 'textarea' : 'input')
  if (type !== 'textarea') input.type = type
  if (type === 'checkbox') input.checked = value
  else input.value = value ?? ''
  input.spellcheck = false
  wrapper.append(input)
  parent.append(wrapper)
  return input
}

function choice(parent, label, options, selected) {
  const wrapper = node('label', label)
  const select = node('select')
  for (const [key, text] of options) select.add(new Option(text, key))
  select.value = selected
  wrapper.append(select)
  parent.append(wrapper)
  return select
}

function aliasField(form, label, value, placeholder = '例如 lab-work') {
  const name = field(form, label, value)
  name.required = true
  name.pattern = '[A-Za-z0-9_][A-Za-z0-9_\\-]{0,63}'
  name.placeholder = placeholder
  return name
}

function templateForm(form, { targets }, profiles) {
  const name = aliasField(form, '模板名称', '')
  const target = choice(form, '已有主机', targets.map(t =>
    [t.name, t.name + ' · ' + t.user + '@' + t.host + (t.enabled ? '' : ' · 停用')]), targets[0].name)
  const profile = choice(form, '初始化配置', [['', '无 · 使用默认 Shell'],
    ...profiles.map(p => [p.name, p.name])], '')
  const enabled = field(form, '启用模板', true, 'checkbox')
  const logging = field(form, '记录新终端日志', true, 'checkbox')
  const port = field(form, 'Gateway 监听端口', '', 'number')
  port.min = 1024
  port.max = 65535
  port.placeholder = '留空从 2201 起自动分配'
  form.append(node('small', '复用主机的凭据。停用主机下的模板不能创建连接。保存不创建终端。主机和模板均启用时会请求 Gateway 开始监听。'))
  return () => ['sessions', name.value, {
    name: name.value, target: target.value, init_profile: profile.value || null,
    enabled: enabled.checked, logging: logging.checked, listen_port: port.value ? Number(port.value) : null,
  }]
}

function sessionForm(form, { session, target }, profiles) {
  const name = aliasField(form, '模板名称', session.name)
  name.disabled = session.enabled && target.enabled
  form.append(node('small', name.disabled ? '先停用模板并保存，再重新打开编辑器即可改名或修改端口。'
    : '使用 1 至 64 个英文字母、数字、下划线或连字符。首字符不能是连字符。'))
  const confirm = field(form, '确认单独改名，旧名将永久保留给历史日志', false, 'checkbox')
  function onNameChange() {
    confirm.parentElement.hidden = confirm.disabled = name.value === session.name
    confirm.required = !confirm.disabled
    confirm.checked = false
  }
  name.addEventListener('input', onNameChange)
  onNameChange()
  form.append(node('small', '关联主机 · ' + target.name + '。主机地址与账号请在「主机配置」中编辑。'))
  const enabled = field(form, '启用模板', session.enabled, 'checkbox')
  const logging = field(form, '记录新终端日志', session.logging, 'checkbox')
  const profile = choice(form, '初始化配置', [['', '无 · 使用默认 Shell'],
    ...profiles.map(p => [p.name, p.name])], session.init_profile ?? '')
  const port = field(form, 'Gateway 监听端口', session.listen_port, 'number')
  port.min = 1024
  port.max = 65535
  port.required = session.listen_port != null
  port.disabled = session.enabled && target.enabled
  form.append(node('small', '改名或换端口前，请先停用、关闭全部关联终端并确认原监听已释放。改名、端口和启用请分开保存。'))
  form.append(node('small', '保存不重启服务，统一 Gateway 会按需调整监听。停用时如有存活终端，监听保留至最后一个终端关闭。'))
  return () => {
    const body = {}
    if (enabled.checked !== session.enabled) body.enabled = enabled.checked
    if (logging.checked !== session.logging) body.logging = logging.checked
    if ((profile.value || null) !== session.init_profile) body.init_profile = profile.value || null
    if (port.value && Number(port.value) !== session.listen_port) body.listen_port = Number(port.value)
    if (name.value !== session.name) {
      if (Object.keys(body).length) throw Error('改名需要单独保存，请先还原其他修改。')
      body.rename_to = name.value
    }
    if ('listen_port' in body && 'enabled' in body) throw Error('请分开保存端口和启用状态。')
    return ['sessions', session.name, body]
  }
}

function targetForm(form, { target }) {
  const name = aliasField(form, '主机别名', target.name, '例如 n2830')
  // Legacy TOML aliases outside the new-name grammar can still be enabled or disabled.
  const pattern = name.pattern
  const validateRename = () => {
    if (name.value === target.name) name.removeAttribute('pattern')
    else name.pattern = pattern
  }
  name.addEventListener('input', validateRename)
  validateRename()
  form.append(node('small', '支持 1 至 64 个英文字母、数字、下划线或连字符，首字符不能是连字符。改名请单独保存，无需停用主机。'))
  form.append(node('p', '同步更新以下模板的主机引用，模板名称保持不变 · ' + (target.used_by.join('、') || '无')))
  const enabled = field(form, '启用主机', target.enabled, 'checkbox')
  const host = field(form, '主机地址', target.host)
  const port = field(form, 'SSH 端口', target.port, 'number')
  const user = field(form, 'SSH 用户', target.user)
  port.min = 1
  port.max = 65535
  for (const input of [host, port, user]) {
    input.required = true
    input.disabled = target.enabled || target.managed || target.provider_kind !== 'hub_local'
  }
  form.append(node('small', target.managed ? '项目身份与地址和账号绑定，变更时请使用修复认证。' : target.provider_kind === 'hub_local'
    ? '换址前请先停用主机，关闭关联终端并停止原监听。保存地址后再单独启用，启用会验证公钥登录。'
    : 'Agent 主机支持改名和启停。'))
  return () => {
    const body = {}
    if (enabled.checked !== target.enabled) body.enabled = enabled.checked
    if (host.value !== target.host) body.host = host.value
    if (Number(port.value) !== target.port) body.port = Number(port.value)
    if (user.value !== target.user) body.user = user.value
    if (name.value !== target.name) {
      if (Object.keys(body).length) throw Error('主机改名需要单独保存，请先还原其他修改。')
      body.rename_to = name.value
    }
    if ('enabled' in body && Object.keys(body).length > 1) throw Error('请分开保存主机地址和启用状态。')
    return ['targets', target.name, body]
  }
}

function variables(form, initial) {
  const rows = node('div')
  function add(key, value) {
    const row = node('div')
    row.className = 'variable'
    const name = field(row, '变量名', key)
    name.required = true
    name.pattern = '[A-Za-z_][A-Za-z0-9_]*'
    field(row, '变量值', value, 'textarea')
    row.append(button('移除变量', () => row.remove()))
    rows.append(row)
  }
  form.append(node('h3', '环境变量'), rows, button('添加变量', () => add('', '')))
  for (const [key, value] of Object.entries(initial)) add(key, value)
  return () => {
    const result = Object.create(null)
    for (const row of rows.children) {
      const key = row.querySelector('input').value
      if (Object.hasOwn(result, key)) throw Error('环境变量名称重复。')
      result[key] = row.querySelector('textarea').value
    }
    return result
  }
}

function commands(form, initial) {
  const rows = node('ol')
  function add(text) {
    const row = node('li')
    const code = field(row, '启动命令', text, 'textarea')
    code.required = true
    row.append(button('上移', () => {
      if (row.previousElementSibling) rows.insertBefore(row, row.previousElementSibling)
    }), button('下移', () => {
      if (row.nextElementSibling) rows.insertBefore(row.nextElementSibling, row)
    }), button('移除命令', () => row.remove()))
    rows.append(row)
  }
  form.append(node('h3', '启动命令'), node('small', '每个输入框为一条命令，可包含多行。仅在新建终端时按顺序执行。'),
    rows, button('添加命令', () => add('')))
  initial.forEach(add)
  return () => Array.from(rows.querySelectorAll('textarea'), el => el.value)
}

function profileForm(form, { profile, session }) {
  const shared = profile && profile.used_by.length > 1
  const options = [['copy', '创建独立配置，仅关联当前模板']]
  if (profile) options.push(['update', '更新原配置 ' + profile.name])
  const mode = choice(form, '保存方式', options, !profile || shared ? 'copy' : 'update')
  const name = field(form, '新配置名称', '')
  name.pattern = '[A-Za-z0-9_][A-Za-z0-9_\\-]{0,63}'
  const confirm = field(form, '确认影响全部引用模板：' + (profile?.used_by.join('、') ?? ''), false, 'checkbox')
  function update() {
    name.parentElement.hidden = name.disabled = mode.value !== 'copy'
    name.required = !name.disabled
    confirm.parentElement.hidden = confirm.disabled = !shared || mode.value === 'copy'
    confirm.required = !confirm.disabled
    confirm.checked = false
  }
  mode.addEventListener('change', update)
  update()
  const cwd = field(form, '工作目录（留空不切换）', profile?.cwd)
  const environment = variables(form, profile?.environment ?? {})
  const ordered = commands(form, profile?.commands ?? [])
  return () => {
    const body = { cwd: cwd.value || null, environment: environment(), commands: ordered() }
    if (mode.value === 'copy') return ['sessions', session.name, { copy_profile: { name: name.value, ...body } }]
    return ['init-profiles', profile.name, { ...body, confirm_users: profile.used_by }]
  }
}

export function editor(kind, detail, profiles, save, back) {
  const form = node('form')
  form.className = 'editor'
  form.autocomplete = 'off'
  const collect = { template: templateForm, session: sessionForm, target: targetForm, profile: profileForm }[kind](form, detail, profiles)
  const error = node('p')
  error.setAttribute('role', 'alert')
  const submit = node('button', kind === 'template' ? '保存模板' : '保存修改')
  submit.className = 'primary'
  const controls = node('div')
  controls.className = 'actions confirm'
  controls.append(button('取消', back), submit)
  form.append(error, controls)
  form.addEventListener('submit', async event => {
    event.preventDefault()
    if (submit.disabled) return
    try {
      const [resource, name, body] = collect()
      if (!Object.keys(body).length) throw Error('尚未修改配置。')
      error.textContent = ''
      submit.disabled = true
      await save(resource, name, body)
    } catch (ex) {
      error.textContent = ex.message
      submit.disabled = false
    }
  })
  return form
}
