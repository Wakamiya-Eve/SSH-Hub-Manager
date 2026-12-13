// Loaded only by the HTTPS host view. Never cache a password or retry a POST.
const stages = { trust: '核验主机', bootstrap: '临时登录', key: '检查项目密钥',
  install: '安装项目公钥', verify: '独立登录验证', save: '保存主机配置' }
const failures = {
  trust_mismatch: '主机指纹不符，请联系管理员核实。',
  key_invalid: '密钥缺失、权限不正确或与主机不匹配。',
  auth_failed: '目标拒绝了所选登录方式，请核对账号与凭据。',
  install_failed: '未确认公钥安装，请核对目标 Python 3、主目录和授权文件权限。',
  verify_failed: '登录验证未通过，请检查网络和公钥授权。',
  config_conflict: '请刷新配置，检查重名、停用状态、存活终端及占用的端口。',
  store_failed: '请检查 Hub 配置及密钥目录权限，并刷新主机状态。',
  timeout: '等待超时，请先核实主机状态。', unreachable: '无法连接目标 SSH 服务。',
}
const installations = { added: '已添加', unchanged: '已有相同公钥', unknown: '结果待核实', not_attempted: '未执行' }
const gateways = { applied: '已应用', partial: '部分监听失败', unconfirmed: '未确认' }

export function wizard({ box, mode, host, info, etag, api, element, button, fields, errorMessage,
                         active, refresh, close }) {
  if (location.protocol !== 'https:') return
  const open = () => active() && box.isConnected && box.closest('dialog')?.open
  const error = element('p')
  error.setAttribute('role', 'alert')
  const wait = element('p')
  wait.setAttribute('role', 'status')
  const pending = info?.pending
  const original = pending || host
  const repair = mode === 'repair'
  const resume = mode === 'resume'
  const labels = ['连接信息', '核对指纹', resume ? '复验密钥' : '临时授权', '执行结果']
  function display(step, ...children) {
    const steps = element('ol', null, 'steps')
    labels.forEach((label, index) => {
      const item = element('li', (index + 1) + '  ' + label)
      if (index === step) item.setAttribute('aria-current', 'step')
      steps.append(item)
    })
    error.textContent = wait.textContent = ''
    box.replaceChildren(...(mode === 'verify' || mode === 'status' ? [] : [steps]), ...children, wait, error)
    box.closest('dialog').scrollTop = 0
  }

  function form(label, submit) {
    const form = element('form')
    form.autocomplete = 'off'
    const actions = element('div', null, 'actions confirm')
    const next = element('button', label, 'primary')
    next.type = 'submit'
    actions.append(button('取消', close), next)
    form.addEventListener('submit', async event => {
      event.preventDefault()
      if (next.disabled || !open()) return
      next.disabled = true
      error.textContent = ''
      try {
        await submit()
      } catch (err) {
        if (open()) error.textContent = errorMessage(err)
      } finally {
        next.disabled = false
        if (form.isConnected) wait.textContent = ''
      }
    })
    return { form, actions }
  }

  function field(parent, label, value, type = 'text') {
    const wrapper = element('label', label)
    const input = element('input')
    input.type = type
    input.required = true
    input.spellcheck = false
    input.autocomplete = 'off'
    if (type !== 'checkbox') input.value = value ?? ''
    wrapper.append(input)
    parent.append(wrapper)
    return input
  }

  function destination() {
    const { form: draft, actions } = form('读取主机指纹', async () => {
      const data = { mode, name: name.value.trim(), target_kind: pending?.target_kind || (host ? 'existing' : 'new'),
        host: address.value.trim(), user: user.value.trim(), port: Number(port.value),
        connect_timeout: Number(timeout.value) }
      if (repair) data.confirm_repair = true
      wait.textContent = '正在读取 SSH 主机公钥…'
      draft.inert = true
      try {
        const probe = await api.probeHost(data.host, data.port)
        if (open()) confirm(data, probe)
      } finally { draft.inert = false }
    })
    const grid = element('div', null, 'endpoint')
    const name = field(grid, '主机别名', host?.name)
    name.pattern = '[A-Za-z0-9_][A-Za-z0-9_\\-]{0,63}'
    name.readOnly = !!host
    const value = text => /^(change_me|replace_with_host_or_ip|replace_with_user|todo)$/i.test(text) ? '' : text
    const address = field(grid, '主机 IPv4 地址', value(original?.host))
    const user = field(grid, 'SSH 用户', value(original?.user))
    const port = field(grid, 'SSH 端口', original?.port ?? 22, 'number')
    const timeout = field(grid, '连接超时（秒）', original?.connect_timeout ?? 8, 'number')
    port.min = timeout.min = 1
    port.max = 65535
    timeout.max = 120
    if (resume) for (const input of grid.querySelectorAll('input')) input.readOnly = true
    draft.append(grid)
    if (host?.used_by?.length) {
      const affected = element('small', '关联模板 · ' + host.used_by.join('、'))
      draft.append(affected)
      api.configurations().then(result => {
        if (result.etag === etag) affected.textContent = '关联模板 · ' + result.data
          .filter(row => row.target === host.name)
          .map(row => row.name + '（' + (row.listen_port ?? '未设端口') + '）').join('、')
      }).catch(() => {})
    }
    if (repair) {
      draft.append(element('p', '验证成功后将切换此主机的项目身份，原公钥不会自动撤销。', 'warning'))
      field(draft, '确认更换该主机的登录身份', null, 'checkbox')
    }
    draft.append(element('small', resume ? '沿用待办中的项目密钥，仅复验和保存，不再发送临时凭据。'
      : '目标账户需支持 Python 3 和标准 authorized_keys。' +
        (host ? '补全后仍为停用，请另行启用。' : '验证通过后启用主机，随后可在模板配置中添加入口。')), actions)
    display(0, draft)
  }

  function confirm(data, probe) {
    const summary = fields([['目标账户', data.user + '@' + data.host + ':' + data.port],
      ['主机公钥算法', probe.algorithm], ['探测指纹', probe.fingerprint],
      ['本机信任记录', { unknown: '尚无记录', known: '匹配', mismatch: '冲突' }[probe.trust]]])
    if (probe.trust === 'mismatch') {
      display(1, summary, element('p', failures.trust_mismatch, 'warning'))
      return
    }
    const { form: check, actions } = form('确认指纹', async () => {
      const fingerprint = expected.value.trim()
      if (fingerprint !== probe.fingerprint) {
        error.textContent = '指纹不一致，已停止。请独立核实目标主机身份。'
        return
      }
      const grant = await api.confirmHost({ host: data.host, port: data.port,
        probe_id: probe.probe_id, expected_fingerprint: fingerprint })
      if (open()) authorize({ ...data, expected_fingerprint: fingerprint, probe_id: grant.probe_id })
    })
    const expected = field(check, '独立核实的 SHA256 指纹')
    expected.placeholder = 'SHA256:…'
    check.append(element('small', '请从目标机控制台或管理员处取得可信指纹。请勿直接复制本页探测值。核验有效期为 5 分钟。'), actions)
    display(1, summary, check)
  }

  function authorize(data) {
    const { form: auth, actions } = form(resume ? '复验并保存' : '安装并验证', () => {
      if (resume) return submit(data)
      if (method.value === 'password' && /-----BEGIN .*PRIVATE KEY-----|PuTTY-User-Key-File-/.test(credential.value)) {
        credential.value = ''
        error.textContent = '请勿粘贴私钥。使用密钥时请选择 Hub 已有临时私钥。'
        return
      }
      const bootstrap = method.value === 'password'
        ? { type: 'password', password: credential.value }
        : { type: 'local_key', key_id: credential.value }
      credential.value = ''
      return submit({ ...data, bootstrap })
    })
    auth.append(element('p', '已核实 · ' + data.user + '@' + data.host + ':' + data.port, 'badge'))
    const method = element('select')
    let credential
    if (resume) {
      auth.append(fields([['项目公钥指纹', info.key_fingerprint], ['安装记录', installations[pending.installation]]]))
    } else {
      const label = element('label', '临时登录方式')
      method.add(new Option('一次性密码', 'password'))
      method.add(new Option('Hub 已有临时私钥', 'local_key'))
      label.append(method)
      const slot = element('div')
      auth.append(label, slot)
      async function choose() {
        if (credential) credential.value = ''
        slot.replaceChildren()
        error.textContent = ''
        if (method.value === 'password') {
          credential = field(slot, '临时登录密码', '', 'password')
          credential.autocomplete = 'new-password'
          credential.maxLength = 4096
        } else {
          const wrapper = element('label', '临时私钥指纹')
          const list = element('select')
          credential = list
          list.required = true
          list.add(new Option('正在读取…', ''))
          wrapper.append(list)
          slot.append(wrapper)
          try {
            const keys = await api.enrollmentKeys()
            if (!open() || credential !== list) return
            list.options[0].text = keys.length ? '请选择已核实的密钥' : 'bootstrap 目录中没有可用私钥'
            for (const key of keys) list.add(new Option(key.algorithm + ' · ' + key.fingerprint, key.key_id))
          } catch (err) {
            if (open() && credential === list) error.textContent = errorMessage(err)
          }
        }
      }
      method.addEventListener('change', choose)
      choose()
      auth.append(element('small', '临时凭据只用于本次登录。Hub 将生成专用密钥，仅向目标账户追加公钥。'))
    }
    auth.append(actions)
    display(2, auth)
  }

  async function submit(payload) {
    display(3, element('p', '正在提交，请勿重复操作。'))
    try {
      const request = api.enroll(payload, etag)
      delete payload.bootstrap
      const job = await request
      await poll(job.job_id)
    } catch (err) {
      if (open()) error.textContent = err.status ? errorMessage(err) : '未确认提交结果，请刷新主机，切勿直接重试。'
      if (active()) refresh()
    }
  }

  async function poll(id) {
    try {
      while (active()) {
        const job = await api.enrollmentJob(id)
        if (['succeeded', 'failed'].includes(job.state)) {
          if (open()) finish(job)
          if (active()) refresh()
          return
        }
        if (open()) display(3, element('p', job.target + ' · ' + (stages[job.stage] || '正在处理')),
          element('small', '关闭窗口不会中止任务。请勿重复提交。'))
        if (!open()) { if (active()) refresh(); return }
        await new Promise(resolve => setTimeout(resolve, 800))
      }
    } catch (err) {
      if (open()) error.textContent = err.status === 401 ? errorMessage(err)
        : '无法继续查询，请刷新主机。服务重启后请从待办续办，避免重复提交。'
      if (active()) refresh()
    }
  }

  function finish(job) {
    const rows = [['主机', job.target], ['登录验证', job.verified ? '通过' : '未通过或未完成']]
    if (job.key_fingerprint) rows.push(['项目公钥指纹', job.key_fingerprint])
    if (job.stage !== 'verify' || job.key_id) rows.push(['远端公钥', installations[job.installation]],
      ['配置保存', job.saved ? (job.enabled ? '已保存 · 启用' : '已保存 · 停用') : '未保存'],
      ['Gateway', gateways[job.gateway] || '未请求'])
    const notes = []
    if (job.error) notes.push(element('p', failures[job.error] || '操作未完成，请刷新主机。', 'warning'))
    if (job.key_id && !job.saved) notes.push(element('p', '请核实现场后选择「续办初始化」，无需再次提供密码。'))
    if (job.saved && job.gateway !== 'applied') notes.push(element('p', '请在「模板配置」核对 Gateway，必要时重新应用监听。'))
    if (job.saved && !job.enabled) notes.push(element('p', '原有模板引用已保留，可在「编辑主机」中单独启用。'))
    display(3, element('h3', job.saved ? '主机已保存' : job.verified ? '测试连接成功' : '操作未完成'),
      fields(rows), ...notes, button('完成', close))
  }

  if (mode === 'status') poll(info.job_id)
  else if (mode === 'verify') submit({ mode, name: host.name })
  else destination()
}
